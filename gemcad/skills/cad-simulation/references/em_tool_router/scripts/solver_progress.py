"""Read-only liveness probe for simulation runs."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import importlib.util
import json
import math
import os
import pathlib
import re
import sys
import textwrap
import time
from typing import Any, TypeGuard


def _load_hosts_probe() -> Any:
  """Loads sibling `hosts_probe` via package import or relative path."""
  hosts_path = (
      pathlib.Path(os.path.abspath(__file__)).parent / "mcp/hosts_probe.py"
  )
  spec = importlib.util.spec_from_file_location("em_router_hosts", hosts_path)
  if spec is None or spec.loader is None:
    raise ImportError(f"Unable to load hosts_probe from {hosts_path}")
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


hosts_probe: Any = _load_hosts_probe()

DISABLE_ENV_VAR = "EM_PROGRESS_PROBE_DISABLE"
DISABLE_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
CPU_EPS_S = 0.5
DEFAULT_MIN_QUIET_S = 180.0
NO_CPU_MIN_QUIET_S = 300.0
MIN_WORKDIR_MATCH_LEN = 6
STARTED_AT_GRACE_S = 2.0
BLOCKING_WINDOW_MARKERS: tuple[str, ...] = (
    "choose license suites",
    "keysight license warning",
    "cst license expiring",
)
_EXIT_CODE_LINE_RE = re.compile(r"^\s*(-?\d+)\s*$")

_REMOTE_SNAPSHOT_PS_TEMPLATE = textwrap.dedent(r"""\
    $ErrorActionPreference = 'SilentlyContinue'
    $wd = '__WORKDIR__'
    $epoch = (Get-Date '1970-01-01T00:00:00Z').ToUniversalTime()
    $ts = ((Get-Date).ToUniversalTime() - $epoch).TotalSeconds
    $wdExists = Test-Path -LiteralPath $wd -PathType Container
    $gpMap = @{}
    foreach ($gp in @(Get-Process)) { $gpMap["$($gp.Id)"] = $gp }
    $procs = @(Get-CimInstance Win32_Process | ForEach-Object {
      $g = $gpMap["$($_.ProcessId)"]
      @{ pid = $_.ProcessId; ppid = $_.ParentProcessId; name = $_.Name
         cmd = $_.CommandLine; cpu = $g.CPU; title = "$($g.MainWindowTitle)" }
    })
    $files = @(); $rcText = $null
    if ($wdExists) {
      $files = @(Get-ChildItem -LiteralPath $wd -Recurse -File -Force |
        ForEach-Object { @{ path = $_.Name; size = $_.Length
          mtime = ($_.LastWriteTimeUtc - $epoch).TotalSeconds } })
      $rcFile = Get-ChildItem -LiteralPath $wd -File -Force | Where-Object {
        $_.Name -match '^\.[a-z0-9_]+_exit_code$' -and $_.Length -le 64
      } | Select-Object -First 1
      if ($rcFile) {
        $rcText = "$(Get-Content -LiteralPath $rcFile.FullName -TotalCount 1)"
      }
    }
    @{ ts = $ts; wd_exists = $wdExists; procs = $procs; files = $files
       rc_text = $rcText } | ConvertTo-Json -Depth 4 -Compress
""").strip()


def normalize_path(text: str) -> str:
  """Normalizes path separators, trailing slashes, and case for matching."""
  return text.strip().replace("/", "\\").rstrip("\\").lower()


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
  return (
      isinstance(value, (int, float))
      and not isinstance(value, bool)
      and math.isfinite(value)
  )


def _make_result(state: str, reason_code: str, **fields: Any) -> dict[str, Any]:
  return {
      "ok": True,
      "state": state,
      "reason_code": reason_code,
      "alive_pids": [],
      "exit_code": None,
      "blocking_window": None,
      "desktop_locked": False,
      "delta": None,
      "sample": None,
      **fields,
  }


def _select_alive_processes(
    procs: Sequence[Mapping[str, Any]], work_dir: str, target_pid: int | None
) -> tuple[list[int], dict[int, Mapping[str, Any]]]:
  """Returns sorted matched live PIDs and pid->row lookup."""
  procs_by_pid: dict[int, Mapping[str, Any]] = {}
  children_by_ppid: dict[int, list[int]] = {}
  for proc in procs:
    pid, ppid = proc.get("pid"), proc.get("ppid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
      continue
    procs_by_pid[pid] = proc
    if isinstance(ppid, int) and not isinstance(ppid, bool) and ppid > 0:
      if ppid != pid:
        children_by_ppid.setdefault(ppid, []).append(pid)

  matched = {target_pid} if target_pid in procs_by_pid else set()
  norm_wd = normalize_path(work_dir)
  if len(norm_wd) >= MIN_WORKDIR_MATCH_LEN:
    pattern = re.compile(rf"{re.escape(norm_wd)}(?=$|[\\\"'\s])")
    for pid, proc in procs_by_pid.items():
      cmd = proc.get("cmd")
      if isinstance(cmd, str) and pattern.search(normalize_path(cmd)):
        matched.add(pid)

  pending = list(matched)
  while pending:
    for child in children_by_ppid.get(pending.pop(), ()):
      if child not in matched:
        matched.add(child)
        pending.append(child)
  return sorted(matched), procs_by_pid


def _compute_delta(
    sample: Mapping[str, Any], prev: Mapping[str, Any] | None
) -> dict[str, Any] | None:
  """Computes elapsed time, CPU, byte, and mtime deltas from prev."""
  if prev is None:
    return None
  cpu_delta: float | None = None
  if sample["cpu_readable"] and prev["cpu_readable"]:
    if "pid_cpu" in sample and "pid_cpu" in prev:
      prev_map = prev["pid_cpu"]
      cpu_delta = round(
          sum(
              max(0.0, float(val) - float(prev_map.get(key, 0.0)))
              for key, val in sample["pid_cpu"].items()
          ),
          4,
      )
    else:
      cpu_delta = round(float(sample["cpu_s"]) - float(prev["cpu_s"]), 4)
  elapsed_s = round(max(0.0, float(sample["ts"]) - float(prev["ts"])), 3)
  mtime_diff = float(sample["max_mtime"]) - float(prev["max_mtime"])
  return {
      "elapsed_s": elapsed_s,
      "cpu_s": cpu_delta,
      "bytes": int(sample["total_bytes"] - prev["total_bytes"]),
      "mtime_s": round(max(0.0, mtime_diff), 3),
  }


def _check_bridge(payload: Any) -> dict[str, Any] | None:
  if not isinstance(payload, Mapping):
    return _make_result("unknown", "INVALID_SNAPSHOT")
  bridge_ok = payload.get("bridge_ok", True)
  if not isinstance(bridge_ok, bool):
    return _make_result("unknown", "INVALID_SNAPSHOT")
  return None if bridge_ok else _make_result("unknown", "BRIDGE_UNREACHABLE")


def evaluate_snapshot(
    snapshot: Any,
    args: argparse.Namespace,
    prev_sample: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Evaluates one snapshot dict into the contract's 9-key probe result."""
  err = _check_bridge(snapshot)
  if err is not None:
    return err

  procs, files = snapshot.get("procs"), snapshot.get("files")
  locked = snapshot.get("desktop_locked", False)
  win_titles = snapshot.get("window_titles", [])
  rc_text = snapshot.get("rc_text")
  if not (
      _is_finite_number(snapshot.get("ts"))
      and isinstance(snapshot.get("wd_exists"), bool)
      and isinstance(procs, list)
      and all(isinstance(row, Mapping) for row in procs)
      and isinstance(files, list)
      and all(isinstance(row, Mapping) for row in files)
      and isinstance(locked, bool)
      and isinstance(win_titles, list)
      and (rc_text is None or isinstance(rc_text, str))
  ):
    return _make_result("unknown", "INVALID_SNAPSHOT")

  alive_pids, procs_by_pid = _select_alive_processes(
      procs, args.work_dir, args.pid
  )
  pid_cpu = {
      str(pid): round(float(cpu), 4)
      for pid in alive_pids
      if _is_finite_number(cpu := procs_by_pid[pid].get("cpu")) and cpu >= 0
  }
  total_bytes = 0
  kept_mtimes: list[float] = []
  min_mtime = (
      None if args.started_at is None else args.started_at - STARTED_AT_GRACE_S
  )
  for entry in files:
    size, mtime = entry.get("size"), entry.get("mtime")
    if _is_finite_number(size) and size >= 0 and _is_finite_number(mtime):
      if min_mtime is None or float(mtime) >= min_mtime:
        total_bytes += int(size)
        kept_mtimes.append(float(mtime))
  sample: dict[str, Any] = {
      "ts": float(snapshot["ts"]),
      "alive_pids": alive_pids,
      "cpu_s": round(sum(pid_cpu.values()), 4),
      "cpu_readable": bool(pid_cpu),
      "pid_cpu": pid_cpu,
      "total_bytes": total_bytes,
      "max_mtime": round(max(kept_mtimes, default=0.0), 3),
  }
  delta = _compute_delta(sample, prev_sample)
  base: dict[str, Any] = {
      "desktop_locked": locked,
      "delta": delta,
      "sample": sample,
  }

  if not alive_pids:
    exit_code = args.exit_code
    if exit_code is None and rc_text:
      rc_lines = rc_text.splitlines()
      match = _EXIT_CODE_LINE_RE.fullmatch(rc_lines[0]) if rc_lines else None
      exit_code = int(match.group(1)) if match else None
    if not snapshot["wd_exists"] and exit_code is None:
      return _make_result("unknown", "WORKDIR_MISSING", **base)
    return _make_result("exited", "PROCESS_EXITED", exit_code=exit_code, **base)

  base["alive_pids"] = alive_pids
  titles = [procs_by_pid[pid].get("title") for pid in alive_pids] + win_titles
  lowered = [text.lower() for text in titles if isinstance(text, str) and text]
  for marker in BLOCKING_WINDOW_MARKERS:
    if any(marker in title for title in lowered):
      clean = hosts_probe.scrub_sensitive_endpoints(marker)
      return _make_result(
          "waiting", "BLOCKING_WINDOW", blocking_window=clean, **base
      )

  cpu_s = None if delta is None else delta["cpu_s"]
  zero_delta = (
      delta is not None
      and (cpu_s is None or cpu_s < CPU_EPS_S)
      and delta["bytes"] == 0
      and delta["mtime_s"] == 0.0
  )
  if locked and args.mode == "gui" and (delta is None or zero_delta):
    return _make_result("waiting", "DESKTOP_LOCKED_GUI", **base)
  if delta is None:
    return _make_result("unknown", "NEED_SECOND_SAMPLE", **base)
  if not zero_delta:
    return _make_result("moving", "DELTA_POSITIVE", **base)
  quiet_s = DEFAULT_MIN_QUIET_S if cpu_s is not None else NO_CPU_MIN_QUIET_S
  if args.min_quiet_seconds is not None:
    quiet_s = args.min_quiet_seconds
  if delta["elapsed_s"] >= quiet_s:
    return _make_result("stalled", "ZERO_DELTA_ELAPSED", **base)
  return _make_result("unknown", "QUIET_WINDOW_NOT_ELAPSED", **base)


def load_prev_sample(state_file: str | None) -> dict[str, Any] | None:
  """Loads a prior valid sample from state_file, or None if missing/corrupt."""
  if not state_file:
    return None
  try:
    parsed = json.loads(pathlib.Path(state_file).read_text(encoding="utf-8"))
  except (OSError, ValueError, UnicodeDecodeError):
    return None
  sample = parsed.get("sample") if isinstance(parsed, Mapping) else None
  if not isinstance(sample, Mapping):
    return None
  total_bytes = sample.get("total_bytes")
  nums_ok = all(
      _is_finite_number(sample.get(key)) for key in ("ts", "cpu_s", "max_mtime")
  )
  bytes_ok = isinstance(total_bytes, int) and not isinstance(total_bytes, bool)
  if not (
      nums_ok and bytes_ok and isinstance(sample.get("cpu_readable"), bool)
  ):
    return None
  raw_map = sample.get("pid_cpu")
  if raw_map is not None:
    if not isinstance(raw_map, Mapping) or not all(
        isinstance(key, str) and _is_finite_number(val)
        for key, val in raw_map.items()
    ):
      return None
  return dict(sample)


def evaluate_offline_payload(
    payload: Any,
    args: argparse.Namespace,
    prev_sample: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Evaluates a single- or two-sample offline snapshot JSON payload."""
  err = _check_bridge(payload)
  if err is not None:
    return err
  if "samples" not in payload:
    return evaluate_snapshot(payload, args, prev_sample=prev_sample)
  samples = payload["samples"]
  valid_list = isinstance(samples, list) and len(samples) in (1, 2)
  if not valid_list or not all(isinstance(row, Mapping) for row in samples):
    return _make_result("unknown", "INVALID_SNAPSHOT")
  if len(samples) == 2 and prev_sample is None:
    first = evaluate_snapshot(samples[0], args, prev_sample=None)
    if first["sample"] is None:
      return first
    prev_sample = first["sample"]
  return evaluate_snapshot(samples[-1], args, prev_sample=prev_sample)


def build_remote_snapshot_command(work_dir: str) -> str:
  """Builds the read-only PowerShell snapshot script for work_dir."""
  return _REMOTE_SNAPSHOT_PS_TEMPLATE.replace(
      "__WORKDIR__", work_dir.replace("'", "''")
  )


def probe_live(
    host_alias: str,
    args: argparse.Namespace,
    prev_sample: Mapping[str, Any] | None = None,
    *,
    bridge_module: Any | None = None,
    state_dir: pathlib.Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
  """Probes a live simulation run when a host client is configured."""
  host = hosts_probe.resolve_configured_windows_host(
      host_alias, state_dir=state_dir
  )
  bridge = bridge_module or hosts_probe.load_bridge_module()
  if bridge is None or not host:
    return _make_result("unknown", "BRIDGE_UNREACHABLE")
  state_arg = str(state_dir) if state_dir is not None else None
  ps_cmd = build_remote_snapshot_command(args.work_dir)

  for attempt in (1, 2):
    try:
      status = bridge.bridge_status(host, timeout_s=4.0, state_dir=state_arg)
      if not isinstance(status, Mapping) or not status.get("ok"):
        return _make_result("unknown", "BRIDGE_UNREACHABLE")
      exec_res = bridge.bridge_exec(
          host,
          command=ps_cmd,
          shell="powershell",
          timeout_s=20.0,
          state_dir=state_arg,
      )
    # Remote bridge transport can raise arbitrary RPC, socket, or decode errors.
    except Exception:  # pylint: disable=broad-exception-caught
      return _make_result("unknown", "BRIDGE_UNREACHABLE")
    exec_ok = isinstance(exec_res, Mapping) and exec_res.get("ok")
    exec_rc = exec_res.get("returncode") if exec_ok else None
    if not exec_ok or isinstance(exec_rc, bool) or exec_rc != 0:
      return _make_result("unknown", "BRIDGE_UNREACHABLE")

    lines = str(exec_res.get("stdout") or "").strip().splitlines()
    try:
      raw_ps = json.loads(lines[-1]) if lines else None
    except ValueError:
      raw_ps = None
    if not isinstance(raw_ps, Mapping):
      return _make_result("unknown", "INVALID_SNAPSHOT")
    snap = dict(raw_ps)
    for key in ("procs", "files"):
      rows = raw_ps.get(key)
      if rows is None:
        snap[key] = []
      elif isinstance(rows, Mapping):
        snap[key] = [dict(rows)]
    snap["desktop_locked"] = bool(status.get("desktop_locked", False))
    snap["window_titles"] = []
    snap["bridge_ok"] = True

    result = evaluate_snapshot(snap, args, prev_sample=prev_sample)
    need_win = (
        args.check_windows
        or args.mode == "gui"
        or result["state"] in ("unknown", "stalled")
    )
    if (
        result["alive_pids"]
        and result["blocking_window"] is None
        and need_win
        and hasattr(bridge, "bridge_gui_control")
    ):
      gui_cfg = {"action": "inspect", "include_children": False}
      try:
        gui_res = bridge.bridge_gui_control(
            host, gui_cfg, timeout_s=15.0, state_dir=state_arg
        )
      # Optional GUI progress probe must fail-soft on any transport/UI error.
      except Exception:  # pylint: disable=broad-exception-caught
        gui_res = None
      if isinstance(gui_res, Mapping) and gui_res.get("ok"):
        report = gui_res.get("report")
        windows = report.get("windows") if isinstance(report, Mapping) else None
        if isinstance(windows, list):
          titles = [
              str(win["title"])
              for win in windows
              if isinstance(win, Mapping) and win.get("title")
          ]
          if titles:
            snap["window_titles"] = titles
            result = evaluate_snapshot(snap, args, prev_sample=prev_sample)
    need_two = result["reason_code"] == "NEED_SECOND_SAMPLE"
    if attempt == 2 or not need_two or args.wait_seconds <= 0.0:
      return result
    sleep_fn(args.wait_seconds)
    prev_sample = result["sample"]
  return _make_result("unknown", "INVALID_SNAPSHOT")


def parse_args(
    argv: Sequence[str] | None = None,
) -> tuple[argparse.Namespace, str]:
  """Parses and validates CLI arguments, returning (args, clean_host)."""
  parser = argparse.ArgumentParser()
  parser.add_argument("--work-dir", required=True)
  parser.add_argument("--host", default=None)
  parser.add_argument("--pid", type=int, default=None)
  parser.add_argument("--exit-code", type=int, default=None)
  parser.add_argument("--mode", choices=("batch", "gui"), default="batch")
  parser.add_argument("--state-file", default=None)
  parser.add_argument("--min-quiet-seconds", type=float, default=None)
  parser.add_argument("--started-at", type=float, default=None)
  parser.add_argument("--wait-seconds", type=float, default=0.0)
  parser.add_argument("--check-windows", action="store_true")
  parser.add_argument("--snapshot-json", default=None)
  args = parser.parse_args(argv)
  if not args.work_dir.strip() or any(ch in args.work_dir for ch in "\r\n\x00"):
    raise ValueError("--work-dir must be a non-empty single-line path.")
  if args.pid is not None and args.pid <= 0:
    raise ValueError("--pid must be a positive integer.")
  quiet_s, wait_s = args.min_quiet_seconds, args.wait_seconds
  if quiet_s is not None and (not math.isfinite(quiet_s) or quiet_s <= 0):
    raise ValueError("--min-quiet-seconds must be a finite positive number.")
  if args.started_at is not None and not math.isfinite(args.started_at):
    raise ValueError("--started-at must be a finite Unix timestamp.")
  if not math.isfinite(wait_s) or wait_s < 0:
    raise ValueError("--wait-seconds must be a finite non-negative number.")
  clean_host = hosts_probe.validate_host_alias(args.host)
  return args, clean_host


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    bridge_module: Any | None = None,
    state_dir: pathlib.Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
  """CLI entry point returning 0 on valid runs and 2 on invalid arguments."""
  try:
    args, clean_host = parse_args(argv)
  except SystemExit as exc:
    return exc.code if isinstance(exc.code, int) else 2
  except (ValueError, hosts_probe.HostProbeError) as exc:
    sys.stderr.write(f"Error: {exc}\n")
    return 2

  src_env = os.environ if env is None else env
  if src_env.get(DISABLE_ENV_VAR, "").strip().lower() in DISABLE_VALUES:
    sys.stdout.write(json.dumps(_make_result("unknown", "DISABLED")) + "\n")
    return 0

  prev_sample = load_prev_sample(args.state_file)
  if args.snapshot_json is not None:
    try:
      raw_text = pathlib.Path(args.snapshot_json).read_bytes().decode("utf-8")
      result = evaluate_offline_payload(json.loads(raw_text), args, prev_sample)
    except OSError as exc:
      sys.stderr.write(f"Error reading --snapshot-json: {exc}\n")
      return 2
    except (UnicodeDecodeError, ValueError):
      result = _make_result("unknown", "INVALID_SNAPSHOT")
  else:
    result = probe_live(
        clean_host,
        args,
        prev_sample,
        bridge_module=bridge_module,
        state_dir=state_dir,
        sleep_fn=sleep_fn,
    )

  if args.state_file and result.get("sample") is not None:
    state_path = pathlib.Path(args.state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(result) + "\n", encoding="utf-8")
  sys.stdout.write(json.dumps(result) + "\n")
  return 0


if __name__ == "__main__":
  sys.exit(main())
