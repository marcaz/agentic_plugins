"""Remote Windows Altium process-tree liveness sampler and job canceller.

Pure-stdlib helpers prepended into `altium_adapter.py` status polls and used as
the entrypoint for `altium_run_script_and_export(action='cancel')`.
Never uses `/IM` wildcard kills or terminates pre-existing `X2.EXE` PIDs.
"""

from __future__ import annotations

from collections.abc import Mapping
import ctypes
import json
import os
import signal
import subprocess
import time
from typing import Any

__all__ = (
    "sample_altium_process_activity",
    "_sample_altium_process_activity",
    "run_altium_cancel_job",
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_STILL_ACTIVE = 259


def sample_altium_process_activity(pid_num: int) -> dict[str, Any]:
  """Samples aggregate CPU time and Read/Write/Other I/O across a Win32 PID tree."""
  if os.name != "nt" or pid_num <= 0:
    return {"available": False, "proc_tree_count": 0}
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      return {"available": False, "proc_tree_count": 0}
    k32: Any = win_dll_cls("kernel32", use_last_error=True)

    class _Pe32W(ctypes.Structure):
      _fields_ = [
          ("dwSize", wintypes.DWORD),
          ("cntUsage", wintypes.DWORD),
          ("th32ProcessID", wintypes.DWORD),
          ("th32DefaultHeapID", ctypes.c_size_t),
          ("th32ModuleID", wintypes.DWORD),
          ("cntThreads", wintypes.DWORD),
          ("th32ParentProcessID", wintypes.DWORD),
          ("pcPriClassBase", wintypes.LONG),
          ("dwFlags", wintypes.DWORD),
          ("szExeFile", wintypes.WCHAR * 260),
      ]

    class _IoCounters(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    k32.GetProcessTimes.restype = ctypes.c_int
    k32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcessIoCounters.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    children_by_ppid: dict[int, list[int]] = {}
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    invalid_h = ctypes.c_void_p(-1).value
    if snap and snap != invalid_h:
      try:
        pe = _Pe32W()
        pe.dwSize = ctypes.sizeof(_Pe32W)  # pylint: disable=invalid-name
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
          cpid = int(pe.th32ProcessID)
          ppid = int(pe.th32ParentProcessID)
          if cpid > 0:
            children_by_ppid.setdefault(ppid, []).append(cpid)
          ok = k32.Process32NextW(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)

    tree_pids: list[int] = [pid_num]
    seen: set[int] = {pid_num}
    idx = 0
    while idx < len(tree_pids):
      cur_p = tree_pids[idx]
      idx += 1
      for ch in children_by_ppid.get(cur_p, ()):
        if ch not in seen:
          seen.add(ch)
          tree_pids.append(ch)

    total_cpu_s = 0.0
    total_io_bytes = 0
    sampled = 0
    for proc_pid in tree_pids:
      handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, proc_pid)
      if not handle:
        continue
      try:
        ec = wintypes.DWORD(0)
        if (
            not k32.GetExitCodeProcess(handle, ctypes.byref(ec))
            or int(ec.value) != _STILL_ACTIVE
        ):
          continue
        c_ft = ctypes.c_uint64(0)
        e_ft = ctypes.c_uint64(0)
        k_ft = ctypes.c_uint64(0)
        u_ft = ctypes.c_uint64(0)
        got = False
        if k32.GetProcessTimes(
            handle,
            ctypes.byref(c_ft),
            ctypes.byref(e_ft),
            ctypes.byref(k_ft),
            ctypes.byref(u_ft),
        ):
          total_cpu_s += (k_ft.value + u_ft.value) / 10_000_000.0
          got = True
        io_c = _IoCounters()
        if k32.GetProcessIoCounters(handle, ctypes.byref(io_c)):
          total_io_bytes += (
              int(io_c.ReadTransferCount)
              + int(io_c.WriteTransferCount)
              + int(io_c.OtherTransferCount)
          )
          got = True
        if got:
          sampled += 1
      finally:
        k32.CloseHandle(handle)
    return {
        "available": sampled > 0,
        "cpu_time_s": round(total_cpu_s, 4),
        "io_total_bytes": int(total_io_bytes),
        "proc_tree_count": sampled,
    }
  except Exception:  # pylint: disable=broad-exception-caught
    return {"available": False, "proc_tree_count": 0}


_sample_altium_process_activity = sample_altium_process_activity


def run_altium_cancel_job(cfg: Mapping[str, Any]) -> None:
  """Terminates ONLY the job's spawned PID and harvests partial artifacts."""
  sb = str(cfg.get("sandbox_dir") or "")
  out_dst = str(cfg.get("output_dir") or "")
  sentinel_path = str(cfg.get("sentinel_path") or "")
  started_sentinel_path = str(cfg.get("started_sentinel_path") or "")
  started_epoch = float(cfg.get("started_epoch") or 0.0)
  collect_partial = bool(cfg.get("collect_partial_artifacts", True))
  pull_artifacts = bool(cfg.get("pull_artifacts", False))
  max_pull_bytes = int(cfg.get("max_pull_bytes") or 0)

  find_procs = globals().get("_find_active_processes")
  active_before = list(find_procs(("x2",))) if callable(find_procs) else []
  active_x2_pids = {
      int(p["Id"])
      for p in active_before
      if isinstance(p, Mapping)
      and str(p.get("ProcessName") or "").lower() == "x2"
  }
  preexisting_raw = cfg.get("preexisting_x2_pids") or ()
  preexisting_set = {int(p) for p in preexisting_raw}
  spawned_pid = cfg.get("spawned_pid")

  terminated_spawned_pid: int | None = None
  spawned_pid_was_running = False
  preserved_preexisting_pid = False
  taskkill_returncode: int | None = None
  taskkill_timed_out = False
  termination_error = ""
  if spawned_pid is not None:
    spid = int(spawned_pid)
    if spid <= 0:
      pass
    elif spid in preexisting_set:
      preserved_preexisting_pid = True
    elif spid in active_x2_pids:
      spawned_pid_was_running = True
      try:
        if os.name == "nt":
          tk_res = subprocess.run(
              ["taskkill", "/PID", str(spid), "/T", "/F"],
              check=False,
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              timeout=5.0,
              creationflags=0x08000000,
          )
          taskkill_returncode = int(tk_res.returncode)
          if tk_res.returncode == 0:
            terminated_spawned_pid = spid
          else:
            termination_error = (
                f"taskkill /PID {spid} /T /F exited with code"
                f" {tk_res.returncode}."
            )
        else:
          os.kill(spid, signal.SIGTERM)
          terminated_spawned_pid = spid
      except subprocess.TimeoutExpired:
        taskkill_timed_out = True
        termination_error = f"taskkill /PID {spid} /T /F timed out after 5.0s."
      except (OSError, subprocess.SubprocessError) as err:
        termination_error = f"Failed to terminate Altium PID {spid}: {err}"
    elif os.name != "nt":
      try:
        os.kill(spid, 0)
        spawned_pid_was_running = True
      except OSError:
        pass
      if spawned_pid_was_running:
        try:
          os.kill(spid, signal.SIGTERM)
          terminated_spawned_pid = spid
        except OSError as err:
          termination_error = f"Failed to terminate Altium PID {spid}: {err}"

  active_after = (
      list(find_procs(("x2",)))
      if callable(find_procs) and terminated_spawned_pid is not None
      else active_before
  )

  sentinel_detected = bool(sentinel_path and os.path.isfile(sentinel_path))
  started_detected = bool(
      started_sentinel_path and os.path.isfile(started_sentinel_path)
  )
  elapsed_s = (
      round(max(0.0, time.time() - started_epoch), 2)
      if started_epoch > 0.0
      else 0.0
  )

  artifacts: list[dict[str, Any]] = []
  artifact_log_tails: dict[str, str] = {}
  pulled_zip_b64 = ""
  pulled_skipped: list[dict[str, Any]] = []
  collector = globals().get("_collect_altium_artifacts")
  if collect_partial and callable(collector):
    artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped = collector(
        out_dst,
        is_terminal=True,
        sentinel_detected=sentinel_detected,
        pull_artifacts=pull_artifacts,
        max_pull_bytes=max_pull_bytes,
    )

  stdout_txt = ""
  stderr_txt = ""
  for log_path, slot in (
      (os.path.join(sb, "x2_stdout.log"), "o"),
      (os.path.join(sb, "x2_stderr.log"), "e"),
  ):
    try:
      if os.path.isfile(log_path):
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
          tail = fh.read()[-1000:]
        if slot == "o":
          stdout_txt = tail
        else:
          stderr_txt = tail
    except OSError:
      pass

  termination_confirmed = (not spawned_pid_was_running) or (
      terminated_spawned_pid is not None
  )
  out_payload: dict[str, Any] = {
      "status": "cancelled" if termination_confirmed else "error",
      "ok": termination_confirmed,
      "cancelled": termination_confirmed,
      "termination_confirmed": termination_confirmed,
      "user_requested_cancel": True,
      "sandbox_dir": sb,
      "output_dir": out_dst,
      "sentinel_path": sentinel_path,
      "sentinel_detected": sentinel_detected,
      "started_detected": started_detected,
      "preexisting_x2_pids": [int(p) for p in preexisting_raw],
      "active_altium_sessions": active_after,
      "spawned_pid": int(spawned_pid) if spawned_pid is not None else None,
      "spawned_pid_was_running": spawned_pid_was_running,
      "preserved_preexisting_pid": preserved_preexisting_pid,
      "artifacts": artifacts,
      "elapsed_s": elapsed_s,
  }
  if terminated_spawned_pid is not None:
    out_payload["terminated_spawned_pid"] = terminated_spawned_pid
  if taskkill_returncode is not None:
    out_payload["taskkill_returncode"] = taskkill_returncode
  if taskkill_timed_out:
    out_payload["taskkill_timed_out"] = True
  if not termination_confirmed:
    out_payload["error"] = (
        termination_error
        or f"Could not confirm termination of Altium PID {spawned_pid}."
    )
  if stdout_txt:
    out_payload["stdout"] = stdout_txt
  if stderr_txt:
    out_payload["stderr"] = stderr_txt
  if artifact_log_tails:
    out_payload["artifact_log_tails"] = artifact_log_tails
  if pulled_zip_b64:
    out_payload["pulled_artifacts_zip_b64"] = pulled_zip_b64
  if pulled_skipped:
    out_payload["pulled_artifacts_skipped"] = pulled_skipped
  print(json.dumps(out_payload))
