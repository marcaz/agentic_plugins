#!/usr/bin/env python3
"""Self-service environment check and MCP setup CLI for CST Studio Suite (`cst-simulation`).

Pure Python 3.10+ standard-library helper that:
1. Checks Python version, optional `mcp` (`FastMCP`) availability, local CST
   Studio Suite installation directories, the 14-app Start Menu registry
   (`cst_apps.json`), the Schema 1.3 API catalog (`cst_api_catalog.json.gz`),
   and Day-0 `stdlib_mcp.py` stdio launcher smoke readiness (`--check`,
   `--json`).
2. Optionally installs the `mcp` package into an explicit/user Python
   environment (`--install`), while keeping Day-0 zero-dependency operation
   supported out of the box.
3. Safely registers or updates the `cst-simulation` server entry inside an MCP
   JSON configuration file (`--register-mcp`, `--config`, `--dry-run`) using
   timestamped backups and atomic file replacement, while refusing ephemeral
   temp/scratch/sandbox launcher paths unless `--force` is explicitly provided.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import datetime
import gzip
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.request

SERVER_KEY = "cst-simulation"


def default_python_executable() -> str:
  """Returns a valid Python 3.10+ interpreter command across CLI and embedded runtimes."""
  if sys.executable:
    return sys.executable
  for cand_name in ("python3", "python"):
    found = shutil.which(cand_name)
    if not found:
      continue
    try:
      chk = subprocess.run(
          [
              found,
              "-c",
              (
                  "import sys; raise SystemExit(0 if sys.version_info >= (3,"
                  " 10) else 1)"
              ),
          ],
          capture_output=True,
          timeout=3.0,
          check=False,
      )
      if chk.returncode == 0:
        return found
    except (OSError, subprocess.SubprocessError):
      continue
  return "python3"


def resolve_skill_dir(script_path: pathlib.Path | None = None) -> pathlib.Path:
  """Resolves the `cst_simulation` skill directory from script location."""
  raw_here = script_path or pathlib.Path(os.path.abspath(__file__))
  candidates = [raw_here.parents[1], raw_here.resolve().parents[1]]
  for cand in candidates:
    if (cand / "scripts" / "cst_api_catalog.json.gz").is_file() or (
        cand / "references" / "cst_apps.json"
    ).is_file():
      return cand
  return candidates[0]


SKILL_ROOT = resolve_skill_dir()
LAUNCHER_SCRIPT_PATH = (
    SKILL_ROOT / "scripts" / "mcp" / "launch_cst_simulation_mcp.py"
)
APPS_JSON_PATH = SKILL_ROOT / "references" / "cst_apps.json"
CONTROL_PATHS_JSON_PATH = SKILL_ROOT / "references" / "cst_control_paths.json"
CATALOG_GZ_PATH = SKILL_ROOT / "scripts" / "cst_api_catalog.json.gz"
QUERY_CLI_PATH = SKILL_ROOT / "scripts" / "query_cst_api.py"



def _natural_sort_key(text: str) -> list[Any]:
  return [
      int(tok) if tok.isdigit() else tok.lower()
      for tok in re.split(r"(\d+)", text)
  ]


def default_mcp_config_path(
    home_dir: pathlib.Path | None = None,
) -> pathlib.Path:
  """Returns the default user-level agent CLI MCP config path."""
  base = home_dir if home_dir is not None else pathlib.Path.home()
  return base / ".gemini" / "config" / "mcp_config.json"


_BRAIN_SCRATCH_MARKERS: tuple[str, ...] = ()


def classify_ephemeral_launcher_path(
    launcher_path: pathlib.Path | str,
) -> str | None:
  """Returns a descriptive reason if `launcher_path` lives in an ephemeral path.

  Refuses temporary directories, agent brain/scratch workspaces, and test or
  ephemeral sandbox directories so persistent user MCP configs never point at
  disposable locations that vanish after task cleanup.

  Args:
    launcher_path: Candidate path to `launch_cst_simulation_mcp.py`.

  Returns:
    A short machine-readable reason string if ephemeral, or `None` if stable.
  """
  raw = str(launcher_path).replace("\\", "/")
  norm = raw.lower()

  tmp_root = tempfile.gettempdir().replace("\\", "/").rstrip("/").lower()
  if tmp_root and (norm == tmp_root or norm.startswith(tmp_root + "/")):
    return "temp_directory"
  if (
      norm.startswith("/tmp/")
      or norm.startswith("/var/tmp/")
      or "/tmp/" in norm[:12]
      or norm.startswith("c:/temp/")
      or "/appdata/local/temp/" in norm
  ):
    return "temp_directory"
  if any(m in norm for m in _BRAIN_SCRATCH_MARKERS) or "/scratch/" in norm:
    return "brain_scratch"
  test_tmp = (
      os.environ.get("TEST_TMPDIR", "").replace("\\", "/").rstrip("/").lower()
  )
  if test_tmp and (norm == test_tmp or norm.startswith(test_tmp + "/")):
    return "test_sandbox"
  if "/bazel-out/" in norm or "/.cache/" in norm:
    return "test_sandbox"
  return None


def check_fastmcp_available() -> dict[str, Any]:
  """Checks whether the optional `mcp` (`FastMCP`) package is importable."""
  try:
    spec = importlib.util.find_spec("mcp.server.fastmcp")
  except (ImportError, ValueError):
    spec = None
  return {
      "installed": spec is not None,
      "origin": getattr(spec, "origin", None) if spec is not None else None,
      "day0_stdlib_fallback_ready": True,
  }


def discover_local_cst_roots() -> list[str]:
  """Discovers local CST Studio Suite installation directories without release pins."""
  found: list[str] = []
  for env_key in ("CST_INSTALL_DIR", "CST_STUDIO_DIR"):
    env_val = os.environ.get(env_key, "").strip()
    if env_val and pathlib.Path(env_val).is_dir():
      found.append(env_val)

  if os.name == "nt":
    for prog_env, fallback in (
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramFiles", r"C:\Program Files"),
    ):
      base = pathlib.Path(os.environ.get(prog_env, fallback))
      if not base.is_dir():
        continue
      for cand in sorted(
          base.glob("CST Studio Suite*"),
          key=lambda p: _natural_sort_key(p.name),
      ):
        if cand.is_dir():
          s = str(cand)
          if s not in found:
            found.append(s)
  return found


_ENABLE_BRIDGE = False



def summarize_app_catalog(
    apps_json_path: pathlib.Path = APPS_JSON_PATH,
) -> dict[str, Any]:
  """Summarizes the 14 CST Studio Suite Start Menu apps in `cst_apps.json`."""
  if not apps_json_path.is_file():
    return {"present": False, "path": str(apps_json_path), "total_apps": 0}
  data = json.loads(apps_json_path.read_text(encoding="utf-8"))
  apps = data.get("apps", []) if isinstance(data, Mapping) else []
  companions = (
      data.get("companion_binaries", []) if isinstance(data, Mapping) else []
  )
  admin_apps = [a for a in apps if a.get("admin_detect_only")]
  operable_apps = [a for a in apps if not a.get("admin_detect_only")]
  batch_apps = [
      a
      for a in operable_apps
      if a.get("batch_capable", "headless" in (a.get("modes") or []))
  ]
  gui_only = [
      a
      for a in operable_apps
      if not a.get("batch_capable", "headless" in (a.get("modes") or []))
  ]
  return {
      "present": True,
      "path": str(apps_json_path),
      "total_apps": len(apps),
      "operable_apps": len(operable_apps),
      "batch_capable_apps": len(batch_apps),
      "gui_only_apps": len(gui_only),
      "admin_detect_only_apps": len(admin_apps),
      "companion_binaries": len(companions),
  }


def summarize_api_catalog(
    catalog_gz_path: pathlib.Path = CATALOG_GZ_PATH,
) -> dict[str, Any]:
  """Summarizes the bundled `cst_api_catalog.json.gz` Schema 1.3 API catalog."""
  if not catalog_gz_path.is_file():
    return {"present": False, "path": str(catalog_gz_path), "entry_count": 0}
  try:
    with gzip.open(catalog_gz_path, "rt", encoding="utf-8") as fp:
      payload = json.load(fp)
  except (OSError, ValueError) as exc:
    return {
        "present": True,
        "path": str(catalog_gz_path),
        "entry_count": 0,
        "error": str(exc),
    }
  if isinstance(payload, Mapping):
    entries = payload.get("entries", [])
    schema_ver = payload.get("schema_version")
  elif isinstance(payload, list):
    entries = payload
    schema_ver = None
  else:
    entries = []
    schema_ver = None
  return {
      "present": True,
      "path": str(catalog_gz_path),
      "schema_version": schema_ver,
      "entry_count": len(entries),
      "query_cli_present": QUERY_CLI_PATH.is_file(),
  }


def probe_stdio_server(
    python_exe: str,
    launcher_path: pathlib.Path,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
  """Runs a fast hermetic JSON-RPC `initialize` + `tools/list` check on stdio."""
  if not launcher_path.is_file():
    return {
        "ok": False,
        "tool_count": 0,
        "reason": f"Launcher script not found: {launcher_path}",
    }
  req_lines = (
      json.dumps({
          "jsonrpc": "2.0",
          "id": 1,
          "method": "initialize",
          "params": {
              "protocolVersion": "2024-11-05",
              "capabilities": {},
              "clientInfo": {"name": "setup_cst_mcp", "version": "1.0.0"},
          },
      })
      + "\n"
      + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
      + "\n"
      + json.dumps(
          {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
      )
      + "\n"
  )
  with tempfile.TemporaryDirectory(prefix="cst_mcp_smoke_") as smoke_tmp:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CST_MCP_FAKE_HOST"] = "1"
    env["HOME"] = smoke_tmp
    env["TMPDIR"] = smoke_tmp
    can_spawn = bool(sys.executable) or bool(shutil.which(python_exe))
    if can_spawn:
      try:
        proc = subprocess.run(
            [
                python_exe,
                "-B",
                "-u",
                str(launcher_path),
                "--force-stdlib",
                "--fake-host",
            ],
            input=req_lines,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            check=False,
        )
        rc = proc.returncode
        stdout_text = proc.stdout
        stderr_text = proc.stderr
      except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "tool_count": 0, "reason": str(exc)}
    else:
      # Embedded runtime without an external python3 binary on PATH.
      in_buf = io.StringIO(req_lines)
      out_buf = io.StringIO()
      err_buf = io.StringIO()
      saved_env = dict(os.environ)
      saved_argv = list(sys.argv)
      saved_path = list(sys.path)
      try:
        os.environ.update(env)
        sys.argv = [str(launcher_path), "--force-stdlib", "--fake-host"]
        old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr
        sys.stdin, sys.stdout, sys.stderr = in_buf, out_buf, err_buf
        try:
          mod: Any = None
          if mod is None:
            spec = importlib.util.spec_from_file_location(
                "_cst_smoke_launcher", launcher_path
            )
            if spec is None or spec.loader is None:
              return {
                  "ok": False,
                  "tool_count": 0,
                  "reason": f"Unable to load launcher spec: {launcher_path}",
              }
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
          rc = (
              int(mod.main(["--force-stdlib", "--fake-host"]))
              if hasattr(mod, "main")
              else 0
          )
        except SystemExit as exc:
          rc = int(exc.code) if isinstance(exc.code, int) else 0
        finally:
          sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
      finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.argv = saved_argv
        sys.path[:] = saved_path
      stdout_text = out_buf.getvalue()
      stderr_text = err_buf.getvalue()

  responses: dict[int, Any] = {}
  for line in stdout_text.splitlines():
    stripped = line.strip()
    if not stripped:
      continue
    try:
      msg = json.loads(stripped)
    except ValueError:
      return {
          "ok": False,
          "tool_count": 0,
          "reason": f"Non-JSON stdout frame emitted: {stripped[:120]!r}",
      }
    if isinstance(msg, Mapping) and "id" in msg:
      responses[int(msg["id"])] = msg

  tools_msg = responses.get(2, {})
  tools = (
      tools_msg.get("result", {}).get("tools", [])
      if isinstance(tools_msg, Mapping)
      else []
  )
  init_msg = responses.get(1, {})
  server_info = (
      init_msg.get("result", {}).get("serverInfo", {})
      if isinstance(init_msg, Mapping)
      else {}
  )
  ok = rc == 0 and bool(tools)
  return {
      "ok": ok,
      "returncode": rc,
      "server_name": server_info.get("name"),
      "tool_count": len(tools),
      "stderr_preview": stderr_text.strip()[:240],
  }


def run_environment_check(
    *,
    python_exe: str,
    launcher_path: pathlib.Path,
    explicit_host: str | None = None,
    config_path: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
    run_smoke: bool = True,
) -> dict[str, Any]:
  """Collects a structured readiness report for `cst-simulation`."""
  ephemeral_reason = classify_ephemeral_launcher_path(launcher_path)
  app_summary = summarize_app_catalog()
  api_summary = summarize_api_catalog()
  fastmcp_info = check_fastmcp_available()
  smoke = (
      probe_stdio_server(python_exe, launcher_path)
      if run_smoke
      else {"ok": True, "skipped": True}
  )
  local_roots = discover_local_cst_roots()

  report: dict[str, Any] = {
      "ok": True,
      "server_key": SERVER_KEY,
      "platform": sys.platform,
      "python_executable": python_exe,
      "python_version": (
          f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
      ),
      "launcher_path": str(launcher_path),
      "launcher_exists": launcher_path.is_file(),
      "launcher_ephemeral_reason": ephemeral_reason,
      "fastmcp": fastmcp_info,
      "execution_mode": (
          "local_windows" if os.name == "nt" else "linux_readonly_and_dry_run"
      ),
      "local_cst_roots": local_roots,
      "control_paths_present": CONTROL_PATHS_JSON_PATH.is_file(),
      "app_catalog": app_summary,
      "api_catalog": api_summary,
      "stdio_smoke": smoke,
  }
  return report


def install_fastmcp_package(
    python_exe: str, dry_run: bool = False
) -> dict[str, Any]:
  """Installs `mcp` via `python -m pip install --user mcp` (or previews in dry-run)."""
  cmd = [python_exe, "-m", "pip", "install", "--user", "mcp"]
  if dry_run:
    return {"ok": True, "dry_run": True, "command": cmd}
  env = dict(os.environ)
  env["PYTHONDONTWRITEBYTECODE"] = "1"
  proc = subprocess.run(
      cmd, capture_output=True, text=True, env=env, check=False
  )
  return {
      "ok": proc.returncode == 0,
      "dry_run": False,
      "command": cmd,
      "returncode": proc.returncode,
      "stdout": proc.stdout[-1000:],
      "stderr": proc.stderr[-1000:],
  }


def build_cst_mcp_server_entry(
    *,
    python_exe: str,
    launcher_path: pathlib.Path,
    host_alias: str | None = None,
) -> dict[str, Any]:
  """Builds the JSON `mcpServers['cst-simulation']` entry."""
  env_map: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1"}
  return {
      "command": python_exe,
      "args": ["-B", "-u", str(launcher_path)],
      "env": env_map,
  }


def plan_mcp_registration(
    *,
    config_path: pathlib.Path,
    python_exe: str,
    launcher_path: pathlib.Path,
    host_alias: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
  """Computes the merged MCP JSON config and enforces ephemeral-path guards."""
  ephemeral_reason = classify_ephemeral_launcher_path(launcher_path)
  if ephemeral_reason and not force:
    return {
        "ok": False,
        "error": {
            "code": "EPHEMERAL_LAUNCHER_PATH",
            "reason": ephemeral_reason,
            "launcher_path": str(launcher_path),
            "message": (
                "Refusing to register ephemeral launcher path"
                f" ({ephemeral_reason}): {launcher_path}. Run setup_cst_mcp.py"
                " from a persistent checkout or pass --force to override."
            ),
        },
    }

  existing: dict[str, Any] = {}
  existed = config_path.is_file()
  if existed:
    raw = config_path.read_text(encoding="utf-8")
    if raw.strip():
      try:
        parsed = json.loads(raw)
      except ValueError as exc:
        return {
            "ok": False,
            "error": {
                "code": "INVALID_EXISTING_JSON",
                "config_path": str(config_path),
                "message": (
                    f"Existing MCP config is not valid JSON ({config_path}):"
                    f" {exc}"
                ),
            },
        }
      if not isinstance(parsed, dict):
        return {
            "ok": False,
            "error": {
                "code": "INVALID_CONFIG_ROOT",
                "config_path": str(config_path),
                "message": (
                    f"Root of {config_path} must be a JSON object, got"
                    f" {type(parsed).__name__}."
                ),
            },
        }
      existing = dict(parsed)

  servers_raw = existing.get("mcpServers")
  if servers_raw is None:
    servers: dict[str, Any] = {}
  elif isinstance(servers_raw, dict):
    servers = dict(servers_raw)
  else:
    return {
        "ok": False,
        "error": {
            "code": "INVALID_MCP_SERVERS_FIELD",
            "config_path": str(config_path),
            "message": f"`mcpServers` in {config_path} must be a JSON object.",
        },
    }

  previous_entry = servers.get(SERVER_KEY)
  effective_host: str | None = None

  new_entry = build_cst_mcp_server_entry(
      python_exe=python_exe,
      launcher_path=launcher_path,
      host_alias=effective_host,
  )
  servers[SERVER_KEY] = new_entry
  merged = dict(existing)
  merged["mcpServers"] = servers

  return {
      "ok": True,
      "config_path": str(config_path),
      "config_existed": existed,
      "ephemeral_warning": ephemeral_reason,
      "previous_entry": previous_entry,
      "new_entry": new_entry,
      "changed": previous_entry != new_entry or not existed,
      "preserved_server_keys": sorted(k for k in servers if k != SERVER_KEY),
      "merged_config": merged,
  }


def apply_mcp_registration(
    plan: Mapping[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
  """Writes the planned MCP configuration atomically with a `.bak.<ts>` backup."""
  if not plan.get("ok"):
    return dict(plan)

  out = dict(plan)
  merged_text = json.dumps(plan["merged_config"], indent=2) + "\n"
  out["rendered_json"] = merged_text
  out["dry_run"] = dry_run
  out["backup_path"] = None

  if dry_run:
    return out

  cfg_path = pathlib.Path(str(plan["config_path"]))
  cfg_path.parent.mkdir(parents=True, exist_ok=True)
  if cfg_path.is_file():
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = cfg_path.with_name(f"{cfg_path.name}.bak.{ts}")
    shutil.copy2(cfg_path, backup_path)
    out["backup_path"] = str(backup_path)

  fd, tmp_name = tempfile.mkstemp(
      prefix=f".{cfg_path.name}.", suffix=".tmp", dir=str(cfg_path.parent)
  )
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(merged_text)
    os.replace(tmp_name, cfg_path)
  except Exception:
    if os.path.exists(tmp_name):
      os.unlink(tmp_name)
    raise
  return out


def _format_human_check(report: Mapping[str, Any]) -> str:
  """Formats the environment check dictionary as concise plain text."""
  lines = [
      f"CST Studio Suite MCP Setup Check ({report['server_key']})",
      (
          f"  Python          : {report['python_version']}"
          f" ({report['python_executable']})"
      ),
      (
          f"  Launcher        : {report['launcher_path']}"
          f" (exists={report['launcher_exists']})"
      ),
      (
          f"  FastMCP         : installed={report['fastmcp']['installed']} "
          "(Day-0 stdlib_mcp.py fallback ready)"
      ),
  ]
  if "execution_mode" in report:
    lines.append(f"  Execution Mode  : {report['execution_mode']}")
  lines.extend([
      f"  Local CST Roots : {len(report['local_cst_roots'])} discovered",
      (
          f"  App Catalog     : {report['app_catalog'].get('total_apps', 0)}"
          f" Start Menu apps ({report['app_catalog'].get('operable_apps', 0)}"
          f" operable, {report['app_catalog'].get('batch_capable_apps', 0)}"
          f" batch, {report['app_catalog'].get('gui_only_apps', 0)} GUI-only,"
          f" {report['app_catalog'].get('admin_detect_only_apps', 0)} admin"
          " detect-only)"
      ),
      (
          "  API Catalog     :"
          f" {report['api_catalog'].get('entry_count', 0)} entries "
          f"(schema={report['api_catalog'].get('schema_version')})"
      ),
      (
          f"  Stdio Smoke     : ok={report['stdio_smoke'].get('ok')} "
          f"(tools={report['stdio_smoke'].get('tool_count', 'skipped')})"
      ),
  ])
  if report.get("launcher_ephemeral_reason"):
    lines.append(
        "  Warning         : launcher is in an ephemeral path"
        f" ({report['launcher_ephemeral_reason']}); --register-mcp will refuse"
        " without --force."
    )
  return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for `setup_cst_mcp.py`."""
  parser = argparse.ArgumentParser(
      prog="setup_cst_mcp.py",
      description=(
          "Check readiness, optionally install FastMCP, and safely register "
          "the cst-simulation stdio MCP server."
      ),
  )
  parser.add_argument(
      "--check",
      action="store_true",
      help=(
          "Probe Python, FastMCP/stdlib fallback, CST catalogs, and stdio"
          " startup."
      ),
  )
  parser.add_argument(
      "--install",
      action="store_true",
      help=(
          "Install optional `mcp` (`FastMCP`) package via `pip install"
          " --user mcp`."
      ),
  )
  parser.add_argument(
      "--register-mcp",
      action="store_true",
      help=(
          "Add or update `cst-simulation` in the target MCP JSON configuration"
          " file."
      ),
  )
  parser.add_argument(
      "--config",
      type=pathlib.Path,
      default=None,
      help=(
          "Explicit path to `mcp_config.json` (defaults to"
          " `~/.gemini/config/mcp_config.json`)."
      ),
  )
  parser.add_argument(
      "--python",
      default=default_python_executable(),
      help=(
          "Python interpreter command written into the MCP server entry"
          " (default: current Python)."
      ),
  )
  parser.add_argument(
      "--launcher",
      type=pathlib.Path,
      default=LAUNCHER_SCRIPT_PATH,
      help=(
          "Override path to `launch_cst_simulation_mcp.py` (primarily for"
          " testing)."
      ),
  )
  parser.add_argument(
      "--dry-run",
      action="store_true",
      help=(
          "Preview `--install` or `--register-mcp` changes without modifying"
          " any files."
      ),
  )
  parser.add_argument(
      "--force",
      action="store_true",
      help=(
          "Allow `--register-mcp` even when the launcher resides in an"
          " ephemeral path."
      ),
  )
  parser.add_argument(
      "--json",
      action="store_true",
      help="Emit machine-readable JSON on stdout.",
  )
  return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    home_dir: pathlib.Path | None = None,
) -> int:
  """CLI entry point returning `0` on success, `1` on runtime failure, `2` on usage/guard refusal."""
  parser = build_arg_parser()
  args = parser.parse_args(argv)

  do_check = args.check or (not args.install and not args.register_mcp)
  cfg_path = (
      args.config.expanduser()
      if args.config is not None
      else default_mcp_config_path(home_dir)
  )
  launcher_path = args.launcher.expanduser().resolve()
  host_arg = getattr(args, "host", None)

  combined: dict[str, Any] = {"ok": True}
  exit_code = 0

  if do_check:
    check_report = run_environment_check(
        python_exe=args.python,
        launcher_path=launcher_path,
        explicit_host=host_arg,
        config_path=cfg_path,
        home_dir=home_dir,
    )
    combined["check"] = check_report
    ready = bool(
        check_report["launcher_exists"]
        and check_report["app_catalog"]["present"]
        and check_report["stdio_smoke"]["ok"]
    )
    if not ready:
      combined["ok"] = False
      exit_code = max(exit_code, 1)

  if args.install:
    install_res = install_fastmcp_package(args.python, dry_run=args.dry_run)
    combined["install"] = install_res
    if not install_res["ok"]:
      combined["ok"] = False
      exit_code = max(exit_code, 1)

  if args.register_mcp:
    plan = plan_mcp_registration(
        config_path=cfg_path,
        python_exe=args.python,
        launcher_path=launcher_path,
        host_alias=host_arg,
        force=args.force,
    )
    reg_res = apply_mcp_registration(plan, dry_run=args.dry_run)
    combined["register_mcp"] = reg_res
    if not reg_res.get("ok"):
      combined["ok"] = False
      err_code = reg_res.get("error", {}).get("code", "")
      exit_code = max(
          exit_code, 2 if err_code == "EPHEMERAL_LAUNCHER_PATH" else 1
      )

  if args.json:
    sys.stdout.write(json.dumps(combined, indent=2) + "\n")
  else:
    if "check" in combined:
      sys.stdout.write(_format_human_check(combined["check"]) + "\n")
    if "install" in combined:
      inst = combined["install"]
      sys.stdout.write(
          f"Install FastMCP: ok={inst['ok']} dry_run={inst['dry_run']} "
          f"cmd={' '.join(inst['command'])}\n"
      )
    if "register_mcp" in combined:
      reg = combined["register_mcp"]
      if not reg.get("ok"):
        sys.stderr.write(f"ERROR: {reg['error']['message']}\n")
      elif reg.get("dry_run"):
        sys.stdout.write(
            "[dry-run] Would update"
            f" {reg['config_path']}:\n{reg['rendered_json']}"
        )
      else:
        sys.stdout.write(
            f"Registered `{SERVER_KEY}` in {reg['config_path']} "
            f"(backup={reg.get('backup_path')}).\n"
        )
  return exit_code


if __name__ == "__main__":
  raise SystemExit(main())
