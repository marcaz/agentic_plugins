#!/usr/bin/env python3
"""Self-service environment check and MCP setup CLI for `em-tool-router`.

Pure Python 3.10+ standard-library helper that:
1. Checks Python version, optional `mcp` (`FastMCP`) availability, the unified
   Schema 1.3 API catalog (`eda_api_catalog.json.gz`), `routing_matrix.json`,
   `cross_tool_pipelines.json`, host transport readiness, and Day-0
   `stdlib_mcp.py` stdio launcher smoke readiness (`--check`, `--json`).
2. Optionally installs the `mcp` package into an explicit/user Python
   environment (`--install`), while keeping Day-0 zero-dependency operation
   supported out of the box.
3. Safely registers or updates the `em-tool-router` server entry inside an MCP
   JSON configuration file (`--register-mcp`, `--config`, `--host`,
   `--dry-run`) using timestamped backups and atomic file replacement, while
   refusing ephemeral temporary/scratch launcher paths unless `--force` is
   explicitly provided.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import datetime
import gzip
import importlib
import importlib.util
import io
import json
import os
import pathlib

import shutil

import subprocess
import sys
import tempfile
from typing import Any


os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

SERVER_KEY = "em-tool-router"


def default_python_executable() -> str:
  """Returns a valid Python 3.10+ interpreter command."""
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
              "-B",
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
  """Resolves the `em_tool_router` skill directory."""
  raw_here = script_path or pathlib.Path(os.path.abspath(__file__))
  candidates = [raw_here.parents[1], raw_here.resolve().parents[1]]
  for cand in candidates:
    if (cand / "scripts" / "eda_api_catalog.json.gz").is_file() or (
        cand / "references" / "routing_matrix.json"
    ).is_file():
      return cand
  return candidates[0]


SKILL_ROOT = resolve_skill_dir()
LAUNCHER_SCRIPT_PATH = (
    SKILL_ROOT / "scripts" / "mcp" / "launch_em_tool_router_mcp.py"
)
ROUTING_MATRIX_PATH = SKILL_ROOT / "references" / "routing_matrix.json"
PIPELINES_PATH = SKILL_ROOT / "references" / "cross_tool_pipelines.json"
CATALOG_GZ_PATH = SKILL_ROOT / "scripts" / "eda_api_catalog.json.gz"
QUERY_CLI_PATH = SKILL_ROOT / "scripts" / "query_eda_api.py"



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

  Refuses temporary directories, agent brain/scratch workspaces, and test
  sandboxes so persistent user MCP configs never point at disposable
  directories that vanish after task cleanup.

  Args:
    launcher_path: Candidate path to `launch_em_tool_router_mcp.py`.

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
      or norm.startswith("/private/tmp/")
      or norm.startswith("/var/folders/")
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
  sandbox_markers = [
      "/bazel-out/",
      "/.cache/",
  ]
  if any(marker in norm for marker in sandbox_markers):
    return "test_sandbox"
  return None


def check_fastmcp_available() -> dict[str, Any]:
  """Checks whether `mcp.server.fastmcp.FastMCP` is genuinely importable."""
  origin: str | None = None
  installed = False
  try:
    fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
    if getattr(fastmcp_mod, "FastMCP", None) is not None:
      installed = True
      origin = getattr(fastmcp_mod, "__file__", None)
  except (ImportError, ValueError):
    installed = False
  return {
      "installed": installed,
      "origin": origin,
      "day0_stdlib_fallback_ready": True,
  }


def resolve_configured_host(
    explicit_host: str | None = None,
    config_path: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> tuple[str | None, str]:
  """Resolves an optional target Windows host alias and its config source."""
  if explicit_host and explicit_host.strip():
    return explicit_host.strip(), "cli_flag"
  _ = (config_path, home_dir)
  return None, "unconfigured"


def check_windows_bridge(
    host_alias: str | None,
    home_dir: pathlib.Path | None = None,
    timeout_s: float = 1.5,
) -> dict[str, Any]:
  """Checks optional remote host transport readiness (local-only when stripped)."""
  if not host_alias:
    return {
        "configured": False,
        "host_alias": None,
        "bridge_healthy": False,
        "detail": (
            "No Windows host alias configured (optional; router works offline)."
        ),
    }
  result: dict[str, Any] = {
      "configured": False,
      "host_alias": host_alias,
      "bridge_healthy": False,
      "detail": "Remote Windows host transport is unavailable in local mode.",
  }
  _ = (home_dir, timeout_s)
  return result


def summarize_routing_references(
    routing_matrix_path: pathlib.Path = ROUTING_MATRIX_PATH,
    pipelines_path: pathlib.Path = PIPELINES_PATH,
) -> dict[str, Any]:
  """Summarizes `routing_matrix.json` and `cross_tool_pipelines.json`."""
  matrix_ok = routing_matrix_path.is_file()
  pipelines_ok = pipelines_path.is_file()
  route_count = 0
  pipeline_count = 0
  if matrix_ok:
    try:
      rm = json.loads(routing_matrix_path.read_text(encoding="utf-8"))
      if isinstance(rm, Mapping):
        route_count = len(rm.get("routes") or ())
    except (OSError, ValueError):
      matrix_ok = False
  if pipelines_ok:
    try:
      pl = json.loads(pipelines_path.read_text(encoding="utf-8"))
      if isinstance(pl, Mapping):
        pipeline_count = len(pl.get("pipelines") or ())
    except (OSError, ValueError):
      pipelines_ok = False
  return {
      "present": bool(
          matrix_ok and pipelines_ok and route_count > 0 and pipeline_count > 0
      ),
      "routing_matrix_path": str(routing_matrix_path),
      "routing_matrix_present": matrix_ok,
      "route_count": route_count,
      "pipelines_path": str(pipelines_path),
      "pipelines_present": pipelines_ok,
      "pipeline_count": pipeline_count,
  }


def summarize_api_catalog(
    catalog_gz_path: pathlib.Path = CATALOG_GZ_PATH,
) -> dict[str, Any]:
  """Summarizes the bundled `eda_api_catalog.json.gz` Schema 1.3 API catalog."""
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
    vendor_counts = payload.get("counts_by_vendor", {})
  elif isinstance(payload, list):
    entries = payload
    schema_ver = None
    vendor_counts = {}
  else:
    entries = []
    schema_ver = None
    vendor_counts = {}
  return {
      "present": True,
      "path": str(catalog_gz_path),
      "schema_version": schema_ver,
      "entry_count": len(entries),
      "counts_by_vendor": (
          dict(vendor_counts) if isinstance(vendor_counts, Mapping) else {}
      ),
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
        "error_code": "LAUNCHER_NOT_FOUND",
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
              "clientInfo": dict(
                  name="setup_em_tool_router_mcp",
                  version=f"{1}.{0}",
              ),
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
  with tempfile.TemporaryDirectory(prefix="router_mcp_smoke_") as smoke_tmp:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["EM_ROUTER_MCP_FAKE_HOST"] = "1"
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
                "_router_smoke_launcher", launcher_path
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
      "tool_names": [
          str(t.get("name", "")) for t in tools if isinstance(t, Mapping)
      ],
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
    summarize_catalog: bool = True,
) -> dict[str, Any]:
  """Collects a structured readiness report for `em-tool-router`."""
  host_alias, host_source = resolve_configured_host(
      explicit_host=explicit_host, config_path=config_path, home_dir=home_dir
  )
  ephemeral_reason = classify_ephemeral_launcher_path(launcher_path)
  bridge_info = (
      {"configured": True, "transport": "local_windows", "bridge_healthy": True}
      if os.name == "nt" and not host_alias
      else check_windows_bridge(host_alias, home_dir=home_dir)
  )
  ref_summary = summarize_routing_references()
  if summarize_catalog:
    api_summary = summarize_api_catalog()
  else:
    api_summary = {
        "present": CATALOG_GZ_PATH.is_file(),
        "path": str(CATALOG_GZ_PATH),
        "skipped": True,
    }
  fastmcp_info = check_fastmcp_available()
  smoke = (
      probe_stdio_server(python_exe, launcher_path)
      if run_smoke
      else {"ok": True, "skipped": True}
  )

  return {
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
      "configured_windows_host": {"alias": host_alias, "source": host_source},
      "windows_bridge": bridge_info,
      "routing_references": ref_summary,
      "api_catalog": api_summary,
      "stdio_smoke": smoke,
  }


def install_fastmcp_package(
    python_exe: str, dry_run: bool = False
) -> dict[str, Any]:
  """Installs `mcp` via `python -m pip install --user mcp` (or previews)."""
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


def build_router_mcp_server_entry(
    *,
    python_exe: str,
    launcher_path: pathlib.Path,
    host_alias: str | None = None,
) -> dict[str, Any]:
  """Builds the JSON `mcpServers['em-tool-router']` entry."""
  env_map: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1"}
  _ = host_alias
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
                f" ({ephemeral_reason}): {launcher_path}. Run"
                " setup_em_tool_router_mcp.py from a persistent checkout or"
                " pass --force to override."
            ),
        },
    }

  if not launcher_path.is_file() and not force:
    return {
        "ok": False,
        "error": {
            "code": "LAUNCHER_NOT_FOUND",
            "launcher_path": str(launcher_path),
            "message": f"Launcher script does not exist: {launcher_path}.",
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
  effective_host = host_alias

  new_entry = build_router_mcp_server_entry(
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
  refs = report["routing_references"]
  host_lines = [
      f"  Execution Mode  : local ({report['platform']})",
  ]
  lines = [
      f"EDA Router MCP Setup Check ({report['server_key']})",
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
      *host_lines,
      (
          f"  Routing Data    : {refs.get('route_count', 0)} routes,"
          f" {refs.get('pipeline_count', 0)} cross-tool pipelines"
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
  ]
  if report.get("launcher_ephemeral_reason"):
    lines.append(
        "  Warning         : launcher is in an ephemeral path"
        f" ({report['launcher_ephemeral_reason']}); --register-mcp will refuse"
        " without --force."
    )
  return "\n".join(lines)


@dataclasses.dataclass(frozen=True)
class _SetupCliOptions:
  """Parsed CLI arguments for `setup_em_tool_router_mcp.py`."""

  check: bool = False
  install: bool = False
  register_mcp: bool = False
  config: pathlib.Path | None = None
  host: str | None = None
  python: str = dataclasses.field(default_factory=default_python_executable)
  launcher: pathlib.Path = LAUNCHER_SCRIPT_PATH
  dry_run: bool = False
  force: bool = False
  json_output: bool = False


_HELP_TEXT = """\
usage: setup_em_tool_router_mcp.py [--check] [--install] [--register-mcp]
                                   [--config PATH] [--host ALIAS]
                                   [--python EXE] [--launcher PATH]
                                   [--dry-run] [--force] [--json]

Check readiness, optionally install FastMCP, and safely register the
`em-tool-router` stdio MCP server.
"""


def _parse_cli_args(argv: Sequence[str]) -> _SetupCliOptions | None:
  """Parses CLI flags without external dependencies.

  Args:
    argv: Command-line argument tokens excluding `sys.argv[0]`.

  Returns:
    `_SetupCliOptions`, or `None` if `-h` / `--help` was requested.

  Raises:
    ValueError: If an unknown flag or missing option value is encountered.
  """
  check = False
  install = False
  register_mcp = False
  config: pathlib.Path | None = None
  host: str | None = None
  python_exe = default_python_executable()
  launcher = LAUNCHER_SCRIPT_PATH
  dry_run = False
  force = False
  json_output = False

  def _consume_val(idx: int, flag: str) -> tuple[str, int]:
    tok = argv[idx]
    if "=" in tok:
      return tok.split("=", 1)[1], idx + 1
    if idx + 1 >= len(argv):
      raise ValueError(f"{flag} requires a value.")
    return argv[idx + 1], idx + 2

  i = 0
  n = len(argv)
  while i < n:
    tok = argv[i]
    if tok in ("-h", "--help"):
      return None
    if tok == "--check":
      check = True
      i += 1
    elif tok == "--install":
      install = True
      i += 1
    elif tok == "--register-mcp":
      register_mcp = True
      i += 1
    elif tok == "--dry-run":
      dry_run = True
      i += 1
    elif tok == "--force":
      force = True
      i += 1
    elif tok == "--json":
      json_output = True
      i += 1
    elif (
        tok in ("--config", "--mcp-config")
        or tok.startswith("--config=")
        or tok.startswith("--mcp-config=")
    ):
      val, i = _consume_val(i, "--config")
      config = pathlib.Path(val)
    elif tok == "--host" or tok.startswith("--host="):
      val, i = _consume_val(i, "--host")
      host = val
    elif tok == "--python" or tok.startswith("--python="):
      val, i = _consume_val(i, "--python")
      python_exe = val
    elif (
        tok in ("--launcher", "--launcher-path")
        or tok.startswith("--launcher=")
        or tok.startswith("--launcher-path=")
    ):
      val, i = _consume_val(i, "--launcher")
      launcher = pathlib.Path(val)
    elif tok.startswith("--undefok"):
      if tok == "--undefok" and i + 1 < n:
        i += 2
      else:
        i += 1
    else:
      raise ValueError(f"Unknown argument: {tok!r}")

  return _SetupCliOptions(
      check=check,
      install=install,
      register_mcp=register_mcp,
      config=config,
      host=host,
      python=python_exe,
      launcher=launcher,
      dry_run=dry_run,
      force=force,
      json_output=json_output,
  )


def main(
    argv: Sequence[str] | None = None,
    *,
    home_dir: pathlib.Path | None = None,
) -> int:
  """CLI entry point (`0` success, `1` runtime error, `2` usage/guard refusal)."""
  raw_argv = list(sys.argv[1:] if argv is None else argv)
  try:
    args = _parse_cli_args(raw_argv)
  except ValueError as exc:
    sys.stderr.write(f"ERROR: {exc}\n{_HELP_TEXT}")
    return 2

  if args is None:
    sys.stdout.write(_HELP_TEXT)
    return 0

  do_check = args.check or (not args.install and not args.register_mcp)
  cfg_path = (
      args.config.expanduser()
      if args.config is not None
      else default_mcp_config_path(home_dir)
  )
  launcher_path = args.launcher.expanduser().resolve()

  combined: dict[str, Any] = {"ok": True}
  exit_code = 0

  if do_check:
    check_report = run_environment_check(
        python_exe=args.python,
        launcher_path=launcher_path,
        explicit_host=args.host,
        config_path=cfg_path,
        home_dir=home_dir,
    )
    combined["check"] = check_report
    ready = bool(
        check_report["launcher_exists"]
        and check_report["routing_references"]["present"]
        and check_report["stdio_smoke"]["ok"]
    )
    if not ready:
      combined["ok"] = False
      if not check_report["launcher_exists"]:
        combined["error"] = {
            "code": "LAUNCHER_NOT_FOUND",
            "message": f"Launcher script not found: {launcher_path}",
        }
        combined["error_code"] = "LAUNCHER_NOT_FOUND"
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
        host_alias=args.host,
        force=args.force,
    )
    reg_res = apply_mcp_registration(plan, dry_run=args.dry_run)
    combined["register_mcp"] = reg_res
    if not reg_res.get("ok"):
      combined["ok"] = False
      err_obj = dict(reg_res.get("error") or {})
      err_code = str(err_obj.get("code") or "")
      combined["error"] = err_obj
      combined["error_code"] = err_code
      exit_code = max(
          exit_code, 2 if err_code == "EPHEMERAL_LAUNCHER_PATH" else 1
      )

  if args.json_output:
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
