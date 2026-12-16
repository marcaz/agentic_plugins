"""Cross-platform execution host router for Keysight ADS (`ads-simulation`).

Supports local and test execution backends:
  - `LocalWindowsHost`: Direct native execution when the MCP server runs on a
    Windows workstation.
  - `LocalLinuxHost`: Linux ADS execution (`target='linux'` or local auto).
  - `FakeHost`: Deterministic hermetic in-memory execution host for CI and
    unit tests (`ADS_MCP_FAKE_HOST=1`).

All release roots (`C:\\Program Files\\Keysight\\ADS*` or `$HPEESOF_DIR`),
`lmutil` binaries, and bundled vendor MCP servers (`ads-mcp`,
`keysight-xxpro-mcp`, `keysight-tcd-mcp`) are discovered dynamically at runtime
with zero hardcoded version strings, hostnames, IPs, or personal paths.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import importlib.util
import io
import json
import ntpath
import os
import pathlib
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import uuid

if __package__:
  from . import app_registry  # pylint: disable=g-import-not-at-top
  from . import license_preflight  # pylint: disable=g-import-not-at-top
else:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import license_preflight  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

ADS_LICENSE_ENV_VARS: tuple[str, ...] = (
    "ADS_LICENSE_FILE",
    "AGILEESOFD_LICENSE_FILE",
    "LM_LICENSE_FILE",
)
ADS_DEFAULT_LICENSE_PORT: int = 27001


SOLVER_EXECUTABLE_FAMILIES: tuple[str, ...] = (
    "ads.exe",
    "hpeesofde.exe",
    "hpeesofsim.exe",
    "momengine.exe",
    "adsmomwrapper.bat",
    "linecalc.exe",
    "linecalcui.exe",
    "smg.exe",
    "hpeesofsmgui.exe",
    "dds.exe",
    "hpeesofdds.exe",
    "ads-mcp.exe",
    "keysight-xxpro-mcp.exe",
    "keysight-tcd-mcp.exe",
)

_LICENSE_ENDPOINT_RE = re.compile(r"\b\d{2,5}@[A-Za-z0-9._-]+\b")
_LMSTAT_FEATURE_RE = re.compile(
    r"Users of ([A-Za-z0-9_.-]+):\s*\(Total of (\d+) licenses? issued;\s*"
    r"Total of (\d+) licenses? in use\)",
    re.IGNORECASE,
)
_LMSTAT_INCREMENT_RE = re.compile(
    r"(?m)^\s*([A-Za-z0-9_.-]+)\s+\d+\.\d+\s+(\d+)\s+agileesofd\b"
)
_FEATURE_BUNDLE_ALIASES: dict[str, tuple[str, ...]] = {
    "ads_schematic": ("b_pwad_core", "b_ads_inclusive"),
    "sim_linear": ("b_pwad_core", "b_ads_inclusive"),
    "e_linecalc": ("b_pwad_core", "b_ads_inclusive"),
    "ads_data_display": ("b_pwad_core", "b_ads_inclusive"),
}

# Validated 1x1 white PNG for hermetic FakeHost window screenshots.
_MINIMAL_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


_VALID_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_host_alias(host: str) -> str:
  """Validates a Windows host alias/hostname, rejecting leading '-' and metacharacters."""
  cleaned = (host or "").strip()
  if not cleaned:
    return ""
  if not _VALID_HOST_ALIAS_RE.match(cleaned):
    raise HostError(
        "INVALID_HOST",
        f"Invalid Windows host alias {host!r}: must start with an ASCII letter"
        " or digit and contain only letters, digits, '.', '_', or '-'.",
    )
  return cleaned


def scrub_license_endpoints(text: str) -> str:
  """Redacts `<port>@<host>` license server endpoints from diagnostic text."""
  return _LICENSE_ENDPOINT_RE.sub("<redacted-license-endpoint>", text)


def natural_sort_key(value: str) -> tuple[Any, ...]:
  """Natural alphanumeric key so newer ADS install directories sort highest."""
  parts = re.split(r"(\d+)", value)
  key: list[Any] = []
  for part in parts:
    if part.isdigit():
      key.append((1, int(part)))
    else:
      key.append((0, part.lower()))
  return tuple(key)


def select_newest_install_root(candidates: Sequence[str]) -> str | None:
  """Selects the newest ADS install root from `candidates`."""
  cleaned = [c.strip() for c in candidates if c and c.strip()]
  if not cleaned:
    return None
  return sorted(cleaned, key=natural_sort_key)[-1]


def classify_window_state(title: str, class_name: str = "") -> str:
  """Classifies an ADS window title/class into a normalized `screen_state`."""
  t = title.strip()
  tl = t.lower()
  cl = class_name.strip().lower()
  if not t:
    return "no_visible_window"
  if tl == "ads launcher":
    return "splash"
  if "keysight license warning" in tl and (not cl or cl.startswith("qt")):
    return "license_modal"
  if "license" in tl and any(
      w in tl for w in ("error", "failed", "unavailable", "denied")
  ):
    return "license_error"
  if any(w in tl for w in ("exception", "fatal error", "crash")):
    return "error_dialog"
  return "main_window"


def parse_lmstat_features(raw_output: str) -> dict[str, dict[str, int]]:
  """Extracts issued/in-use/available seat counts from `lmutil lmstat` text."""
  features: dict[str, dict[str, int]] = {}
  for match in _LMSTAT_FEATURE_RE.finditer(raw_output):
    fname = match.group(1)
    issued = int(match.group(2))
    in_use = int(match.group(3))
    features[fname] = {
        "issued": issued,
        "in_use": in_use,
        "available": max(0, issued - in_use),
    }
  if not features:
    for match in _LMSTAT_INCREMENT_RE.finditer(raw_output):
      fname = match.group(1)
      issued = int(match.group(2))
      prev = features.get(fname, {"issued": 0, "in_use": 0, "available": 0})
      total_issued = prev["issued"] + issued
      features[fname] = {
          "issued": total_issued,
          "in_use": prev["in_use"],
          "available": max(0, total_issued - prev["in_use"]),
      }
  return features


def _match_requested_feature(
    feats: Mapping[str, dict[str, int]] | None, feature: str
) -> dict[str, int] | None:
  """Resolves `feature` in `feats`, falling back to PathWave bundle names."""
  if not feats or not feature:
    return None
  if feature in feats:
    return feats[feature]
  for alias in _FEATURE_BUNDLE_ALIASES.get(feature, ()):
    if alias in feats:
      return feats[alias]
  return None


def build_ads_runtime_env(
    install_root: str,
    *,
    os_family: str = "windows",
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
  """Builds environment variables required by ADS solvers and bundled Python."""
  env = dict(base_env) if base_env is not None else {}
  root = install_root.strip()
  env["PYTEST_ADDOPTS"] = "-p no:cacheprovider"
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  if root:
    env["HPEESOF_DIR"] = root
    env["COMPL_DIR"] = root
    if os_family == "windows":
      root_win = root.rstrip("\\/")
      env["SIMARCH"] = "win32_64"
      env["TIBURON_HOME"] = f"{root_win}\\tiburonda"
      prepend = ";".join([
          f"{root_win}\\bin",
          f"{root_win}\\tools\\python",
          f"{root_win}\\lib\\win32_64",
          f"{root_win}\\circuit\\lib.win32_64",
          f"{root_win}\\adsptolemy\\lib.win32_64",
      ])
      cur_path = env.get("PATH") or env.get("Path") or ""
      env.pop("Path", None)
      env["PATH"] = f"{prepend};{cur_path}" if cur_path else prepend
    else:
      root_posix = root.rstrip("/")
      env["SIMARCH"] = "linux_x86_64"
      prepend = f"{root_posix}/bin"
      cur_path = env.get("PATH", "")
      env["PATH"] = f"{prepend}:{cur_path}" if cur_path else prepend
  if extra_env:
    for k, v in extra_env.items():
      env[str(k)] = str(v)
  return env


class HostError(RuntimeError):
  """Structured execution host or transport failure."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      details: dict[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.details = details

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {"code": self.code, "message": self.message}
    if self.details:
      out.update(self.details)
    return out


@dataclasses.dataclass(frozen=True)
class CommandOutcome:
  """Result of a synchronous command executed on a host."""

  returncode: int
  stdout: str
  stderr: str
  timed_out: bool = False


@dataclasses.dataclass(frozen=True)
class SpawnedProcess:
  """Metadata for a detached or asynchronous process launched on a host."""

  pid: int
  command: tuple[str, ...]
  work_dir: str
  stdout_path: str
  stderr_path: str
  child_pid: int | None = None


def join_os_path(os_family: str, *parts: str) -> str:
  """Joins path segments using Windows or POSIX rules for `os_family`."""
  non_empty = [p for p in parts if p]
  if not non_empty:
    return ""
  if os_family == "windows" and not non_empty[0].startswith("/"):
    cleaned = [p.replace("/", "\\") for p in non_empty]
    head = cleaned[0].rstrip("\\")
    tail = [p.strip("\\") for p in cleaned[1:]]
    return ntpath.normpath("\\".join([head, *tail]))
  cleaned_p = [p.replace("\\", "/") for p in non_empty]
  return posixpath.normpath("/".join(cleaned_p))


class ExecutionHost:
  """Abstract interface implemented by all ADS execution backends."""

  os_family: str = "windows"
  transport: str = "unknown"
  is_fake: bool = False

  def join_path(self, *parts: str) -> str:
    return join_os_path(self.os_family, *parts)

  def discover_install_roots(self) -> list[str]:
    raise NotImplementedError

  def resolve_install_root(self, explicit_dir: str = "") -> str:
    if explicit_dir and explicit_dir.strip():
      cand = explicit_dir.strip()
      if not self.path_exists(cand):
        raise HostError(
            "INSTALL_DIR_NOT_FOUND",
            f"Requested ADS install directory does not exist: {cand!r}",
        )
      return cand
    for env_key in ("ADS_INSTALL_DIR", "HPEESOF_DIR"):
      val = os.environ.get(env_key, "").strip()
      if val and self.path_exists(val):
        return val
    roots = self.discover_install_roots()
    chosen = select_newest_install_root(roots)
    if not chosen:
      raise HostError(
          "ADS_NOT_INSTALLED",
          "No Keysight ADS installation was discovered on the target host.",
      )
    return chosen

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    raise NotImplementedError

  def check_license_tcp_preflight(
      self,
      *,
      lic_spec: str = "",
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    """Runs a fast `<1.5s` FlexLM TCP reachability pre-check for this host."""
    del lic_spec, timeout_s, force, force_refresh
    return license_preflight.LicensePreflightResult(
        ok=True, suite="ads", skipped_reason="fake_host"
    )

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    raise NotImplementedError

  def check_apps_installed(
      self, install_root: str, specs: Sequence[app_registry.AppSpec]
  ) -> dict[str, bool]:
    installed: dict[str, bool] = {}
    for spec in specs:
      exe = spec.resolve_exe_for_os(
          install_root, mode="gui", os_family=self.os_family
      ) or spec.resolve_exe_for_os(
          install_root, mode="headless", os_family=self.os_family
      )
      installed[spec.key] = bool(exe and self.path_exists(exe))
    return installed

  def create_work_dir(self, job_id: str) -> str:
    raise NotImplementedError

  def path_exists(self, path: str) -> bool:
    raise NotImplementedError

  def write_bytes(self, path: str, data: bytes) -> None:
    raise NotImplementedError

  def write_text(self, path: str, text: str) -> None:
    self.write_bytes(path, text.encode("utf-8"))

  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    raise NotImplementedError

  def read_text(self, path: str, max_bytes: int = 2 * 1024 * 1024) -> str:
    return self.read_bytes(path, max_bytes=max_bytes).decode(
        "utf-8", errors="replace"
    )

  def list_files(self, directory: str) -> list[dict[str, Any]]:
    raise NotImplementedError

  def list_processes(self) -> list[dict[str, Any]]:
    raise NotImplementedError

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    raise NotImplementedError

  def is_pid_running(self, pid: int) -> bool:
    raise NotImplementedError

  def read_exit_code(self, work_dir: str) -> int | None:
    rc_path = self.join_path(work_dir, ".ads_exit_code")
    if not self.path_exists(rc_path):
      return None
    try:
      raw = self.read_text(rc_path, max_bytes=256).strip()
      return int(raw.splitlines()[0].strip())
    except (HostError, ValueError, IndexError):
      return None

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    raise NotImplementedError

  def cleanup_rpyc_session_files(self, pids: Sequence[int]) -> list[str]:
    del pids
    return []

  def dismiss_license_warning_modal(
      self, pid: int, *, child_pid: int | None = None
  ) -> list[dict[str, Any]]:
    del pid, child_pid
    return []

  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    raise NotImplementedError

  def resolve_vendor_mcp_exe(self, server_name: str, install_root: str) -> str:
    raise NotImplementedError

  def run_vendor_mcp_stdio(
      self,
      server_name: str,
      exe_path: str,
      requests: Sequence[Mapping[str, Any]],
      *,
      install_root: str,
      timeout_sec: float = 30.0,
  ) -> dict[str, Any]:
    raise NotImplementedError


# ---------------------------------------------------------------------------
# Stdlib stdio JSON-RPC helper executed via bundled Python
# ---------------------------------------------------------------------------
_STDIO_RELAY_HELPER_PY = """
import json, os, subprocess, sys, threading, time

cfg = json.loads(sys.stdin.read())
exe = cfg["exe"]
reqs = cfg["requests"]
timeout_sec = float(cfg.get("timeout_sec", 30.0))
env = dict(os.environ)
for k, v in cfg.get("env", {}).items():
    env[str(k)] = str(v)

expected_ids = {r["id"] for r in reqs if isinstance(r, dict) and "id" in r}
responses = {}
stderr_lines = []

proc = subprocess.Popen(
    [exe],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    encoding="utf-8",
    errors="replace",
    env=env,
)

def _read_stdout():
    for raw in proc.stdout:
        s = raw.strip()
        if not s:
            continue
        try:
            msg = json.loads(s)
            if isinstance(msg, dict) and "id" in msg:
                responses[msg["id"]] = msg
        except Exception:
            pass

def _read_stderr():
    for raw in proc.stderr:
        if len(stderr_lines) < 40:
            stderr_lines.append(raw.rstrip())

t_out = threading.Thread(target=_read_stdout, daemon=True)
t_err = threading.Thread(target=_read_stderr, daemon=True)
t_out.start()
t_err.start()

try:
    deadline = time.monotonic() + timeout_sec
    for r in reqs:
        proc.stdin.write(json.dumps(r) + "\\n")
        proc.stdin.flush()
        if "id" in r:
            req_id = r["id"]
            while time.monotonic() < deadline:
                if req_id in responses or str(req_id) in responses:
                    break
                if proc.poll() is not None:
                    time.sleep(0.05)
                    break
                time.sleep(0.02)
    while time.monotonic() < deadline:
        if expected_ids.issubset(set(responses.keys())):
            break
        if proc.poll() is not None:
            time.sleep(0.05)
            break
        time.sleep(0.05)
    try:
        proc.stdin.close()
    except Exception:
        pass
finally:
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

t_out.join(timeout=1.0)
t_err.join(timeout=1.0)
print(json.dumps({
    "ok": expected_ids.issubset(set(responses.keys())),
    "responses": {str(k): v for k, v in responses.items()},
    "returncode": proc.returncode,
    "stderr_tail": stderr_lines[-15:],
}))
""".strip()


def _resolve_local_vendor_exe(
    server_name: str, install_root: str, *, os_family: str
) -> str:
  root = pathlib.Path(install_root)
  if server_name == "ads-mcp":
    cand = (
        root / "bin" / ("ads-mcp.exe" if os_family == "windows" else "ads-mcp")
    )
    return str(cand)
  if server_name == "keysight-xxpro-mcp":
    exe_name = (
        "keysight-xxpro-mcp.exe"
        if os_family == "windows"
        else "keysight-xxpro-mcp"
    )
    fem_dir = root / "fem"
    if fem_dir.is_dir():
      matches = sorted(
          (str(p) for p in fem_dir.glob(f"*/mcp/{exe_name}") if p.is_file()),
          key=natural_sort_key,
      )
      if matches:
        return matches[-1]
    return str(fem_dir / "empro" / "mcp" / exe_name)
  if server_name == "keysight-tcd-mcp":
    exe_name = (
        "keysight-tcd-mcp.exe" if os_family == "windows" else "keysight-tcd-mcp"
    )
    tcd_dir = root / "tcd"
    if tcd_dir.is_dir():
      matches = sorted(
          (str(p) for p in tcd_dir.glob(f"*/mcp/{exe_name}") if p.is_file()),
          key=natural_sort_key,
      )
      if matches:
        return matches[-1]
    return str(tcd_dir / "tcd" / "mcp" / exe_name)
  raise HostError(
      "UNKNOWN_VENDOR_SERVER", f"Unknown vendor MCP {server_name!r}"
  )


# ---------------------------------------------------------------------------
# FakeHost (hermetic in-memory backend for tests and CI)
# ---------------------------------------------------------------------------
class FakeHost(ExecutionHost):
  """Deterministic hermetic execution host with zero external side effects."""

  os_family = "windows"
  transport = "fake"
  is_fake = True

  def __init__(
      self,
      *,
      os_family: str = "windows",
      license_ok: bool = True,
      foreign_processes: Sequence[Mapping[str, Any]] = (),
      vendor_handler: (
          Callable[[str, Sequence[Mapping[str, Any]]], dict[str, Any]] | None
      ) = None,
  ) -> None:
    self.os_family = os_family
    self.license_ok = license_ok
    self.vendor_handler = vendor_handler
    self._temp_base = tempfile.mkdtemp(prefix="ads_fake_host_")
    self._next_pid = 31000
    self._processes: dict[int, dict[str, Any]] = {}
    self._foreign_processes: list[dict[str, Any]] = [
        dict(p) for p in foreign_processes
    ]
    self._dismissed_modals_by_pid: dict[int, list[dict[str, Any]]] = {}
    self._pending_license_modal_pids: set[int] = set()
    self._cleaned_session_files: list[str] = []

    if os_family == "windows":
      self.install_roots = [
          r"C:\Program Files\Keysight\ADS_Alpha",
          r"C:\Program Files\Keysight\ADS_Beta",
      ]
      self._virtual_existing_dirs = set(self.install_roots) | {
          r"C:\Program Files\Keysight\EEsof_License_Tools\bin",
      }
    else:
      self.install_roots = ["/opt/keysight/ads_alpha", "/opt/keysight/ads_beta"]
      self._virtual_existing_dirs = set(self.install_roots)

  def cleanup(self) -> None:
    shutil.rmtree(self._temp_base, ignore_errors=True)

  def _map_virtual_to_local(self, vpath: str) -> pathlib.Path:
    p = pathlib.Path(vpath)
    if p.exists() or str(vpath).startswith(tempfile.gettempdir()):
      return p
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", vpath.strip("\\/"))
    return pathlib.Path(self._temp_base) / safe

  def discover_install_roots(self) -> list[str]:
    return list(self.install_roots)

  def path_exists(self, path: str) -> bool:
    if not path:
      return False
    norm = path.strip()
    if norm in self._virtual_existing_dirs:
      return True
    for root in self.install_roots:
      if (
          norm.lower().startswith(root.lower())
          or "eesof_license_tools" in norm.lower()
      ):
        return True
    p = pathlib.Path(norm)
    if p.exists():
      return True
    return self._map_virtual_to_local(norm).exists()

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    py_exe = (
        f"{chosen}\\tools\\python\\python.exe"
        if self.os_family == "windows"
        else f"{chosen}/tools/python/bin/python3"
    )
    return {
        "os_family": self.os_family,
        "transport": self.transport,
        "discovered_install_roots": list(self.install_roots),
        "selected_install_root": chosen,
        "bundled_python_exe": py_exe,
        "lmutil_path": (
            r"C:\Program Files\Keysight\EEsof_License_Tools\bin\lmutil.exe"
            if self.os_family == "windows"
            else f"{chosen}/Licensing/bin/lmutil"
        ),
        "license_configured": self.license_ok,
        "runtime_env_defaults": {
            "HPEESOF_DIR": chosen,
            "PYTEST_ADDOPTS": "-p no:cacheprovider",
        },
        "vendor_mcp_binaries": {
            "ads-mcp": self.resolve_vendor_mcp_exe("ads-mcp", chosen),
            "keysight-xxpro-mcp": self.resolve_vendor_mcp_exe(
                "keysight-xxpro-mcp", chosen
            ),
            "keysight-tcd-mcp": self.resolve_vendor_mcp_exe(
                "keysight-tcd-mcp", chosen
            ),
        },
    }

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    if not self.license_ok:
      return {
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": "<redacted-license-endpoint>",
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
          "message": "lmstat query failed; seat counts are unverified.",
      }
    all_features: dict[str, dict[str, int]] = {
        "ads_schematic": {"issued": 12, "in_use": 2, "available": 10},
        "sim_linear": {"issued": 12, "in_use": 1, "available": 11},
        "sim_harmonic": {"issued": 8, "in_use": 1, "available": 7},
        "sim_convolution": {"issued": 8, "in_use": 0, "available": 8},
        "sim_mom": {"issued": 6, "in_use": 1, "available": 5},
        "e_linecalc": {"issued": 12, "in_use": 0, "available": 12},
        "e_broadband_spice": {"issued": 4, "in_use": 0, "available": 4},
        "ads_data_display": {"issued": 12, "in_use": 1, "available": 11},
        "p_sipro": {"issued": 4, "in_use": 0, "available": 4},
        "p_pipro": {"issued": 4, "in_use": 0, "available": 4},
        "p_rfpro": {"issued": 4, "in_use": 0, "available": 4},
    }
    if feature and feature.strip():
      key = feature.strip()
      matched = all_features.get(key)
      filtered = {key: matched} if matched else {}
      return {
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": True,
          "verified_seats": True,
          "license_source": "<redacted-license-endpoint>",
          "features": filtered,
          "requested_feature": key,
          "feature_available": bool(matched and matched["available"] > 0),
          "total_seats": matched["issued"] if matched else 0,
          "in_use_seats": matched["in_use"] if matched else 0,
          "available_seats": matched["available"] if matched else 0,
      }
    return {
        "install_root": chosen,
        "lmutil_found": True,
        "lmstat_succeeded": True,
        "verified_seats": True,
        "license_source": "<redacted-license-endpoint>",
        "features": all_features,
        "requested_feature": None,
        "feature_available": True,
        "total_seats": sum(v["issued"] for v in all_features.values()),
        "in_use_seats": sum(v["in_use"] for v in all_features.values()),
        "available_seats": sum(v["available"] for v in all_features.values()),
    }

  def create_work_dir(self, job_id: str) -> str:
    wd = pathlib.Path(self._temp_base) / "jobs" / job_id
    wd.mkdir(parents=True, exist_ok=True)
    return str(wd)

  def write_bytes(self, path: str, data: bytes) -> None:
    p = pathlib.Path(path)
    if not str(path).startswith(self._temp_base) and not p.parent.exists():
      p = self._map_virtual_to_local(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)

  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    p = pathlib.Path(path)
    if not p.is_file():
      p = self._map_virtual_to_local(path)
    if not p.is_file():
      raise HostError("FILE_NOT_FOUND", f"File does not exist: {path!r}")
    return p.read_bytes()[:max_bytes]

  def list_files(self, directory: str) -> list[dict[str, Any]]:
    d = pathlib.Path(directory)
    if not d.is_dir():
      d = self._map_virtual_to_local(directory)
    if not d.is_dir():
      return []
    items: list[dict[str, Any]] = []
    for p in sorted(d.rglob("*")):
      if p.is_file() and not p.name.startswith(".ads_"):
        rel = str(p.relative_to(d))
        items.append({
            "name": p.name,
            "rel_path": rel,
            "path": str(p),
            "size_bytes": p.stat().st_size,
        })
    return items

  def list_processes(self) -> list[dict[str, Any]]:
    out = [dict(p) for p in self._foreign_processes]
    for pid, info in self._processes.items():
      if info["running"]:
        out.append({
            "pid": pid,
            "name": info["exe_name"],
            "command_line": " ".join(info["argv"]),
        })
    return out

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    del install_root, extra_env
    self._next_pid += 1
    pid = self._next_pid
    child_pid = pid + 10000 if mode == "gui" else None
    wd = pathlib.Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    stdout_p = wd / "stdout.log"
    stderr_p = wd / "stderr.log"
    exe_name = ntpath.basename(argv[0]) if argv else "ads.exe"

    if mode.strip().lower() in ("gui", "gui_session1"):
      stdout_p.write_text(
          f"Launched GUI process {exe_name} (pid={pid}).\n", encoding="utf-8"
      )
      stderr_p.write_text("", encoding="utf-8")
      self._processes[pid] = {
          "running": True,
          "exe_name": exe_name,
          "argv": list(argv),
          "mode": "gui",
          "work_dir": str(wd),
          "child_pid": child_pid,
      }
      if "ads.exe" in exe_name.lower() or "hpeesofde" in exe_name.lower():
        self._pending_license_modal_pids.add(pid)
    else:
      # Simulate realistic batch output files when running hpeesofsim / MomEngine / Python.
      stdout_lines = [f"Executed headless ADS batch: {' '.join(argv)}"]
      low_exe = exe_name.lower()
      if (
          "hpeesofsim" in low_exe
          and len(argv) >= 2
          and not argv[1].startswith("-")
      ):
        ckt_name = pathlib.Path(argv[1]).stem
        ds_file = wd / f"{ckt_name}.ds"
        ds_file.write_text(
            f"DATASET {ckt_name}\nIVAR freq 1e9 2e9 5e9\n"
            "DVAR S(1,1) (0.04,-0.01) (0.05,-0.02) (0.08,-0.03)\n"
            "DVAR S(2,1) (0.98,-0.05) (0.95,-0.10) (0.90,-0.18)\n",
            encoding="utf-8",
        )
        stdout_lines.append(f"hpeesofsim wrote dataset {ds_file.name}")
      elif "adsmomwrapper" in low_exe:
        ds_name = "proj_mom"
        for a in argv:
          if a.startswith("--dsName="):
            ds_name = a.split("=", 1)[1]
        (wd / f"{ds_name}.ds").write_text(
            f"DATASET {ds_name}\nIVAR freq 1e9 5e9 10e9\n"
            "DVAR S(1,1) (0.03,-0.01) (0.06,-0.02) (0.09,-0.04)\n",
            encoding="utf-8",
        )
        (wd / "proj.afs").write_text(
            "CITIFILE A.01.00\nNAME DATA\nVAR freq MAG 3\nDATA S[1,1] RI\n"
            "VAR_LIST_BEGIN\n1000000000\n5000000000\n10000000000\nVAR_LIST_END\n"
            "BEGIN\n0.03,-0.01\n0.06,-0.02\n0.09,-0.04\nEND\n",
            encoding="utf-8",
        )
        stdout_lines.append("adsMomWrapper 3D planar EM completed cleanly.")
      elif "python" in low_exe:
        stdout_lines.append("Bundled ADS Python script completed cleanly.")
      stdout_p.write_text("\n".join(stdout_lines) + "\n", encoding="utf-8")
      stderr_p.write_text("", encoding="utf-8")
      (wd / ".ads_exit_code").write_text("0\n", encoding="utf-8")
      self._processes[pid] = {
          "running": False,
          "exe_name": exe_name,
          "argv": list(argv),
          "mode": "headless",
          "work_dir": str(wd),
          "child_pid": None,
      }

    return SpawnedProcess(
        pid=pid,
        command=tuple(argv),
        work_dir=str(wd),
        stdout_path=str(stdout_p),
        stderr_path=str(stderr_p),
        child_pid=child_pid,
    )

  def is_pid_running(self, pid: int) -> bool:
    info = self._processes.get(pid)
    return bool(info and info["running"])

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    del child_pid
    info = self._processes.get(pid)
    if not info:
      return False
    was_running = bool(info["running"])
    info["running"] = False
    wd = pathlib.Path(info["work_dir"])
    if (
        info.get("mode") != "gui"
        and wd.is_dir()
        and not (wd / ".ads_exit_code").exists()
    ):
      (wd / ".ads_exit_code").write_text("-15\n", encoding="utf-8")
    return was_running

  def cleanup_rpyc_session_files(self, pids: Sequence[int]) -> list[str]:
    removed = [f"session-{p}.json" for p in pids if p > 0]
    self._cleaned_session_files.extend(removed)
    return removed

  def dismiss_license_warning_modal(
      self, pid: int, *, child_pid: int | None = None
  ) -> list[dict[str, Any]]:
    del child_pid
    if pid in self._pending_license_modal_pids:
      self._pending_license_modal_pids.discard(pid)
      modal = {
          "hwnd": 0x10420,
          "title": "Keysight License Warning",
          "class_name": "Qt6QWindowIcon",
          "action": "PostMessageW(WM_CLOSE)",
      }
      self._dismissed_modals_by_pid.setdefault(pid, []).append(modal)
      return [modal]
    return []

  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    info = self._processes.get(pid)
    if (not info or not info["running"]) and pid <= 0:
      # Support capture_by_app in FakeHost when queried by app/title before launch.
      title = expected_title or "Advanced Design System (Main)"
      cls = "Qt6QWindowIcon"
      shot_dir = pathlib.Path(self._temp_base) / "captures"
      shot_dir.mkdir(parents=True, exist_ok=True)
      shot_path = shot_dir / "window_preview.png"
      shot_path.write_bytes(_MINIMAL_PNG_BYTES)
      return {
          "pid": 31000,
          "child_pid": 41000,
          "window_title": title,
          "class_name": cls,
          "screen_state": classify_window_state(title, cls),
          "dismissed_modals": [],
          "screenshot_path": str(shot_path),
          "screenshot_bytes": len(_MINIMAL_PNG_BYTES),
      }
    if not info or not info["running"]:
      raise HostError(
          "WINDOW_NOT_FOUND",
          f"No active GUI window found for PID {pid}.",
      )
    dismissed: list[dict[str, Any]] = []
    if dismiss_license_warning:
      dismissed = self.dismiss_license_warning_modal(pid, child_pid=child_pid)
    if pid in self._pending_license_modal_pids:
      title = "Keysight License Warning"
      cls = "Qt6QWindowIcon"
    else:
      title = expected_title or "Advanced Design System (Main)"
      cls = "Qt6QWindowIcon"
    shot_path = pathlib.Path(info["work_dir"]) / f"window_{pid}.png"
    shot_path.write_bytes(_MINIMAL_PNG_BYTES)
    return {
        "pid": pid,
        "child_pid": child_pid or info.get("child_pid"),
        "window_title": title,
        "class_name": cls,
        "screen_state": classify_window_state(title, cls),
        "dismissed_modals": dismissed,
        "screenshot_path": str(shot_path),
        "screenshot_bytes": len(_MINIMAL_PNG_BYTES),
    }

  def resolve_vendor_mcp_exe(self, server_name: str, install_root: str) -> str:
    return _resolve_local_vendor_exe(
        server_name, install_root, os_family=self.os_family
    )

  def run_vendor_mcp_stdio(
      self,
      server_name: str,
      exe_path: str,
      requests: Sequence[Mapping[str, Any]],
      *,
      install_root: str,
      timeout_sec: float = 30.0,
  ) -> dict[str, Any]:
    del exe_path, install_root, timeout_sec
    if self.vendor_handler is not None:
      return self.vendor_handler(server_name, requests)
    responses: dict[str, Any] = {}
    for req in requests:
      if "id" not in req:
        continue
      rid = str(req["id"])
      method = req.get("method", "")
      params = req.get("params") or {}
      if method == "initialize":
        responses[rid] = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": "1.0.0"},
            },
        }
      elif method == "tools/list":
        responses[rid] = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"tools": []},
        }
      elif method == "tools/call":
        tname = str(params.get("name", ""))
        targs = dict(params.get("arguments") or {})
        out_payload: dict[str, Any] = {
            "server": server_name,
            "tool": tname,
            "arguments": targs,
            "status": "ok",
        }
        if tname == "search_docs":
          out_payload["matches"] = [{
              "title": f"ADS Documentation: {targs.get('query', '')}",
              "doc_id": "ads_de_workspace_guide",
              "snippet": "Verified offline documentation match.",
          }]
        elif tname == "get_docs":
          out_payload["content"] = "Offline documentation article body."
        elif tname == "list_sessions":
          out_payload["sessions"] = []
        elif tname == "execute_python":
          out_payload["stdout"] = "ok\n"
          out_payload["stderr"] = ""
        responses[rid] = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {
                "content": [{
                    "type": "text",
                    "text": json.dumps(out_payload),
                }],
                "isError": False,
                "structuredContent": out_payload,
            },
        }
    return {
        "ok": True,
        "responses": responses,
        "returncode": 0,
        "stderr_tail": [],
    }


# ---------------------------------------------------------------------------
# LocalLinuxHost & LocalWindowsHost
# ---------------------------------------------------------------------------
def _ads_roots_from_path(exe_names: Sequence[str]) -> list[str]:
  """Infers candidate ADS install roots from executables found on `PATH`."""
  roots: list[str] = []
  for exe_name in exe_names:
    found = shutil.which(exe_name)
    if found:
      cand = pathlib.Path(found).resolve().parent
      if cand.name.lower() == "bin":
        cand = cand.parent
      if cand.is_dir():
        roots.append(str(cand))
  return roots


class _LocalPosixOrWinBase(ExecutionHost):
  """Shared subprocess/filesystem helpers when running directly on the host."""

  def __init__(self) -> None:
    self._work_base = pathlib.Path(tempfile.gettempdir()) / "ads_mcp_jobs"

  def path_exists(self, path: str) -> bool:
    return bool(path and pathlib.Path(path).exists())

  def create_work_dir(self, job_id: str) -> str:
    wd = self._work_base / job_id
    wd.mkdir(parents=True, exist_ok=True)
    return str(wd)

  def write_bytes(self, path: str, data: bytes) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)

  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    p = pathlib.Path(path)
    if not p.is_file():
      raise HostError("FILE_NOT_FOUND", f"File does not exist: {path!r}")
    with p.open("rb") as fh:
      return fh.read(max_bytes)

  def list_files(self, directory: str) -> list[dict[str, Any]]:
    d = pathlib.Path(directory)
    if not d.is_dir():
      return []
    out: list[dict[str, Any]] = []
    for p in sorted(d.rglob("*")):
      if p.is_file() and not p.name.startswith(".ads_"):
        out.append({
            "name": p.name,
            "rel_path": str(p.relative_to(d)),
            "path": str(p),
            "size_bytes": p.stat().st_size,
        })
    return out

  def resolve_vendor_mcp_exe(self, server_name: str, install_root: str) -> str:
    return _resolve_local_vendor_exe(
        server_name, install_root, os_family=self.os_family
    )

  def run_vendor_mcp_stdio(
      self,
      server_name: str,
      exe_path: str,
      requests: Sequence[Mapping[str, Any]],
      *,
      install_root: str,
      timeout_sec: float = 30.0,
  ) -> dict[str, Any]:
    del server_name
    if not pathlib.Path(exe_path).is_file():
      raise HostError(
          "VENDOR_MCP_NOT_FOUND",
          f"Vendor MCP binary does not exist: {exe_path!r}",
      )
    env = build_ads_runtime_env(
        install_root, os_family=self.os_family, base_env=os.environ
    )
    payload = json.dumps({
        "exe": exe_path,
        "requests": list(requests),
        "timeout_sec": timeout_sec,
        "env": {
            "HPEESOF_DIR": env.get("HPEESOF_DIR", ""),
            "PYTEST_ADDOPTS": env["PYTEST_ADDOPTS"],
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    })
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _STDIO_RELAY_HELPER_PY],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout_sec + 10.0,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
      raise HostError(
          "VENDOR_MCP_RELAY_FAILED",
          f"Vendor MCP relay exited with {proc.returncode}:"
          f" {proc.stderr[-300:]}",
      )
    return json.loads(proc.stdout.strip().splitlines()[-1])


class LocalLinuxHost(_LocalPosixOrWinBase):
  """Explicit-only Linux execution host (`target='linux'`)."""

  os_family = "linux"
  transport = "local_linux"

  def discover_install_roots(self) -> list[str]:
    roots: list[str] = []
    for env_k in ("HPEESOF_DIR", "ADS_INSTALL_DIR"):
      val = os.environ.get(env_k, "").strip()
      if val and pathlib.Path(val).is_dir():
        roots.append(val)
    roots.extend(_ads_roots_from_path(("hpeesofsim", "ads")))
    home_dir = pathlib.Path.home()
    search_parents = (
        "/opt/keysight",
        "/opt",
        "/usr/local/keysight",
        str(home_dir),
        str(home_dir / "keysight"),
    )
    for parent in dict.fromkeys(search_parents):
      p = pathlib.Path(parent)
      if p.is_dir():
        for child in p.glob("ADS*"):
          if child.is_dir() and (
              (child / "bin" / "ads").exists()
              or (child / "bin" / "hpeesofsim").exists()
          ):
            roots.append(str(child))
    return sorted(set(roots), key=natural_sort_key)

  def _find_lmutil(self, install_root: str) -> str | None:
    root = pathlib.Path(install_root)
    cands = list(root.glob("Licensing/*/linux_x86_64/bin/lmutil")) + [
        root / "Licensing" / "bin" / "lmutil"
    ]
    for c in cands:
      if c.is_file():
        return str(c)
    return shutil.which("lmutil")

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    roots = self.discover_install_roots()
    chosen = (
        self.resolve_install_root(install_dir) if (install_dir or roots) else ""
    )
    return {
        "os_family": "linux",
        "transport": self.transport,
        "discovered_install_roots": roots,
        "selected_install_root": chosen or None,
        "bundled_python_exe": (
            f"{chosen}/tools/python/bin/python3" if chosen else None
        ),
        "lmutil_path": self._find_lmutil(chosen) if chosen else None,
        "license_configured": bool(
            os.environ.get("ADS_LICENSE_FILE")
            or os.environ.get("AGILEESOFD_LICENSE_FILE")
        ),
    }

  def check_license_tcp_preflight(
      self,
      *,
      lic_spec: str = "",
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    return license_preflight.check_license_preflight(
        suite="ads",
        env_vars=ADS_LICENSE_ENV_VARS,
        raw_spec=lic_spec,
        default_port=ADS_DEFAULT_LICENSE_PORT,
        timeout_s=timeout_s,
        is_windows=False,
        force=force,
        force_refresh=force_refresh,
    )

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    lmutil = self._find_lmutil(chosen)
    lic = (
        os.environ.get("ADS_LICENSE_FILE")
        or os.environ.get("AGILEESOFD_LICENSE_FILE")
        or os.environ.get("LM_LICENSE_FILE")
        or ""
    )
    if not lmutil or not lic:
      return {
          "install_root": chosen,
          "lmutil_found": bool(lmutil),
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic) if lic else None,
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
      }
    preflight = self.check_license_tcp_preflight(lic_spec=lic)
    if not preflight.ok:
      return {
          "ok": False,
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic),
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
          "message": preflight.error_message,
          **preflight.to_error_details(),
      }
    cmd = [lmutil, "lmstat", "-c", lic] + (
        ["-f", feature] if feature else ["-a"]
    )
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=20, check=False
    )
    ok = proc.returncode == 0
    feats = parse_lmstat_features(proc.stdout) if ok else None
    matched = feats.get(feature) if (feats and feature) else None
    return {
        "install_root": chosen,
        "lmutil_found": True,
        "lmstat_succeeded": ok,
        "verified_seats": ok,
        "license_source": scrub_license_endpoints(lic),
        "features": feats,
        "requested_feature": feature or None,
        "feature_available": (
            bool(matched and matched["available"] > 0)
            if (ok and feature)
            else (True if ok else None)
        ),
        "total_seats": (
            (matched["issued"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["issued"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
        "in_use_seats": (
            (matched["in_use"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["in_use"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
        "available_seats": (
            (matched["available"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["available"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
    }

  def list_processes(self) -> list[dict[str, Any]]:
    proc = subprocess.run(
        ["ps", "-eo", "pid=,comm=,args="],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    out: list[dict[str, Any]] = []
    for ln in proc.stdout.splitlines():
      parts = ln.strip().split(None, 2)
      if len(parts) >= 2 and parts[0].isdigit():
        out.append({
            "pid": int(parts[0]),
            "name": parts[1],
            "command_line": parts[2] if len(parts) > 2 else parts[1],
        })
    return out

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    del mode
    wd = pathlib.Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    stdout_p = wd / "stdout.log"
    stderr_p = wd / "stderr.log"
    rc_p = wd / ".ads_exit_code"
    env = build_ads_runtime_env(
        install_root,
        os_family="linux",
        base_env=os.environ,
        extra_env=extra_env,
    )
    runner = (
        "import json, subprocess, sys\n"
        "argv, wd, out_p, err_p, rc_p = json.loads(sys.argv[1])\n"
        "with open(out_p, 'wb') as out_f, open(err_p, 'wb') as err_f:\n"
        "  p = subprocess.run(argv, cwd=wd, stdout=out_f, stderr=err_f)\n"
        "with open(rc_p, 'w', encoding='utf-8') as f:\n"
        "  f.write(str(p.returncode) + '\\n')\n"
    )
    payload = json.dumps(
        [list(argv), str(wd), str(stdout_p), str(stderr_p), str(rc_p)]
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", runner, payload],
        cwd=str(wd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return SpawnedProcess(
        pid=proc.pid,
        command=tuple(argv),
        work_dir=str(wd),
        stdout_path=str(stdout_p),
        stderr_path=str(stderr_p),
    )

  def is_pid_running(self, pid: int) -> bool:
    if pid <= 0:
      return False
    try:
      os.kill(pid, 0)
      return True
    except OSError:
      return False

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    del child_pid
    if pid <= 0:
      return False
    try:
      os.kill(pid, 15)
      return True
    except OSError:
      return False

  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    del pid, child_pid, expected_title, dismiss_license_warning
    raise HostError(
        "GUI_CAPTURE_UNSUPPORTED_ON_LINUX",
        "GUI window capture requires a Windows desktop session.",
    )


class LocalWindowsHost(_LocalPosixOrWinBase):
  """Native Windows execution host when MCP runs directly on Windows."""

  os_family = "windows"
  transport = "local_windows"

  def discover_install_roots(self) -> list[str]:
    roots: list[str] = []
    for env_k in ("ADS_INSTALL_DIR", "HPEESOF_DIR"):
      val = os.environ.get(env_k, "").strip()
      if val and pathlib.Path(val).is_dir():
        roots.append(val)
    roots.extend(_ads_roots_from_path(("ads.exe", "hpeesofsim.exe")))
    pf = pathlib.Path(
        os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
    )
    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/")
    search_parents: list[pathlib.Path] = [
        pf / "Keysight",
        pathlib.Path(f"{sys_drive}\\Keysight"),
        pathlib.Path(r"D:\Program Files\Keysight"),
        pathlib.Path(r"D:\Keysight"),
    ]
    for base in dict.fromkeys(search_parents):
      if base.is_dir():
        for child in base.glob("ADS*"):
          if child.is_dir() and (
              (child / "bin" / "ads.exe").is_file()
              or (child / "bin" / "hpeesofsim.exe").is_file()
          ):
            roots.append(str(child))
    return sorted(set(roots), key=natural_sort_key)

  def _find_lmutil(self, install_root: str) -> str | None:
    """Locates `lmutil.exe` via PATH, `%ProgramFiles%`, or `install_root`."""
    which_hit = shutil.which("lmutil.exe") or shutil.which("lmutil")
    if which_hit:
      return which_hit
    pf = pathlib.Path(
        os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
    )
    shared = pf / "Keysight" / "EEsof_License_Tools" / "bin" / "lmutil.exe"
    if shared.is_file():
      return str(shared)
    if install_root:
      root = pathlib.Path(install_root)
      for c in root.glob("Licensing/*/win32_64/bin/lmutil.exe"):
        if c.is_file():
          return str(c)
    return None

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    roots = self.discover_install_roots()
    chosen = (
        self.resolve_install_root(install_dir) if (install_dir or roots) else ""
    )
    return {
        "os_family": "windows",
        "transport": self.transport,
        "discovered_install_roots": roots,
        "selected_install_root": chosen or None,
        "bundled_python_exe": (
            f"{chosen}\\tools\\python\\python.exe" if chosen else None
        ),
        "lmutil_path": self._find_lmutil(chosen) if chosen else None,
        "license_configured": bool(
            os.environ.get("ADS_LICENSE_FILE")
            or os.environ.get("AGILEESOFD_LICENSE_FILE")
        ),
    }

  @staticmethod
  def _read_windows_registry_license() -> str:
    if os.name != "nt":
      return ""
    winreg: Any = None
    try:
      winreg = importlib.import_module("winreg")
    except ImportError:
      return ""
    reg_probes = (
        (
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Keysight\EEsof License Configuration",
            ("ADS_LICENSE_FILE", "AGILEESOFD_LICENSE_FILE"),
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Keysight\EEsof License Configuration",
            ("ADS_LICENSE_FILE", "AGILEESOFD_LICENSE_FILE"),
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Environment",
            ("ADS_LICENSE_FILE", "AGILEESOFD_LICENSE_FILE"),
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
            ("ADS_LICENSE_FILE", "AGILEESOFD_LICENSE_FILE"),
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\FLEXlm License Manager",
            ("AGILEESOFD_LICENSE_FILE", "ADS_LICENSE_FILE"),
        ),
    )
    for root_hive, subkey, val_names in reg_probes:
      try:
        with winreg.OpenKey(root_hive, subkey) as key:
          for vname in val_names:
            try:
              val, _ = winreg.QueryValueEx(key, vname)
              if val and str(val).strip():
                return str(val).strip()
            except OSError:
              continue
      except OSError:
        continue
    return ""

  def check_license_tcp_preflight(
      self,
      *,
      lic_spec: str = "",
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    extra = (self._read_windows_registry_license(),) if not lic_spec else ()
    return license_preflight.check_license_preflight(
        suite="ads",
        env_vars=ADS_LICENSE_ENV_VARS,
        raw_spec=lic_spec,
        extra_specs=extra,
        default_port=ADS_DEFAULT_LICENSE_PORT,
        timeout_s=timeout_s,
        is_windows=True,
        force=force,
        force_refresh=force_refresh,
    )

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    lmutil = self._find_lmutil(chosen)
    lic = (
        os.environ.get("ADS_LICENSE_FILE")
        or os.environ.get("AGILEESOFD_LICENSE_FILE")
        or os.environ.get("LM_LICENSE_FILE")
        or self._read_windows_registry_license()
        or ""
    )
    if not lmutil or not lic:
      return {
          "install_root": chosen,
          "lmutil_found": bool(lmutil),
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic) if lic else None,
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
      }
    preflight = self.check_license_tcp_preflight(lic_spec=lic)
    if not preflight.ok:
      return {
          "ok": False,
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic),
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
          "message": preflight.error_message,
          **preflight.to_error_details(),
      }

    def _run_lmstat(argv: Sequence[str]) -> tuple[int, str, bool]:
      try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=25, check=False
        )
        return (
            proc.returncode,
            f"{proc.stdout or ''}\n{proc.stderr or ''}",
            False,
        )
      except subprocess.TimeoutExpired:
        return -1, "", True
      except OSError:
        return -1, "", False

    cmd = [lmutil, "lmstat", "-c", lic] + (
        ["-f", feature] if feature else ["-a"]
    )
    _, out_txt, _ = _run_lmstat(cmd)
    feats: dict[str, dict[str, int]] | None = (
        parse_lmstat_features(out_txt) if out_txt else None
    ) or None
    if not feats:
      endpoints = [s.strip() for s in lic.split(";") if s.strip()] or [lic]
      for ep in endpoints[:3]:
        fb_cmd = [lmutil, "lmstat", "-c", ep, "-i"] + (
            [feature] if feature else []
        )
        _, fb_txt, timed_out = _run_lmstat(fb_cmd)
        feats = (parse_lmstat_features(fb_txt) if fb_txt else None) or None
        if feats:
          break
        if feature and not timed_out:
          _, fb_all_txt, _ = _run_lmstat([lmutil, "lmstat", "-c", ep, "-i"])
          feats = (
              parse_lmstat_features(fb_all_txt) if fb_all_txt else None
          ) or None
          if feats:
            break
    ok = bool(feats)
    matched = _match_requested_feature(feats, feature)
    return {
        "install_root": chosen,
        "lmutil_found": True,
        "lmstat_succeeded": ok,
        "verified_seats": ok,
        "license_source": scrub_license_endpoints(lic),
        "features": feats,
        "requested_feature": feature or None,
        "feature_available": (
            bool(matched and matched["available"] > 0)
            if (ok and feature)
            else (True if ok else None)
        ),
        "total_seats": (
            (matched["issued"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["issued"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
        "in_use_seats": (
            (matched["in_use"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["in_use"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
        "available_seats": (
            (matched["available"] if matched else 0)
            if (ok and feature)
            else (
                sum(v["available"] for v in feats.values())
                if (ok and feats is not None)
                else None
            )
        ),
    }

  def list_processes(self) -> list[dict[str, Any]]:
    proc = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    out: list[dict[str, Any]] = []
    for ln in proc.stdout.splitlines():
      parts = [p.strip('"') for p in ln.split('","')]
      if len(parts) >= 2 and parts[1].isdigit():
        out.append({
            "pid": int(parts[1]),
            "name": parts[0],
            "command_line": parts[0],
        })
    return out

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    wd = pathlib.Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    stdout_p = wd / "stdout.log"
    stderr_p = wd / "stderr.log"
    rc_p = wd / ".ads_exit_code"
    env = build_ads_runtime_env(
        install_root,
        os_family="windows",
        base_env=os.environ,
        extra_env=extra_env,
    )
    if mode.strip().lower() in ("gui", "gui_session1"):
      out_fh = stdout_p.open("wb")
      err_fh = stderr_p.open("wb")
      try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(wd),
            env=env,
            stdout=out_fh,
            stderr=err_fh,
        )
      finally:
        out_fh.close()
        err_fh.close()
      return SpawnedProcess(
          pid=proc.pid,
          command=tuple(argv),
          work_dir=str(wd),
          stdout_path=str(stdout_p),
          stderr_path=str(stderr_p),
      )

    runner = (
        "import json, subprocess, sys\n"
        "argv, wd, out_p, err_p, rc_p = json.loads(sys.argv[1])\n"
        "with open(out_p, 'wb') as out_f, open(err_p, 'wb') as err_f:\n"
        "  p = subprocess.run(argv, cwd=wd, stdout=out_f, stderr=err_f)\n"
        "with open(rc_p, 'w', encoding='utf-8') as f:\n"
        "  f.write(str(p.returncode) + '\\n')\n"
    )
    payload = json.dumps(
        [list(argv), str(wd), str(stdout_p), str(stderr_p), str(rc_p)]
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", runner, payload],
        cwd=str(wd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return SpawnedProcess(
        pid=proc.pid,
        command=tuple(argv),
        work_dir=str(wd),
        stdout_path=str(stdout_p),
        stderr_path=str(stderr_p),
    )

  def is_pid_running(self, pid: int) -> bool:
    if pid <= 0:
      return False
    return any(p["pid"] == pid for p in self.list_processes())

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    if pid <= 0:
      return False
    killed = False
    for target_pid in [p for p in (child_pid, pid) if p and p > 0]:
      proc = subprocess.run(
          ["taskkill", "/PID", str(target_pid), "/T", "/F"],
          capture_output=True,
          text=True,
          timeout=10,
          check=False,
      )
      if proc.returncode == 0:
        killed = True
    return killed




_BRIDGE_HOST_CLS: Any = None


# ---------------------------------------------------------------------------
# HostRouter
# ---------------------------------------------------------------------------
class HostRouter:
  """Selects the appropriate `ExecutionHost` per request `(target, host)`."""

  def __init__(
      self,
      *,
      default_host: ExecutionHost | None = None,
      fake_mode: bool | None = None,
  ) -> None:
    env_fake = os.environ.get("ADS_MCP_FAKE_HOST", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    self._fake_mode = env_fake if fake_mode is None else bool(fake_mode)
    self._default_host = default_host
    self._fake_win = FakeHost(os_family="windows")
    self._fake_linux = FakeHost(os_family="linux")

  def select(self, target: str = "auto", host: str = "") -> ExecutionHost:
    """Returns the execution host matching `target` (`auto|windows|linux|local|remote`)."""
    norm_target = (target or "auto").strip().lower()
    if norm_target == "auto":
      env_t = os.environ.get("ADS_MCP_TARGET", "").strip().lower()
      if env_t in ("windows", "linux", "local", "remote"):
        norm_target = env_t

    if norm_target not in ("auto", "windows", "linux", "local", "remote"):
      raise HostError(
          "INVALID_TARGET",
          f"Unsupported target {target!r}; expected 'auto', 'windows',"
          " 'linux', 'local', or 'remote'.",
      )

    if host and host.strip():
      host = validate_host_alias(host)

    if self._default_host is not None and not host.strip():
      if norm_target == "linux" and self._default_host.is_fake:
        return self._fake_linux
      return self._default_host

    if self._fake_mode:
      return self._fake_linux if norm_target == "linux" else self._fake_win

    if norm_target == "linux":
      if sys.platform == "win32":
        raise HostError(
            "HOST_UNAVAILABLE",
            "Explicit `target='linux'` cannot run locally from Windows.",
        )
      return LocalLinuxHost()

    if _BRIDGE_HOST_CLS is not None:
      if norm_target == "local":
        if sys.platform == "win32":
          return LocalWindowsHost()
        linux_host = LocalLinuxHost()
        if linux_host.discover_install_roots():
          return linux_host
        return _BRIDGE_HOST_CLS(host_alias=host)

      if norm_target == "remote":
        return _BRIDGE_HOST_CLS(host_alias=host)

      # Windows-primary (`auto` or `windows`):
      if sys.platform == "win32" and not host.strip():
        return LocalWindowsHost()
      return _BRIDGE_HOST_CLS(host_alias=host)

    # Local-only mode (external bundle without remote bridge):
    if norm_target == "remote":
      raise HostError(
          "HOST_UNAVAILABLE",
          "Remote execution is unavailable in local-only mode.",
      )
    if norm_target == "windows" and sys.platform != "win32":
      raise HostError(
          "HOST_UNAVAILABLE",
          "Explicit `target='windows'` requires running locally on Windows.",
      )
    if host.strip():
      raise HostError(
          "HOST_UNAVAILABLE",
          "Explicit `host` routing is unavailable in local-only mode.",
      )
    if sys.platform == "win32":
      return LocalWindowsHost()
    return LocalLinuxHost()


def preview_os_family(target: str = "auto") -> str:
  """Returns the target OS family ('windows' or 'linux') for dry-run."""
  norm = (target or "auto").strip().lower()
  if norm == "auto":
    env_t = os.environ.get("ADS_MCP_TARGET", "").strip().lower()
    if env_t in ("windows", "linux", "local", "remote"):
      norm = env_t
  if norm == "linux":
    return "linux"
  if norm == "local":
    return "windows" if sys.platform == "win32" else "linux"
  return "windows"


@dataclasses.dataclass(frozen=True)
class ExecutionContext:
  """Resolved or dry-run-fallback host and ADS install context.

  Attributes:
    exec_host: Selected `ExecutionHost`, or `None` during offline fallback.
    install_root: Discovered ADS root, explicit `install_dir`, or placeholder.
    os_family: Target OS family (`'windows'` or `'linux'`).
    host_resolved: Whether host selection and install discovery succeeded.
    warning: Diagnostic warning when falling back offline, else `''`.
  """

  exec_host: ExecutionHost | None
  install_root: str
  os_family: str
  host_resolved: bool
  warning: str = ""


def resolve_execution_context(
    router: HostRouter,
    *,
    target: str = "auto",
    host: str = "",
    install_dir: str = "",
    vendor_server: str = "",
    dry_run: bool = False,
) -> tuple[ExecutionContext, str]:
  """Resolves host, install root, and optional vendor MCP executable.

  When `dry_run` is True and a host/install discovery `HostError` occurs
  (such as `HOST_NOT_CONFIGURED`, `HOST_UNAVAILABLE`, or `ADS_NOT_INSTALLED`),
  returns a non-resolved preview context instead of raising, while still
  propagating `INVALID_TARGET`.

  Args:
    router: HostRouter instance used to select an execution backend.
    target: Requested target routing hint.
    host: Optional remote host alias.
    install_dir: Optional explicit ADS installation root.
    vendor_server: Optional vendor MCP server name to resolve.
    dry_run: Whether to fall back to offline preview metadata on HostError.

  Returns:
    Tuple `(context, vendor_exe_path)` where `vendor_exe_path` is `''` unless
    `vendor_server` was provided and resolved on `exec_host`.
  """
  try:
    exec_host = router.select(target, host)
    install_root = exec_host.resolve_install_root(install_dir)
    vendor_exe = (
        exec_host.resolve_vendor_mcp_exe(vendor_server, install_root)
        if vendor_server
        else ""
    )
    return (
        ExecutionContext(
            exec_host=exec_host,
            install_root=install_root,
            os_family=exec_host.os_family,
            host_resolved=True,
        ),
        vendor_exe,
    )
  except HostError as exc:
    if not dry_run or exc.code == "INVALID_TARGET":
      raise
    os_fam = preview_os_family(target)
    placeholder_root = install_dir.strip() or "<HPEESOF_DIR>"
    warning = (
        f"Host/ADS preview fallback ({exc.code}): {exc.message} Live execution"
        " requires a configured host and ADS installation."
    )
    return (
        ExecutionContext(
            exec_host=None,
            install_root=placeholder_root,
            os_family=os_fam,
            host_resolved=False,
            warning=warning,
        ),
        "",
    )
