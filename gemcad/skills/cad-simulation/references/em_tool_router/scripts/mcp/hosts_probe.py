r"""Host topology summary and read-only live probe for `em-tool-router`.

Implements `describe_eda_hosts(probe=False, host=None)`:
- By default (`probe=False`), returns a zero-I/O static summary of Linux and
  Windows EDA suite capabilities, setting `license_seats = "unknown"` and
  `verified_seats = False` for every suite.
- When `probe=True`, performs a strictly read-only inspection of the local host
  environment (never bare `ssh`, never launching or terminating EDA processes,
  and never touching GUI windows).
- License seat counts are reported ONLY when a real `lmutil lmstat` invocation
  returns exit code 0 with parsed feature lines; otherwise `license_seats`
  remains `"unknown"` (`verified_seats = False`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import os
import pathlib
import re
import shutil
import subprocess
import sys

from typing import Any

if __package__:
  from . import license_preflight  # pylint: disable=g-import-not-at-top
else:
  import license_preflight  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_ROUTER_LICENSE_ENV_VARS: tuple[str, ...] = (
    "LM_LICENSE_FILE",
    "ANSYSLMD_LICENSE_FILE",
    "CDS_LIC_FILE",
    "AGILEESOFD_LICENSE_FILE",
    "CSTD_LICENSE_FILE",
    "CST_LICENSE_FILE",
)

_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")

_LICENSE_ENDPOINT_RE = re.compile(
    r"(?:\b\d{1,5}@|\b@)[A-Za-z0-9_.-]+(?:\.[A-Za-z0-9_.-]+)*"
)
_FQDN_RE = re.compile(
    r"\b[A-Za-z0-9][-A-Za-z0-9_]{1,62}\."
    r"(?:corp|internal|local|lan|ad|net|com|org)"
    r"(?:\.[A-Za-z0-9_.-]+)*\b",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_HOME_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9_.-]+|[A-Za-z]:\\Users\\[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)

_LMSTAT_USERS_RE = re.compile(
    r"Users of ([A-Za-z0-9_.-]+):\s*\(Total of (\d+) licenses? issued;\s*"
    r"Total of (\d+) licenses? in use\)",
    re.IGNORECASE,
)
_LMSTAT_FATAL_RE = re.compile(
    r"Cannot connect to license server|Error getting status|"
    r"License server machine is down|No socket connection|"
    r"Cannot read data from license server",
    re.IGNORECASE,
)

FAKE_HOST_ENV_VARS: tuple[str, ...] = (
    "EM_ROUTER_MCP_FAKE_HOST",
    "ROUTER_MCP_FAKE_HOST",
    "MCP_FAKE_HOST",
    "CST_MCP_FAKE_HOST",
    "ADS_MCP_FAKE_HOST",
    "SIGRITY_MCP_FAKE_HOST",
)

_WINDOWS_VIA_BRIDGE = False
_ANSYS_NOTES = (
    "PyEDB and HFSS run on Linux and Windows; Q3D/Q2D/Nexxim COM solves run on"
    " Windows when Linux COM shims are unavailable."
)
_ADS_NOTES = (
    "hpeesofsim, dataset tools, and Momentum run on Linux and Windows;"
    " interactive GUI capture runs on a local Windows desktop session."
)
_CST_NOTES = (
    "Runs natively on Windows using bundled Opera Python and idemmp_* CLI"
    " tools."
)

STATIC_SUITES: tuple[dict[str, Any], ...] = (
    {
        "suite_id": "ansys",
        "product": (
            "Ansys Electronics Desktop (HFSS / SIwave / Q3D / Q2D / PyEDB)"
        ),
        "skill_name": "ansys-simulation",
        "mcp_server": "ansys-simulation",
        "linux_native": True,
        "windows_native": True,
        "windows_via_bridge": _WINDOWS_VIA_BRIDGE,
        "notes": _ANSYS_NOTES,
    },
    {
        "suite_id": "sigrity",
        "product": (
            "Cadence Sigrity (PowerDC / PowerSI / Clarity 3D / PowerTree /"
            " OptimizePI / Celsius / PSpice)"
        ),
        "skill_name": "sigrity-simulation",
        "mcp_server": "sigrity-simulation",
        "linux_native": True,
        "windows_native": True,
        "windows_via_bridge": _WINDOWS_VIA_BRIDGE,
        "notes": (
            "PowerDC, PowerSI, PowerTree, Clarity 3D, and extracta run in"
            " headless batch on both Linux and Windows."
        ),
    },
    {
        "suite_id": "ads",
        "product": (
            "Keysight ADS (hpeesofsim / ChannelSim / Momentum / LineCalc /"
            " RFPro / SIPro / PIPro)"
        ),
        "skill_name": "ads-simulation",
        "mcp_server": "ads-simulation",
        "linux_native": True,
        "windows_native": True,
        "windows_via_bridge": _WINDOWS_VIA_BRIDGE,
        "notes": _ADS_NOTES,
    },
    {
        "suite_id": "cst",
        "product": (
            "CST Studio Suite (MWS Time/Freq Domain / PCB Studio / IdEM /"
            " FEST3D / SPARK3D / Opera)"
        ),
        "skill_name": "cst-simulation",
        "mcp_server": "cst-simulation",
        "linux_native": False,
        "windows_native": True,
        "windows_via_bridge": _WINDOWS_VIA_BRIDGE,
        "notes": _CST_NOTES,
    },
    {
        "suite_id": "allegro",
        "product": "Cadence Allegro PCB Editor (SKILL .il & batch .scr)",
        "skill_name": "cadence-allegro",
        "mcp_server": None,
        "linux_native": True,
        "windows_native": True,
        "windows_via_bridge": _WINDOWS_VIA_BRIDGE,
        "notes": (
            "Driven via SKILL (.il) and batch (.scr) scripts; pairs with"
            " sigrity-simulation.allegro_extracta for ASCII .brd inspection."
        ),
    },
)


class HostProbeError(RuntimeError):
  """Structured validation or execution error during host description."""

  def __init__(self, code: str, message: str) -> None:
    """Initializes the error with a stable code and message."""
    super().__init__(message)
    self.code = code
    self.message = message


def scrub_sensitive_endpoints(text: str) -> str:
  """Redacts license endpoints, FQDNs, IPv4s, and user home directories."""
  if not text:
    return text
  out = _LICENSE_ENDPOINT_RE.sub("<redacted-license-endpoint>", text)
  out = _FQDN_RE.sub("<redacted-host>", out)
  out = _HOME_PATH_RE.sub("<redacted-home>", out)
  out = _IPV4_RE.sub("<redacted-ip>", out)
  return out


def parse_lmstat_output(output: str) -> dict[str, dict[str, int]]:
  """Parses `lmutil lmstat` stdout into `{feature: {issued, in_use, available}}`."""
  if not output or _LMSTAT_FATAL_RE.search(output):
    return {}
  features: dict[str, dict[str, int]] = {}
  for match in _LMSTAT_USERS_RE.finditer(output):
    feature_name = match.group(1)
    issued = int(match.group(2))
    in_use = int(match.group(3))
    features[feature_name] = {
        "issued": issued,
        "in_use": in_use,
        "available": max(0, issued - in_use),
    }
  return features


def summarize_lmstat_seats(
    rc: int, stdout: str, stderr: str = ""
) -> dict[str, Any]:
  """Builds a truthful seat summary from a real `lmstat` run."""
  combined = f"{stdout}\n{stderr}"
  if rc != 0:
    return {
        "license_seats": "unknown",
        "verified_seats": False,
        "lmstat_succeeded": False,
        "features": None,
    }
  features = parse_lmstat_output(combined)
  if not features:
    return {
        "license_seats": "unknown",
        "verified_seats": False,
        "lmstat_succeeded": False,
        "features": None,
    }
  total_issued = sum(item["issued"] for item in features.values())
  total_in_use = sum(item["in_use"] for item in features.values())
  total_avail = sum(item["available"] for item in features.values())
  return {
      "license_seats": {
          "issued": total_issued,
          "in_use": total_in_use,
          "available": total_avail,
          "feature_count": len(features),
      },
      "verified_seats": True,
      "lmstat_succeeded": True,
      "features": features,
  }


def is_env_fake_mode() -> bool:
  """Returns True when any hermetic fake-host environment variable is set."""
  return any(
      os.environ.get(key, "").strip().lower() in ("1", "true", "yes")
      for key in FAKE_HOST_ENV_VARS
  )


def _validate_host_alias(host: str | None) -> str:
  """Validates optional `host` string against metacharacters/whitespace."""
  if host is None:
    return ""
  cleaned = host.strip()
  if not cleaned:
    return ""
  if not _HOST_ALIAS_RE.fullmatch(cleaned):
    raise HostProbeError(
        "INVALID_ARGUMENT",
        f"Invalid host alias {host!r}; only alphanumeric characters, '.', '_',"
        " '-', ':', and '@' are permitted.",
    )
  return cleaned


def _discover_bridge_client_path() -> pathlib.Path | None:
  """Locates an optional remote host client script, or returns `None`."""
  return None


def _load_bridge_module(script_path: pathlib.Path | None = None) -> Any | None:
  """Loads an optional remote host client module at runtime, or returns `None`."""
  loaded: Any | None = None
  _ = script_path
  return loaded


def _resolve_configured_windows_host(
    explicit_host: str = "",
    state_dir: pathlib.Path | None = None,
) -> str:
  """Resolves a configured remote Windows host alias, or `""` in local mode."""
  resolved = ""
  _ = (explicit_host, state_dir)
  return resolved


def _build_static_payload(host_alias: str = "") -> dict[str, Any]:
  """Builds the default (`probe=False`) static host summary."""
  suites_out = []
  for item in STATIC_SUITES:
    entry = dict(item)
    entry["license_seats"] = "unknown"
    entry["verified_seats"] = False
    suites_out.append(entry)

  transport_policy = "Runs natively on the local Linux or Windows host."
  linux_host: dict[str, Any] = {
      "os_family": "linux",
      "execution_mode": "native_local",
      "supported_skills": [
          "ansys-simulation",
          "sigrity-simulation",
          "ads-simulation",
          "cadence-allegro",
          "em-tool-router",
      ],
      "license_seats": "unknown",
      "verified_seats": False,
  }
  windows_host: dict[str, Any] = {
      "os_family": "windows",
      "execution_mode": "native_local",
      "supported_skills": [
          "ansys-simulation",
          "sigrity-simulation",
          "ads-simulation",
          "cst-simulation",
          "cadence-allegro",
      ],
      "license_seats": "unknown",
      "verified_seats": False,
  }

  return {
      "probed": False,
      "transport_policy": transport_policy,
      "requested_host": "<configured-windows-host>" if host_alias else None,
      "hosts": {
          "linux": linux_host,
          "windows": windows_host,
      },
      "suites": suites_out,
  }


def _probe_local_linux(
    run_cmd: Callable[[Sequence[str], float], tuple[int, str, str]],
) -> dict[str, Any]:
  """Performs a fast read-only local Linux environment & optional lmstat check."""
  if os.name == "nt":
    return {
        "os_family": "linux",
        "platform": sys.platform,
        "reachable": False,
        "execution_mode": "native_local",
        "suite_env_detected": None,
        "lmutil_found": False,
        "license_seats": "unknown",
        "verified_seats": False,
        "lmstat_succeeded": False,
        "reason": "Not running on a Linux host (local-only mode).",
    }
  env_detected = {
      "ansys": bool(
          os.environ.get("AEDT_INSTALL_DIR", "").strip()
          or any(
              (k.startswith("ANSYSEM_ROOT") or k.startswith("AWP_ROOT"))
              and bool(v.strip())
              for k, v in os.environ.items()
          )
          or shutil.which("ansysedt")
      ),
      "sigrity": bool(
          os.environ.get("SIGRITY_INSTALL_DIR", "").strip()
          or os.environ.get("SIGRITY_LINUX_INSTALL_DIR", "").strip()
          or os.environ.get("SIGRITY_HOME", "").strip()
          or os.environ.get("SIGRITY_ROOT", "").strip()
          or os.environ.get("SIGRITY_EDA_DIR", "").strip()
          or os.environ.get("CDS_SPB_ROOT", "").strip()
          or shutil.which("powersi")
          or shutil.which("powerdc")
      ),
      "ads": bool(
          os.environ.get("HPEESOF_DIR", "").strip()
          or os.environ.get("ADS_INSTALL_DIR", "").strip()
          or shutil.which("hpeesofsim")
          or shutil.which("ads")
      ),
      "cst": bool(
          os.environ.get("CST_INSTALL_DIR", "").strip()
          or os.environ.get("CST_STUDIO_DIR", "").strip()
          or shutil.which("cst_design_environment")
      ),
  }
  lmutil_bin = shutil.which("lmutil")
  lic_spec = (
      os.environ.get("LM_LICENSE_FILE", "").strip()
      or os.environ.get("ANSYSLMD_LICENSE_FILE", "").strip()
      or os.environ.get("CDS_LIC_FILE", "").strip()
      or os.environ.get("AGILEESOFD_LICENSE_FILE", "").strip()
  )
  seat_info: dict[str, Any] = {
      "license_seats": "unknown",
      "verified_seats": False,
      "lmstat_succeeded": False,
      "features": None,
  }
  preflight_err: dict[str, Any] = {}
  if lmutil_bin and lic_spec:
    preflight = license_preflight.check_license_preflight(
        suite="em_tool_router",
        env_vars=_ROUTER_LICENSE_ENV_VARS,
        raw_spec=lic_spec,
        is_windows=False,
    )
    if not preflight.ok:
      preflight_err = preflight.to_error_details()
    else:
      first_ep = re.split(r"[:;,]", lic_spec)[0].strip()
      if "@" in first_ep or os.path.isfile(first_ep):
        # If split on ':' broke port@host on Linux, reconstruct from ';'/',':
        first_ep = re.split(r"[;,]", lic_spec)[0].strip()
        if ":" in first_ep and "@" in first_ep:
          first_ep = first_ep.split(":")[0].strip()
      if first_ep:
        rc, out, err = run_cmd(
            [lmutil_bin, "lmstat", "-c", first_ep, "-a"], 6.0
        )
        seat_info = summarize_lmstat_seats(rc, out, err)

  result: dict[str, Any] = {
      "os_family": "linux",
      "platform": sys.platform,
      "reachable": True,
      "execution_mode": "native_local",
      "suite_env_detected": env_detected,
      "lmutil_found": bool(lmutil_bin),
      "license_seats": seat_info["license_seats"],
      "verified_seats": seat_info["verified_seats"],
      "lmstat_succeeded": seat_info["lmstat_succeeded"],
  }
  if preflight_err:
    result.update(preflight_err)
  return result


def _probe_local_windows(
    run_cmd: Callable[[Sequence[str], float], tuple[int, str, str]],
) -> dict[str, Any]:
  """Performs a fast read-only local Windows install & optional lmstat check."""
  if os.name != "nt":
    return {
        "os_family": "windows",
        "execution_mode": "native_local",
        "reachable": False,
        "suite_dirs_detected": None,
        "license_seats": "unknown",
        "verified_seats": False,
        "lmstat_succeeded": False,
        "reason": "Not running on a Windows host (local-only mode).",
    }
  pf_bases: list[pathlib.Path] = []
  for env_k, fallback in (
      ("ProgramFiles", r"C:\Program Files"),
      ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
  ):
    raw_dir = os.environ.get(env_k, "").strip() or fallback
    p_dir = pathlib.Path(raw_dir)
    if p_dir.is_dir() and p_dir not in pf_bases:
      pf_bases.append(p_dir)
  sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/")
  drive_roots: list[pathlib.Path] = [pathlib.Path(f"{sys_drive}\\")]
  for extra_drive in ("D:\\", "E:\\"):
    p_drv = pathlib.Path(extra_drive)
    if p_drv.is_dir() and p_drv not in drive_roots:
      drive_roots.append(p_drv)
  cst_dirs: list[pathlib.Path] = []
  for env_k in ("CST_INSTALL_DIR", "CST_STUDIO_DIR"):
    val = os.environ.get(env_k, "").strip()
    if val and pathlib.Path(val).is_dir():
      cst_dirs.append(pathlib.Path(val))
  for base in pf_bases:
    cst_dirs.extend(sorted(base.glob("CST Studio Suite*")))
  ansys_dir_exists = False
  for base in (*pf_bases, *drive_roots):
    if any(
        (base / sub).exists() for sub in ("AnsysEM", "Ansys Inc", "ANSYS Inc")
    ):
      ansys_dir_exists = True
      break
  ansys_detected = bool(
      os.environ.get("AEDT_INSTALL_DIR", "").strip()
      or any(
          (k.startswith("ANSYSEM_ROOT") or k.startswith("AWP_ROOT"))
          and bool(v.strip())
          for k, v in os.environ.items()
      )
      or shutil.which("ansysedt.exe")
      or ansys_dir_exists
  )
  sigrity_detected = bool(
      os.environ.get("SIGRITY_INSTALL_DIR", "").strip()
      or os.environ.get("SIGRITY_HOME", "").strip()
      or os.environ.get("SIGRITY_ROOT", "").strip()
      or os.environ.get("CDSROOT", "").strip()
      or shutil.which("PowerSI.exe")
      or shutil.which("PowerDC.exe")
      or any((b / "Cadence").exists() for b in (*drive_roots, *pf_bases))
  )
  ads_detected = bool(
      os.environ.get("HPEESOF_DIR", "").strip()
      or os.environ.get("ADS_INSTALL_DIR", "").strip()
      or shutil.which("ads.exe")
      or shutil.which("hpeesofsim.exe")
      or any((b / "Keysight").exists() for b in (*pf_bases, *drive_roots))
  )
  suite_dirs = {
      "ansys": ansys_detected,
      "sigrity": sigrity_detected,
      "ads": ads_detected,
      "cst": bool(cst_dirs or shutil.which("CST DESIGN ENVIRONMENT_AMD64.exe")),
  }
  lmutil_bin = shutil.which("lmutil.exe") or ""
  if not lmutil_bin and cst_dirs:
    cand = cst_dirs[-1] / "License Manager" / "lmutil.exe"
    if cand.is_file():
      lmutil_bin = str(cand)
  lic_raw = ""
  for key in (
      "LM_LICENSE_FILE",
      "CDS_LIC_FILE",
      "ANSYSLMD_LICENSE_FILE",
      "AGILEESOFD_LICENSE_FILE",
      "CSTD_LICENSE_FILE",
      "CST_LICENSE_FILE",
  ):
    val = os.environ.get(key, "").strip()
    if val:
      lic_raw = val
      break
  seat_info: dict[str, Any] = {
      "license_seats": "unknown",
      "verified_seats": False,
      "lmstat_succeeded": False,
      "features": None,
  }
  preflight_err: dict[str, Any] = {}
  if lmutil_bin and lic_raw:
    preflight = license_preflight.check_license_preflight(
        suite="em_tool_router",
        env_vars=_ROUTER_LICENSE_ENV_VARS,
        raw_spec=lic_raw,
        is_windows=True,
    )
    if not preflight.ok:
      preflight_err = preflight.to_error_details()
    else:
      endpoints = [s.strip() for s in re.split(r"[;,]", lic_raw) if s.strip()]
      for ep in endpoints[:2]:
        rc, out_s, err_s = run_cmd([lmutil_bin, "lmstat", "-c", ep, "-a"], 6.0)
        cand_seats = summarize_lmstat_seats(rc, out_s, err_s)
        if cand_seats["verified_seats"]:
          seat_info = cand_seats
          break
  out_win: dict[str, Any] = {
      "os_family": "windows",
      "platform": sys.platform,
      "execution_mode": "native_local",
      "reachable": True,
      "suite_dirs_detected": suite_dirs,
      "lmutil_found": bool(lmutil_bin),
      "license_source": scrub_sensitive_endpoints(lic_raw) if lic_raw else None,
      "license_seats": seat_info["license_seats"],
      "verified_seats": seat_info["verified_seats"],
      "lmstat_succeeded": seat_info["lmstat_succeeded"],
  }
  if preflight_err:
    out_win.update(preflight_err)
  return out_win




def _probe_windows_bridge(
    host_alias: str,
    *,
    bridge_module: Any | None = None,
    state_dir: pathlib.Path | None = None,
    local_runner: (
        Callable[[Sequence[str], float], tuple[int, str, str]] | None
    ) = None,
) -> dict[str, Any]:
  """Probes Windows locally, or via configured remote client when available."""
  result: dict[str, Any] | None = None
  _ = (host_alias, bridge_module, state_dir)
  if result is not None:
    return result
  return _probe_local_windows(local_runner or _default_local_runner)


def _default_local_runner(
    argv: Sequence[str], timeout_s: float
) -> tuple[int, str, str]:
  """Runs a local read-only command (`lmutil lmstat`) with bounded timeout."""
  try:
    proc = subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr
  except (OSError, subprocess.SubprocessError) as exc:
    return 1, "", str(exc)


class HostDescriptorService:
  """Read-only host capability summary and live environment prober."""

  def __init__(
      self,
      *,
      fake_mode: bool | None = None,
      fake_lmstat_output: str | None = None,
      bridge_module: Any | None = None,
      state_dir: pathlib.Path | None = None,
      local_runner: (
          Callable[[Sequence[str], float], tuple[int, str, str]] | None
      ) = None,
  ) -> None:
    """Initializes the host descriptor service.

    Args:
      fake_mode: When True, uses deterministic hermetic probe data. When `None`,
        checks `FAKE_HOST_ENV_VARS`.
      fake_lmstat_output: Optional synthetic `lmstat` stdout for unit-testing
        seat-count parsing in fake mode; when `None`, fake mode leaves seats as
        `"unknown"` unless `lmstat` output is supplied.
      bridge_module: Optional injected remote host client double for tests.
      state_dir: Optional client state directory override for tests.
      local_runner: Optional local command runner override for tests.
    """
    self._fake_mode = (
        is_env_fake_mode() if fake_mode is None else bool(fake_mode)
    )
    self._fake_lmstat_output = fake_lmstat_output
    self._bridge_module = bridge_module
    self._state_dir = state_dir
    self._local_runner = local_runner or _default_local_runner

  def describe_hosts(
      self,
      *,
      probe: bool = False,
      host: str | None = None,
  ) -> dict[str, Any]:
    """Describes Linux and Windows EDA hosts (`probe=False` static by default).

    Args:
      probe: When True, performs a read-only host environment probe. When False,
        returns static OS/suite capabilities with `license_seats = "unknown"`.
      host: Optional target Windows host alias; `None` or `""` uses local or
        configured host defaults.

    Returns:
      Structured host and suite capability dictionary.
    """
    clean_host = _validate_host_alias(host)
    base = _build_static_payload(clean_host)
    if not probe:
      return base

    if self._fake_mode:
      if self._fake_lmstat_output is not None:
        seat_summary = summarize_lmstat_seats(0, self._fake_lmstat_output, "")
      else:
        seat_summary = {
            "license_seats": "unknown",
            "verified_seats": False,
            "lmstat_succeeded": False,
            "features": None,
        }
      win_fake: dict[str, Any] = {
          "os_family": "windows",
          "execution_mode": "native_local",
          "reachable": os.name == "nt",
          "suite_dirs_detected": {
              "ansys": True,
              "sigrity": True,
              "ads": True,
              "cst": True,
          },
          "license_seats": seat_summary["license_seats"],
          "verified_seats": seat_summary["verified_seats"],
          "lmstat_succeeded": seat_summary["lmstat_succeeded"],
      }
      base["probed"] = True
      base["probe_mode"] = "fake_hermetic"
      base["hosts"] = {
          "linux": {
              "os_family": "linux",
              "execution_mode": "native_local",
              "reachable": True,
              "suite_env_detected": {
                  "ansys": True,
                  "sigrity": True,
                  "ads": True,
                  "cst": False,
              },
              "license_seats": seat_summary["license_seats"],
              "verified_seats": seat_summary["verified_seats"],
              "lmstat_succeeded": seat_summary["lmstat_succeeded"],
          },
          "windows": win_fake,
      }
      return base

    linux_probe = _probe_local_linux(self._local_runner)
    win_probe = _probe_windows_bridge(
        clean_host,
        bridge_module=self._bridge_module,
        state_dir=self._state_dir,
        local_runner=self._local_runner,
    )
    base["probed"] = True
    base["probe_mode"] = "live_readonly"
    base["hosts"] = {
        "linux": linux_probe,
        "windows": win_probe,
    }
    return base


validate_host_alias = _validate_host_alias
load_bridge_module = _load_bridge_module
resolve_configured_windows_host = _resolve_configured_windows_host
