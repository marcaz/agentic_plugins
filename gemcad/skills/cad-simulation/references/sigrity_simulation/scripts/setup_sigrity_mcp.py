#!/usr/bin/env python3
"""Self-service setup, registration, and smoke-check CLI for `sigrity-simulation`.

Pure Python standard-library CLI supporting Linux, macOS, and Windows:
  1. `--check [--json]`: Prints a read-only human-readable + JSON environment,
     catalog, execution host, and MCP config readiness report.
  2. `--install [--venv PATH]`: Optionally creates a virtual environment and
     installs `mcp` (`FastMCP`); Day-0 startup already works without `pip` via
     the built-in `stdlib_mcp.py` JSON-RPC 2.0 server.
  3. `--register-mcp [--config PATH]`: Registers the `sigrity-simulation` stdio
     server via the agent CLI (`agy mcp add`) when available (and no custom
     `--config` or env map is required), or safely backs up and atomically
     merges `~/.gemini/config/mcp_config.json`, then runs an `initialize` +
     `tools/list` stdio smoke check.
  4. `--dry-run`: Previews every filesystem, pip, or config write without
     modifying the host.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import datetime
import importlib.util
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import venv

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

SERVER_KEY = "sigrity-simulation"
CORE_PIP_PACKAGES: tuple[str, ...] = ("mcp",)
WINDOWS_CADENCE_PARENT = "C:\\Cadence"
LINUX_EDATOOLS_CADENCE_PARENT = "/opt/cadence"
_HOST_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _sanitize_sys_path() -> None:
  """Removes sibling shadow directories so `mcp` and stdlib import cleanly."""
  scripts_dir = str(pathlib.Path(__file__).resolve().parent)
  mcp_dir = str(pathlib.Path(__file__).resolve().parent / "mcp")
  cleaned: list[str] = []
  for entry in sys.path:
    if not entry:
      continue
    resolved = os.path.abspath(entry)
    if resolved == scripts_dir:
      continue
    cleaned.append(entry)
  if mcp_dir not in cleaned and os.path.isdir(mcp_dir):
    cleaned.append(mcp_dir)
  sys.path[:] = cleaned


_sanitize_sys_path()


def resolve_skill_dir(
    script_path: pathlib.Path | None = None,
) -> pathlib.Path:
  """Resolves the `sigrity_simulation` skill directory (script or test tree)."""
  here = (script_path or pathlib.Path(__file__)).resolve()
  cand_direct = here.parents[1]
  candidates = [cand_direct]
  for cand in candidates:
    if (cand / "references" / "sigrity_apps.json").is_file():
      return cand
  return cand_direct


def default_launcher_path(
    script_path: pathlib.Path | None = None,
) -> pathlib.Path:
  """Returns the canonical `launch_sigrity_simulation_mcp.py` path."""
  here = (script_path or pathlib.Path(__file__)).resolve()
  direct = here.parent / "mcp" / "launch_sigrity_simulation_mcp.py"
  if direct.is_file():
    return direct
  skill_dir = resolve_skill_dir(here)
  fallback = skill_dir / "scripts" / "mcp" / "launch_sigrity_simulation_mcp.py"
  return fallback if fallback.is_file() else direct


def default_mcp_config_path(
    *, home_dir: pathlib.Path | None = None
) -> pathlib.Path:
  """Returns `~/.gemini/config/mcp_config.json`."""
  home = home_dir if home_dir is not None else pathlib.Path.home()
  return home / ".gemini" / "config" / "mcp_config.json"


def default_setup_venv_dir(
    *, home_dir: pathlib.Path | None = None
) -> pathlib.Path:
  """Returns `~/.gemini/venvs/sigrity-simulation`."""
  home = home_dir if home_dir is not None else pathlib.Path.home()
  return home / ".gemini" / "venvs" / SERVER_KEY


def venv_python_path(
    venv_dir: pathlib.Path, *, os_name: str | None = None
) -> pathlib.Path:
  """Returns the platform-appropriate Python binary path inside `venv_dir`."""
  active_os = os.name if os_name is None else os_name
  if active_os == "nt":
    return venv_dir / "Scripts" / "python.exe"
  return venv_dir / "bin" / "python3"


def validate_host_alias(host: str) -> str:
  """Validates an optional execution host alias."""
  cleaned = host.strip()
  if not cleaned:
    return ""
  if not _HOST_TOKEN_RE.match(cleaned):
    raise ValueError(
        f"Invalid --host value {host!r}: expected letters, digits, '.', '_',"
        " or '-' without spaces or shell metacharacters."
    )
  return cleaned


def _natural_sort_key(path_or_name: str) -> list[int | str]:
  base = os.path.basename(path_or_name.rstrip("\\/")).lower()
  parts = re.split(r"(\d+)", base)
  return [int(p) if p.isdigit() else p for p in parts]


def _scan_local_sigrity_roots(*, os_name: str | None = None) -> list[str]:
  """Scans local filesystem directories for `Sigrity*` installs without RPCs."""
  active_os = os.name if os_name is None else os_name
  override = os.environ.get("SIGRITY_INSTALL_DIR", "").strip()
  roots: list[str] = []
  if override and os.path.isdir(override):
    roots.append(override)
  parent = (
      WINDOWS_CADENCE_PARENT
      if active_os == "nt"
      else LINUX_EDATOOLS_CADENCE_PARENT
  )
  if os.path.isdir(parent):
    try:
      for entry in os.scandir(parent):
        if entry.is_dir() and entry.name.lower().startswith("sigrity"):
          if entry.path not in roots:
            roots.append(entry.path)
    except OSError:
      pass
  return sorted(roots, key=_natural_sort_key)




def has_fastmcp() -> bool:
  """Returns True when `mcp.server.fastmcp` is importable."""
  try:
    return importlib.util.find_spec("mcp.server.fastmcp") is not None
  except (ImportError, ValueError):
    return False


def inspect_mcp_config(config_path: pathlib.Path) -> dict[str, Any]:
  """Inspects `config_path` for an existing `sigrity-simulation` entry."""
  if not config_path.is_file():
    return {
        "config_path": str(config_path),
        "exists": False,
        "has_sigrity_simulation": False,
        "configured_host_env": "",
    }
  try:
    parsed = json.loads(config_path.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as exc:
    return {
        "config_path": str(config_path),
        "exists": True,
        "parse_error": str(exc),
        "has_sigrity_simulation": False,
        "configured_host_env": "",
    }
  servers = parsed.get("mcpServers") if isinstance(parsed, Mapping) else None
  if not isinstance(servers, Mapping):
    servers = {}
  sig_entry = servers.get(SERVER_KEY)
  host_env = ""
  return {
      "config_path": str(config_path),
      "exists": True,
      "has_sigrity_simulation": SERVER_KEY in servers,
      "configured_host_env": host_env,
  }


def collect_environment_report(
    *,
    setup_script_path: pathlib.Path | None = None,
    explicit_host: str = "",
    home_dir: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
  """Collects a fast, read-only local readiness report for `sigrity-simulation`."""
  src_env = os.environ if env is None else env
  home = home_dir if home_dir is not None else pathlib.Path.home()
  script_file = (setup_script_path or pathlib.Path(__file__)).resolve()
  skill_dir = resolve_skill_dir(script_file)
  launcher = default_launcher_path(script_file)
  fastmcp_ok = has_fastmcp()

  apps_json = skill_dir / "references" / "sigrity_apps.json"
  ctrl_json = skill_dir / "references" / "sigrity_control_paths.json"
  cat_gz = skill_dir / "scripts" / "sigrity_api_catalog.json.gz"

  apps_count = 0
  batch_count = 0
  gui_only_count = 0
  if apps_json.is_file():
    try:
      raw_apps = json.loads(apps_json.read_text(encoding="utf-8")).get(
          "apps", []
      )
      if isinstance(raw_apps, list):
        apps_count = len(raw_apps)
        batch_count = sum(
            1
            for a in raw_apps
            if isinstance(a, Mapping) and a.get("batch_capable")
        )
        gui_only_count = sum(
            1 for a in raw_apps if isinstance(a, Mapping) and a.get("gui_only")
        )
    except (OSError, ValueError):
      pass

  host_alias, host_source = "", "none"
  local_roots = _scan_local_sigrity_roots()
  selected_local = local_roots[-1] if local_roots else ""
  # Local-only builds use a local Linux install by default, so it is the host.
  local_linux_mode = "local_linux"
  host_configured = os.name == "nt" or bool(selected_local)

  if os.name == "nt":
    exec_mode = "local_windows"
  elif selected_local:
    exec_mode = local_linux_mode
  else:
    exec_mode = "discovery_only_no_local_install"

  lic_configured = bool(
      src_env.get("CDS_LIC_FILE", "").strip()
      or src_env.get("LM_LICENSE_FILE", "").strip()
  )
  next_steps: list[str] = [f"python3 {script_file} --register-mcp"]

  return {
      "os": {
          "system": platform.system(),
          "machine": platform.machine(),
          "os_name": os.name,
          "python_version": platform.python_version(),
      },
      "server": {
          "server_key": SERVER_KEY,
          "launcher_script": str(launcher),
          "launcher_exists": launcher.is_file(),
          "transport_mode": "fastmcp" if fastmcp_ok else "stdlib",
          "day0_stdlib_ready": launcher.is_file(),
          "packages": {"mcp": fastmcp_ok},
      },
      "assets": {
          "apps_catalog_exists": apps_json.is_file(),
          "apps_count": apps_count,
          "batch_capable_count": batch_count,
          "gui_only_count": gui_only_count,
          "control_paths_exists": ctrl_json.is_file(),
          "api_catalog_exists": cat_gz.is_file(),
      },
      "host": {
          "execution_mode": exec_mode,
          "host_configured": host_configured,
          "host_source": "local_windows" if os.name == "nt" else host_source,
          "local_sigrity_installs": local_roots,
          "selected_local_install": selected_local,
          "license_env_configured": lic_configured,
      },
      "next_steps": next_steps,
  }


def format_human_report(
    env_report: Mapping[str, Any],
    cfg_info: Mapping[str, Any],
) -> str:
  """Renders a concise human-readable readiness summary ahead of JSON output."""
  os_info = env_report.get("os", {})
  srv_info = env_report.get("server", {})
  assets = env_report.get("assets", {})
  host_info = env_report.get("host", {})
  local_installs = host_info.get("local_sigrity_installs", [])

  lines = [
      "=== sigrity-simulation MCP Environment Report ===",
      (
          f"OS / Python      : {os_info.get('system')}"
          f" ({os_info.get('machine')}) / Python"
          f" {os_info.get('python_version')}"
      ),
      (
          f"Server Transport : {srv_info.get('transport_mode')} (mcp="
          f"{srv_info.get('packages', {}).get('mcp')}, day0_stdlib_ready="
          f"{srv_info.get('day0_stdlib_ready')})"
      ),
      (
          f"Bundled Assets   : apps={assets.get('apps_count')}"
          f" ({assets.get('batch_capable_count')} batch +"
          f" {assets.get('gui_only_count')} GUI-only),"
          f" control_paths={assets.get('control_paths_exists')},"
          f" api_catalog={assets.get('api_catalog_exists')}"
      ),
      (
          f"Execution Mode   : {host_info.get('execution_mode')} (host_source="
          f"{host_info.get('host_source')}"
          ")"
      ),
      (
          "Local Installs   : "
          + (", ".join(local_installs) if local_installs else "none detected")
      ),
      (
          f"MCP Registered   : {cfg_info.get('has_sigrity_simulation')} ("
          f"{cfg_info.get('config_path')})"
      ),
  ]
  next_steps = env_report.get("next_steps", [])
  if next_steps:
    lines.append(f"Next Step        : {next_steps[0]}")
  return "\n".join(lines)


def install_venv(
    venv_dir: pathlib.Path,
    *,
    dry_run: bool = False,
    os_name: str | None = None,
    cmd_runner: Callable[[Sequence[str]], int] | None = None,
) -> dict[str, Any]:
  """Creates `venv_dir` and installs `mcp` for optional FastMCP transport."""
  packages = list(CORE_PIP_PACKAGES)
  py_bin = venv_python_path(venv_dir, os_name=os_name)
  pip_cmd = [str(py_bin), "-B", "-m", "pip", "install", "--upgrade", *packages]

  if dry_run:
    return {
        "ok": True,
        "dry_run": True,
        "venv_dir": str(venv_dir),
        "venv_python": str(py_bin),
        "packages": packages,
        "planned_commands": [
            f"python3 -m venv {venv_dir}",
            " ".join(pip_cmd),
        ],
    }

  if not py_bin.is_file():
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    builder = venv.EnvBuilder(with_pip=True, clear=False)
    builder.create(str(venv_dir))
    py_bin = venv_python_path(venv_dir, os_name=os_name)
    pip_cmd = [
        str(py_bin),
        "-B",
        "-m",
        "pip",
        "install",
        "--upgrade",
        *packages,
    ]

  if cmd_runner is not None:
    rc = cmd_runner(pip_cmd)
  else:
    clean_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(pip_cmd, check=False, env=clean_env)
    rc = proc.returncode

  if rc != 0:
    return {
        "ok": False,
        "dry_run": False,
        "venv_dir": str(venv_dir),
        "venv_python": str(py_bin),
        "packages": packages,
        "error": {
            "code": "PIP_INSTALL_FAILED",
            "message": (
                f"pip install exited with status {rc}. Note: Day-0 startup"
                " works without pip via stdlib_mcp.py."
            ),
        },
    }

  return {
      "ok": True,
      "dry_run": False,
      "venv_dir": str(venv_dir),
      "venv_python": str(py_bin),
      "packages": packages,
  }


def build_mcp_server_entry(
    python_command: str,
    launcher_script: pathlib.Path,
    *,
    host: str = "",
) -> dict[str, Any]:
  """Builds the `mcp_config.json` entry obeying `validate_mcp.go` rules."""
  entry: dict[str, Any] = {
      "command": python_command,
      "args": ["-B", "-u", str(launcher_script.resolve())],
  }
  del host
  return entry




_BRAIN_SCRATCH_MARKERS: tuple[str, ...] = ("/.gemini/antigravity/brain/",)


def classify_ephemeral_launcher_path(
    launcher_script: pathlib.Path,
) -> dict[str, str] | None:
  """Detects temp, scratch, sandbox, or ephemeral workspace launcher paths."""
  raw_abs = os.path.abspath(os.fspath(launcher_script))
  try:
    resolved_abs = str(launcher_script.resolve())
  except OSError:
    resolved_abs = raw_abs

  temp_roots: list[str] = [
      "/tmp/",
      "/var/tmp/",
      "/private/tmp/",
      "/private/var/tmp/",
      "c:/temp/",
      "c:/windows/temp/",
  ]
  for dyn_tmp in (
      tempfile.gettempdir(),
      os.path.realpath(tempfile.gettempdir()),
      os.environ.get("TEST_TMPDIR", ""),
      os.environ.get("TEST_SRCDIR", ""),
  ):
    if dyn_tmp and dyn_tmp.strip():
      norm_dyn = dyn_tmp.replace("\\", "/").rstrip("/") + "/"
      if norm_dyn not in temp_roots:
        temp_roots.append(norm_dyn)

  for cand in (raw_abs, resolved_abs):
    norm = cand.replace("\\", "/")
    norm_low = norm.lower()
    if any(marker in norm_low for marker in _BRAIN_SCRATCH_MARKERS):
      return {"kind": "brain_scratch", "matched_path": norm}
    if "/.cache/bazel/" in norm_low or "/runfiles/" in norm_low:
      return {"kind": "test_sandbox", "matched_path": norm}
    if "/appdata/local/temp/" in norm_low or "/tmp/" in norm_low:
      return {"kind": "temp_directory", "matched_path": norm}
    for root_prefix in temp_roots:
      if norm_low.startswith(root_prefix.lower()):
        return {"kind": "temp_directory", "matched_path": norm}
  return None


def _read_existing_server_entry(
    config_path: pathlib.Path, server_key: str = SERVER_KEY
) -> dict[str, Any] | None:
  """Reads the current `mcpServers[server_key]` entry if `config_path` is valid."""
  if not config_path.is_file():
    return None
  try:
    raw = config_path.read_text(encoding="utf-8")
    parsed = json.loads(raw) if raw.strip() else {}
  except (OSError, json.JSONDecodeError):
    return None
  if not isinstance(parsed, Mapping):
    return None
  servers = parsed.get("mcpServers")
  if not isinstance(servers, Mapping):
    return None
  cur = servers.get(server_key)
  return dict(cur) if isinstance(cur, Mapping) else None


def _ephemeral_launcher_error_result(
    *,
    config_path: pathlib.Path,
    launcher_script: pathlib.Path,
    reason_info: Mapping[str, str],
    dry_run: bool,
    method: str,
    before_entry: dict[str, Any] | None,
) -> dict[str, Any]:
  """Builds a structured refusal result for ephemeral launcher paths."""
  resolved_cfg = str(config_path.resolve())
  kind = str(reason_info.get("kind") or "ephemeral_path")
  matched = str(reason_info.get("matched_path") or launcher_script)
  return {
      "ok": False,
      "dry_run": dry_run,
      "method": method,
      "config_path": str(config_path),
      "resolved_config_path": resolved_cfg,
      "before_entry": before_entry,
      "after_entry": before_entry,
      "error": {
          "code": "EPHEMERAL_LAUNCHER_PATH",
          "kind": kind,
          "message": (
              f"Refusing to register ephemeral launcher path {matched!r}"
              f" ({kind}) into {resolved_cfg} without --force."
          ),
          "remediation": (
              "Run --register-mcp from a persistent non-ephemeral workspace or"
              " pass --force to override intentionally."
          ),
      },
  }


def format_registration_diff(reg_res: Mapping[str, Any]) -> str:
  """Formats the resolved target config path and before/after server entries."""
  return "\n".join([
      f"=== {SERVER_KEY} MCP Registration ===",
      f"Target Config : {reg_res.get('resolved_config_path')}",
      f"Dry Run       : {reg_res.get('dry_run')}",
      (
          "Before Entry  :"
          f" {json.dumps(reg_res.get('before_entry'), sort_keys=True)}"
      ),
      (
          "After Entry   :"
          f" {json.dumps(reg_res.get('after_entry'), sort_keys=True)}"
      ),
  ])


def _next_backup_path(
    config_path: pathlib.Path,
    *,
    check_exists: bool = True,
) -> pathlib.Path:
  """Builds a collision-free UTC backup path (`.bak.<UTC_us>[.<counter>]`)."""
  stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
      "%Y%m%dT%H%M%S_%fZ"
  )
  candidate = config_path.with_name(f"{config_path.name}.bak.{stamp}")
  if not check_exists or not candidate.exists():
    return candidate
  counter = 1
  while True:
    numbered = config_path.with_name(
        f"{config_path.name}.bak.{stamp}.{counter}"
    )
    if not numbered.exists():
      return numbered
    counter += 1


def _backup_config_file(config_path: pathlib.Path) -> pathlib.Path | None:
  """Copies `config_path` to a collision-free `.bak.<UTC_stamp>` file."""
  if not config_path.is_file():
    return None
  backup_path = _next_backup_path(config_path, check_exists=True)
  shutil.copy2(config_path, backup_path)
  return backup_path


def _atomic_write_text(
    config_path: pathlib.Path,
    content: str,
    *,
    existed_before: bool,
) -> None:
  """Writes `content` to a same-directory temp file and calls `os.replace`."""
  config_path.parent.mkdir(parents=True, exist_ok=True)
  orig_mode = (
      config_path.stat().st_mode & 0o777
      if existed_before and config_path.is_file()
      else None
  )
  fd, raw_tmp = tempfile.mkstemp(
      prefix=f".{config_path.name}.",
      suffix=".tmp",
      dir=str(config_path.parent),
  )
  tmp_path = pathlib.Path(raw_tmp)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(content)
      handle.flush()
      os.fsync(handle.fileno())
    if orig_mode is not None:
      try:
        os.chmod(tmp_path, orig_mode)
      except OSError:
        pass
    os.replace(tmp_path, config_path)
  except BaseException:
    try:
      tmp_path.unlink(missing_ok=True)
    except OSError:
      pass
    raise


def merge_mcp_config_file(
    config_path: pathlib.Path,
    *,
    python_command: str,
    launcher_script: pathlib.Path,
    host: str = "",
    dry_run: bool = False,
    force: bool = False,
    existing_backup: pathlib.Path | None = None,
) -> dict[str, Any]:
  """Safely backs up and atomically merges `sigrity-simulation` into JSON config."""
  resolved_cfg = str(config_path.resolve())
  before_entry = _read_existing_server_entry(config_path)
  if not force:
    ephemeral_info = classify_ephemeral_launcher_path(launcher_script)
    if ephemeral_info is not None:
      return _ephemeral_launcher_error_result(
          config_path=config_path,
          launcher_script=launcher_script,
          reason_info=ephemeral_info,
          dry_run=dry_run,
          method="config_merge",
          before_entry=before_entry,
      )

  existing: dict[str, Any] = {}
  existed_before = config_path.is_file()
  if existed_before:
    try:
      raw = config_path.read_text(encoding="utf-8")
      parsed = json.loads(raw) if raw.strip() else {}
    except (OSError, json.JSONDecodeError) as exc:
      return {
          "ok": False,
          "dry_run": dry_run,
          "method": "config_merge",
          "config_path": str(config_path),
          "resolved_config_path": resolved_cfg,
          "before_entry": before_entry,
          "after_entry": before_entry,
          "error": {
              "code": "INVALID_MCP_CONFIG",
              "message": f"Failed to parse {config_path}: {exc}",
              "remediation": (
                  f"Fix the JSON syntax in {config_path} or pass a clean"
                  " --config path."
              ),
          },
      }
    if not isinstance(parsed, dict):
      return {
          "ok": False,
          "dry_run": dry_run,
          "method": "config_merge",
          "config_path": str(config_path),
          "resolved_config_path": resolved_cfg,
          "before_entry": before_entry,
          "after_entry": before_entry,
          "error": {
              "code": "INVALID_MCP_CONFIG",
              "message": f"{config_path} root must be a JSON object.",
              "remediation": (
                  'Wrap server definitions under {"mcpServers": {...}}'
                  f" in {config_path}."
              ),
          },
      }
    existing = dict(parsed)

  raw_servers = existing.get("mcpServers")
  if raw_servers is not None and not isinstance(raw_servers, Mapping):
    return {
        "ok": False,
        "dry_run": dry_run,
        "method": "config_merge",
        "config_path": str(config_path),
        "resolved_config_path": resolved_cfg,
        "before_entry": before_entry,
        "after_entry": before_entry,
        "error": {
            "code": "INVALID_MCP_CONFIG",
            "message": f"{config_path} 'mcpServers' must be a JSON object.",
            "remediation": f"Set 'mcpServers' to an object in {config_path}.",
        },
    }

  servers = dict(raw_servers or {})
  entry = build_mcp_server_entry(python_command, launcher_script, host=host)
  servers[SERVER_KEY] = entry
  existing["mcpServers"] = servers

  if dry_run:
    preview_backup = existing_backup or (
        _next_backup_path(config_path, check_exists=False)
        if existed_before
        else None
    )
    return {
        "ok": True,
        "dry_run": True,
        "method": "config_merge",
        "config_path": str(config_path),
        "resolved_config_path": resolved_cfg,
        "backup_path": str(preview_backup) if preview_backup else None,
        "entry": entry,
        "before_entry": before_entry,
        "after_entry": entry,
    }

  backup_path = existing_backup
  if backup_path is None and existed_before:
    backup_path = _backup_config_file(config_path)
  _atomic_write_text(
      config_path,
      json.dumps(existing, indent=2, ensure_ascii=False) + "\n",
      existed_before=existed_before,
  )
  return {
      "ok": True,
      "dry_run": False,
      "method": "config_merge",
      "config_path": str(config_path),
      "resolved_config_path": resolved_cfg,
      "backup_path": str(backup_path) if backup_path else None,
      "entry": entry,
      "before_entry": before_entry,
      "after_entry": entry,
  }


_MCP_CLI_NAMES: tuple[str, ...] = ("agy",)


def register_mcp_server(
    *,
    python_command: str,
    launcher_script: pathlib.Path,
    config_path: pathlib.Path | None = None,
    explicit_config: bool = False,
    host: str = "",
    dry_run: bool = False,
    force: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
    cmd_runner: Callable[[Sequence[str]], int] | None = None,
) -> dict[str, Any]:
  """Registers `sigrity-simulation` via the agent CLI or JSON config merge."""
  cleaned_host = validate_host_alias(host)
  target_cfg = config_path or default_mcp_config_path()
  resolved_cfg = str(target_cfg.resolve())
  before_entry = _read_existing_server_entry(target_cfg)
  if not force:
    ephemeral_info = classify_ephemeral_launcher_path(launcher_script)
    if ephemeral_info is not None:
      return _ephemeral_launcher_error_result(
          config_path=target_cfg,
          launcher_script=launcher_script,
          reason_info=ephemeral_info,
          dry_run=dry_run,
          method="refused_ephemeral",
          before_entry=before_entry,
      )

  planned_entry = build_mcp_server_entry(
      python_command, launcher_script, host=cleaned_host
  )
  pre_backup: pathlib.Path | None = None

  # Use the agent CLI (`mcp add`) when neither an explicit `--config`
  # override nor a custom `env` map is requested.
  if not explicit_config and not cleaned_host:
    for cli_name in _MCP_CLI_NAMES:
      cli_bin = which_fn(cli_name)
      if not cli_bin:
        continue
      cli_cmd = [
          cli_bin,
          "mcp",
          "add",
          SERVER_KEY,
          python_command,
          "-B",
          "-u",
          str(launcher_script.resolve()),
      ]
      if dry_run:
        preview_backup = (
            _next_backup_path(target_cfg, check_exists=False)
            if target_cfg.is_file()
            else None
        )
        return {
            "ok": True,
            "dry_run": True,
            "method": f"{cli_name}_cli",
            "command": cli_cmd,
            "config_path": str(target_cfg),
            "resolved_config_path": resolved_cfg,
            "backup_path": str(preview_backup) if preview_backup else None,
            "entry": planned_entry,
            "before_entry": before_entry,
            "after_entry": planned_entry,
        }
      if pre_backup is None and target_cfg.is_file():
        pre_backup = _backup_config_file(target_cfg)
      stderr_detail = ""
      if cmd_runner is not None:
        rc = cmd_runner(cli_cmd)
      else:
        proc = subprocess.run(
            cli_cmd, capture_output=True, text=True, check=False
        )
        rc = proc.returncode
        stderr_detail = (proc.stderr or proc.stdout or "").strip()
      if rc == 0:
        return {
            "ok": True,
            "dry_run": False,
            "method": f"{cli_name}_cli",
            "command": cli_cmd,
            "config_path": str(target_cfg),
            "resolved_config_path": resolved_cfg,
            "backup_path": str(pre_backup) if pre_backup else None,
            "entry": planned_entry,
            "before_entry": before_entry,
            "after_entry": planned_entry,
        }
      detail_suffix = f": {stderr_detail}" if stderr_detail else ""
      sys.stderr.write(
          f"[{SERVER_KEY}] '{cli_name} mcp add' exited with code"
          f" {rc}{detail_suffix}; falling back to config file merge.\n"
      )
      sys.stderr.flush()

  return merge_mcp_config_file(
      target_cfg,
      python_command=python_command,
      launcher_script=launcher_script,
      host=cleaned_host,
      dry_run=dry_run,
      force=force,
      existing_backup=pre_backup,
  )


def run_stdio_smoke_check(
    python_command: str,
    launcher_script: pathlib.Path,
    *,
    host: str = "",
    timeout_s: float = 15.0,
) -> dict[str, Any]:
  """Runs an `initialize` + `tools/list` stdio round-trip against the launcher."""
  if not launcher_script.is_file():
    return {
        "ok": False,
        "error": {
            "code": "LAUNCHER_NOT_FOUND",
            "message": f"MCP launcher script not found at {launcher_script}.",
        },
    }

  init_msg = json.dumps({
      "jsonrpc": "2.0",
      "id": 1,
      "method": "initialize",
      "params": {
          "protocolVersion": "2024-11-05",
          "capabilities": {},
          "clientInfo": {"name": "setup-smoke", "version": "1.0.0"},
      },
  })
  notif_msg = json.dumps(
      {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
  )
  list_msg = json.dumps(
      {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
  )
  env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
  del host

  try:
    proc = subprocess.Popen(
        [python_command, "-B", "-u", str(launcher_script.resolve())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
  except OSError as exc:
    return {
        "ok": False,
        "error": {"code": "SMOKE_START_FAILED", "message": str(exc)},
    }

  stdout_lines: list[str] = []
  try:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(init_msg + "\n")
    proc.stdin.flush()
    first = proc.stdout.readline()
    if first:
      stdout_lines.append(first.strip())
    proc.stdin.write(notif_msg + "\n" + list_msg + "\n")
    proc.stdin.flush()
    second = proc.stdout.readline()
    if second:
      stdout_lines.append(second.strip())
    proc.stdin.close()
    proc.wait(timeout=timeout_s)
  except (OSError, subprocess.SubprocessError) as exc:
    proc.kill()
    proc.wait()
    return {
        "ok": False,
        "error": {"code": "SMOKE_START_FAILED", "message": str(exc)},
    }
  finally:
    if proc.stderr is not None:
      proc.stderr.close()
    if proc.stdout is not None:
      proc.stdout.close()

  parsed_frames: list[dict[str, Any]] = []
  for ln in stdout_lines:
    try:
      obj = json.loads(ln)
    except json.JSONDecodeError as exc:
      return {
          "ok": False,
          "error": {
              "code": "NON_JSON_STDOUT",
              "message": f"Non-JSON stdout frame from MCP server: {exc}",
          },
      }
    if isinstance(obj, dict):
      parsed_frames.append(obj)

  tools_resp = next((f for f in parsed_frames if f.get("id") == 2), None)
  if tools_resp is None or "result" not in tools_resp:
    return {
        "ok": False,
        "error": {
            "code": "MISSING_TOOLS_LIST",
            "message": (
                f"MCP smoke check returned exit={proc.returncode} without a"
                " tools/list result."
            ),
        },
    }

  tools = tools_resp["result"].get("tools", [])
  return {
      "ok": True,
      "tool_count": len(tools),
      "sample_tools": [t.get("name") for t in tools[:5]],
  }


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint for `setup_sigrity_mcp.py`."""
  parser = argparse.ArgumentParser(
      description=(
          "Check environment readiness and register the sigrity-simulation MCP"
          " stdio server."
      ),
      epilog=(
          "Examples:\n"
          "  python3 setup_sigrity_mcp.py --check\n"
          "  python3 setup_sigrity_mcp.py --check --json\n"
          "  python3 setup_sigrity_mcp.py --register-mcp --dry-run\n"
      ),
      formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
      "--check",
      action="store_true",
      help="Print a read-only environment, catalog, and registration report.",
  )
  parser.add_argument(
      "--install",
      action="store_true",
      help="Optionally create/update a user venv and pip-install mcp.",
  )
  parser.add_argument(
      "--venv",
      default="",
      help="Override target virtual environment directory for --install.",
  )
  parser.add_argument(
      "--register-mcp",
      action="store_true",
      help=(
          "Register sigrity-simulation with the agent CLI or in"
          " mcp_config.json."
      ),
  )
  parser.add_argument(
      "--config",
      default="",
      help="Explicit mcp_config.json path override.",
  )
  parser.add_argument(
      "-n",
      "--dry-run",
      action="store_true",
      help="Preview actions without creating files, installing, or editing.",
  )
  parser.add_argument(
      "--force",
      action="store_true",
      help=(
          "Allow --register-mcp even when the launcher path lives in a temp,"
          " scratch, or ephemeral workspace."
      ),
  )
  parser.add_argument(
      "--json",
      "--json-only",
      dest="json_only",
      action="store_true",
      help="Emit only structured JSON output on stdout.",
  )

  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
  if not (args.check or args.install or args.register_mcp):
    args.check = True

  cleaned_host = ""

  script_file = pathlib.Path(__file__).resolve()
  launcher_script = default_launcher_path(script_file)
  explicit_cfg = bool(args.config.strip())
  cfg_path = (
      pathlib.Path(os.path.expanduser(args.config.strip()))
      if explicit_cfg
      else default_mcp_config_path()
  )
  venv_dir = (
      pathlib.Path(os.path.expanduser(args.venv.strip()))
      if args.venv.strip()
      else default_setup_venv_dir()
  )

  summary: dict[str, Any] = {"ok": True, "dry_run": args.dry_run}

  if args.check or not (args.install or args.register_mcp):
    env_report = collect_environment_report(
        setup_script_path=script_file,
        explicit_host=cleaned_host,
    )
    cfg_info = inspect_mcp_config(cfg_path)
    summary["environment"] = env_report
    summary["mcp_config_check"] = cfg_info
    if not env_report["server"]["launcher_exists"]:
      summary["ok"] = False
      summary["error"] = {
          "code": "LAUNCHER_NOT_FOUND",
          "message": (
              "Missing MCP launcher script at"
              f" {env_report['server']['launcher_script']}."
          ),
      }
    if not args.json_only:
      print(format_human_report(env_report, cfg_info))

  selected_python = sys.executable or (
      "python" if os.name == "nt" else "python3"
  )

  if args.install:
    install_res = install_venv(venv_dir, dry_run=args.dry_run)
    summary["install"] = install_res
    if not install_res.get("ok"):
      summary["ok"] = False
      print(json.dumps(summary, indent=2))
      return 1
    selected_python = str(install_res["venv_python"])
  else:
    candidate_venv_py = venv_python_path(venv_dir)
    if candidate_venv_py.is_file():
      selected_python = str(candidate_venv_py)

  if args.register_mcp:
    reg_res = register_mcp_server(
        python_command=selected_python,
        launcher_script=launcher_script,
        config_path=cfg_path,
        explicit_config=explicit_cfg,
        host=cleaned_host,
        dry_run=args.dry_run,
        force=args.force,
    )
    summary["register_mcp"] = reg_res
    if not args.json_only:
      print(format_registration_diff(reg_res))
    if not reg_res.get("ok"):
      summary["ok"] = False
      if "error" in reg_res:
        summary["error"] = reg_res["error"]
      if not args.json_only and "error" in reg_res:
        sys.stderr.write(
            f"[{SERVER_KEY}] Error: {reg_res['error'].get('message')}\n"
        )

    smoke_py = (
        selected_python
        if pathlib.Path(selected_python).is_file()
        else (sys.executable or "python3")
    )
    if args.dry_run:
      summary["smoke_check"] = {
          "ok": True,
          "dry_run": True,
          "planned_command": [
              selected_python,
              "-B",
              "-u",
              str(launcher_script),
          ],
      }
    elif reg_res.get("ok"):
      smoke_res = run_stdio_smoke_check(
          smoke_py, launcher_script, host=cleaned_host
      )
      summary["smoke_check"] = smoke_res
      if not smoke_res.get("ok"):
        summary["ok"] = False
        if "error" in smoke_res:
          summary["error"] = smoke_res["error"]

  print(json.dumps(summary, indent=2))
  return 0 if summary.get("ok") else 1


if __name__ == "__main__":
  raise SystemExit(main())
