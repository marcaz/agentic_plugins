#!/usr/bin/env python3
"""Self-service setup, registration, and smoke-check CLI for `ansys-simulation`.

Pure Python standard-library CLI supporting Linux, macOS, and Windows:
  1. `--check`: Prints a human-readable + JSON environment report.
  2. `--install [--venv PATH] [--with-pyaedt]`: Creates a virtual environment
     and installs `mcp` (plus `pyaedt`, `pyedb`, `psutil` when `--with-pyaedt`
     is set).
  3. `--register-mcp [--config PATH] [--disable-legacy]`: Registers the
     `ansys-simulation` server via the agent CLI (`agy mcp add`) when
     available, or safely backs up and merges
     `~/.gemini/config/mcp_config.json`,
     detects legacy `ansys-aedt` entries to prevent broker contention, and runs
     a stdio `tools/list` smoke verification.
  4. `--dry-run`: Previews every filesystem, pip, or config write without
     modifying the host.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, TYPE_CHECKING
import venv

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True


def _sanitize_sys_path() -> None:
  mcp_dir = str(pathlib.Path(__file__).resolve().parent)
  scripts_parent = str(pathlib.Path(__file__).resolve().parents[1])
  cleaned: list[str] = []
  for entry in sys.path:
    if not entry:
      continue
    resolved = os.path.abspath(entry)
    if resolved == scripts_parent:
      continue
    cleaned.append(entry)
  if mcp_dir not in cleaned:
    cleaned.append(mcp_dir)
  sys.path[:] = cleaned


_sanitize_sys_path()

if not TYPE_CHECKING and "install_detect" not in globals():
  import install_detect  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

SERVER_KEY = "ansys-simulation"
LEGACY_SERVER_KEY = "ansys-aedt"
CORE_PIP_PACKAGES: tuple[str, ...] = ("mcp",)
PYAEDT_PIP_PACKAGES: tuple[str, ...] = ("pyaedt", "pyedb", "psutil")


def default_launcher_path(
    script_path: pathlib.Path | None = None,
) -> pathlib.Path:
  """Returns the canonical `launch_ansys_simulation_mcp.py` path."""
  here = (script_path or pathlib.Path(__file__)).resolve()
  return here.parent / "launch_ansys_simulation_mcp.py"


def default_mcp_config_path(
    *, home_dir: pathlib.Path | None = None
) -> pathlib.Path:
  """Returns `~/.gemini/config/mcp_config.json`."""
  home = home_dir if home_dir is not None else pathlib.Path.home()
  return home / ".gemini" / "config" / "mcp_config.json"


def inspect_mcp_config_legacy(
    config_path: pathlib.Path,
) -> dict[str, Any]:
  """Checks whether `config_path` contains a legacy `ansys-aedt` server entry."""
  if not config_path.is_file():
    return {
        "config_path": str(config_path),
        "exists": False,
        "has_legacy_ansys_aedt": False,
        "has_ansys_simulation": False,
    }
  try:
    parsed = json.loads(config_path.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as exc:
    return {
        "config_path": str(config_path),
        "exists": True,
        "parse_error": str(exc),
        "has_legacy_ansys_aedt": False,
        "has_ansys_simulation": False,
    }
  servers = parsed.get("mcpServers") if isinstance(parsed, Mapping) else None
  if not isinstance(servers, Mapping):
    servers = {}
  return {
      "config_path": str(config_path),
      "exists": True,
      "has_legacy_ansys_aedt": LEGACY_SERVER_KEY in servers,
      "has_ansys_simulation": SERVER_KEY in servers,
  }


def format_human_report(
    env_report: Mapping[str, Any],
    legacy_info: Mapping[str, Any],
) -> str:
  """Renders a concise human-readable summary ahead of JSON output."""
  os_info = env_report.get("os", {})
  srv_info = env_report.get("server", {})
  wrk_info = env_report.get("worker", {})
  installs = env_report.get("aedt_installations", [])
  missing = env_report.get("missing_packages", [])

  lines = [
      "=== ansys-simulation MCP Environment Report ===",
      (
          f"OS / Python      : {os_info.get('system')}"
          f" ({os_info.get('machine')}) / Python"
          f" {os_info.get('python_version')}"
      ),
      (
          f"Server Transport : {srv_info.get('transport_mode')} (mcp="
          f"{srv_info.get('packages', {}).get('mcp')})"
      ),
      (
          f"Worker Python    : {wrk_info.get('python_executable')} "
          f"[{wrk_info.get('source')}]"
      ),
      (
          "Worker Packages  :"
          f" pyaedt={wrk_info.get('packages', {}).get('pyaedt')},"
          f" pyedb={wrk_info.get('packages', {}).get('pyedb')},"
          f" psutil={wrk_info.get('packages', {}).get('psutil')}"
      ),
      (
          "AEDT Installs    : "
          + (
              ", ".join(
                  f"{i.get('version')} ({i.get('install_dir')})"
                  for i in installs
              )
              if installs
              else "none detected"
          )
      ),
      f"License Env Set  : {env_report.get('license_configured')}",
  ]
  if missing:
    lines.append(f"Missing Packages : {', '.join(missing)}")
    lines.append(f"Setup Command    : {env_report.get('setup_command')}")
  if legacy_info.get("has_legacy_ansys_aedt"):
    lines.append(
        f"Legacy Notice    : '{LEGACY_SERVER_KEY}' is configured in"
        f" {legacy_info.get('config_path')}; pass --register-mcp"
        " --disable-legacy to prevent two brokers competing for one AEDT"
        " session."
    )
  return "\n".join(lines)


def install_venv(
    venv_dir: pathlib.Path,
    *,
    with_pyaedt: bool = False,
    dry_run: bool = False,
    os_name: str | None = None,
    cmd_runner: Callable[[Sequence[str]], int] | None = None,
) -> dict[str, Any]:
  """Creates `venv_dir` and installs `mcp` (+ optional `pyaedt`/`pyedb`/`psutil`)."""
  packages = list(CORE_PIP_PACKAGES)
  if with_pyaedt:
    packages.extend(PYAEDT_PIP_PACKAGES)

  py_bin = install_detect.venv_python_path(venv_dir, os_name=os_name)
  pip_cmd = [str(py_bin), "-B", "-m", "pip", "install", "--upgrade", *packages]

  if dry_run:
    return {
        "ok": True,
        "dry_run": True,
        "venv_dir": str(venv_dir),
        "venv_python": str(py_bin),
        "packages": packages,
        "planned_commands": [
            f"python -m venv {venv_dir}",
            " ".join(pip_cmd),
        ],
    }

  if not py_bin.is_file():
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    builder = venv.EnvBuilder(with_pip=True, clear=False)
    builder.create(str(venv_dir))
    py_bin = install_detect.venv_python_path(venv_dir, os_name=os_name)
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
    clean_env = dict(os.environ)
    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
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
            "message": f"pip install exited with status {rc}.",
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
) -> dict[str, Any]:
  """Builds the `mcp_config.json` entry obeying `validate_mcp.go` rules."""
  return {
      "command": python_command,
      "args": ["-B", "-u", str(launcher_script.resolve())],
  }




_BRAIN_SCRATCH_MARKERS: tuple[str, ...] = ("/.gemini/antigravity/brain/",)


def classify_ephemeral_launcher_path(
    launcher_script: pathlib.Path,
) -> dict[str, str] | None:
  """Detects temp, brain-scratch, sandbox, or ephemeral launcher paths."""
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
    disable_legacy: bool = False,
    dry_run: bool = False,
    force: bool = False,
    existing_backup: pathlib.Path | None = None,
) -> dict[str, Any]:
  """Safely backs up and atomically merges `ansys-simulation` into JSON config."""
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
    raw = config_path.read_text(encoding="utf-8")
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict):
      raise ValueError(f"{config_path} root must be a JSON object.")
    existing = dict(parsed)

  servers = dict(existing.get("mcpServers") or {})
  had_legacy = LEGACY_SERVER_KEY in servers
  legacy_disabled = False
  if had_legacy and disable_legacy:
    legacy_entry = servers.pop(LEGACY_SERVER_KEY)
    disabled_map = dict(existing.get("_disabledMcpServers") or {})
    disabled_map[LEGACY_SERVER_KEY] = legacy_entry
    existing["_disabledMcpServers"] = disabled_map
    legacy_disabled = True

  entry = build_mcp_server_entry(python_command, launcher_script)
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
        "legacy_detected": had_legacy,
        "legacy_server": LEGACY_SERVER_KEY if had_legacy else None,
        "legacy_disabled": legacy_disabled,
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
      "legacy_detected": had_legacy,
      "legacy_server": LEGACY_SERVER_KEY if had_legacy else None,
      "legacy_disabled": legacy_disabled,
  }


_MCP_CLI_NAMES: tuple[str, ...] = ("agy",)


def register_mcp_server(
    *,
    python_command: str,
    launcher_script: pathlib.Path,
    config_path: pathlib.Path | None = None,
    explicit_config: bool = False,
    disable_legacy: bool = False,
    dry_run: bool = False,
    force: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
    cmd_runner: Callable[[Sequence[str]], int] | None = None,
) -> dict[str, Any]:
  """Registers `ansys-simulation` via the agent CLI or JSON config merge."""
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

  planned_entry = build_mcp_server_entry(python_command, launcher_script)
  legacy_check = inspect_mcp_config_legacy(target_cfg)
  pre_backup: pathlib.Path | None = None

  if not explicit_config and not (
      disable_legacy and legacy_check.get("has_legacy_ansys_aedt")
  ):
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
            "legacy_detected": bool(legacy_check.get("has_legacy_ansys_aedt")),
            "legacy_disabled": False,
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
            "legacy_detected": bool(legacy_check.get("has_legacy_ansys_aedt")),
            "legacy_disabled": False,
        }
      detail_suffix = f": {stderr_detail}" if stderr_detail else ""
      sys.stderr.write(
          f"[ansys-simulation] '{cli_name} mcp add' exited with code"
          f" {rc}{detail_suffix}; falling back to config file merge.\n"
      )
      sys.stderr.flush()

  return merge_mcp_config_file(
      target_cfg,
      python_command=python_command,
      launcher_script=launcher_script,
      disable_legacy=disable_legacy,
      dry_run=dry_run,
      force=force,
      existing_backup=pre_backup,
  )


def run_stdio_smoke_check(
    python_command: str,
    launcher_script: pathlib.Path,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
  """Runs an `initialize` + `tools/list` stdio round-trip against the launcher."""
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
  env = dict(os.environ)
  env["PYTHONDONTWRITEBYTECODE"] = "1"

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
  """CLI entrypoint for `setup_ansys_mcp.py`."""
  parser = argparse.ArgumentParser(
      description=(
          "Diagnose, install, and register the ansys-simulation MCP server."
      )
  )
  parser.add_argument(
      "--check",
      action="store_true",
      help="Print a read-only JSON and human-readable environment report.",
  )
  parser.add_argument(
      "--install",
      action="store_true",
      help="Create/update user venv and pip-install mcp.",
  )
  parser.add_argument(
      "--with-pyaedt",
      action="store_true",
      help="Also install pyaedt, pyedb, and psutil during --install.",
  )
  parser.add_argument(
      "--venv",
      default="",
      help="Override target virtual environment directory.",
  )
  parser.add_argument(
      "--register-mcp",
      action="store_true",
      help=(
          "Register ansys-simulation with the agent CLI or in mcp_config.json."
      ),
  )
  parser.add_argument(
      "--config",
      default="",
      help="Explicit mcp_config.json path override for --register-mcp.",
  )
  parser.add_argument(
      "--disable-legacy",
      action="store_true",
      help="Disable any legacy ansys-aedt entry when updating mcp_config.json.",
  )
  parser.add_argument(
      "-n",
      "--dry-run",
      action="store_true",
      help=(
          "Preview actions without creating files, installing, or editing"
          " configs."
      ),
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
      help="Print only the final JSON payload without the human summary.",
  )

  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
  if not (args.check or args.install or args.register_mcp):
    args.check = True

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
      else install_detect.default_setup_venv_dir()
  )

  summary: dict[str, Any] = {"ok": True, "dry_run": args.dry_run}

  if args.check or not (args.install or args.register_mcp):
    env_report = install_detect.collect_environment_report(
        setup_script_path=script_file
    )
    legacy_info = inspect_mcp_config_legacy(cfg_path)
    summary["environment"] = env_report
    summary["mcp_config_check"] = legacy_info
    if not args.json_only:
      print(format_human_report(env_report, legacy_info))

  selected_python = sys.executable or (
      "python" if os.name == "nt" else "python3"
  )

  if args.install:
    install_res = install_venv(
        venv_dir,
        with_pyaedt=args.with_pyaedt,
        dry_run=args.dry_run,
    )
    summary["install"] = install_res
    if not install_res.get("ok"):
      summary["ok"] = False
      print(json.dumps(summary, indent=2))
      return 1
    selected_python = str(install_res["venv_python"])
  else:
    candidate_venv_py = install_detect.venv_python_path(venv_dir)
    if candidate_venv_py.is_file():
      selected_python = str(candidate_venv_py)

  if args.register_mcp:
    reg_res = register_mcp_server(
        python_command=selected_python,
        launcher_script=launcher_script,
        config_path=cfg_path,
        explicit_config=explicit_cfg,
        disable_legacy=args.disable_legacy,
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
      smoke_res = run_stdio_smoke_check(smoke_py, launcher_script)
      summary["smoke_check"] = smoke_res
      if not smoke_res.get("ok"):
        summary["ok"] = False
        if "error" in smoke_res:
          summary["error"] = smoke_res["error"]

  print(json.dumps(summary, indent=2))
  return 0 if summary.get("ok") else 1


if __name__ == "__main__":
  raise SystemExit(main())
