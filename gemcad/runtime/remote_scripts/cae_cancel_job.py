"""Windows CAE async job cancellation script (Uplink v2 Python fast path)."""

from __future__ import annotations

import csv
import ctypes
import io
import json
import os
import signal
import subprocess
from typing import Any

_FILETIME_EPOCH_DIFF = 11644473600.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SYNCHRONIZE = 0x00100000
_TH32CS_SNAPPROCESS = 0x00000002
_STILL_ACTIVE = 259


def _terminate_win32_process_tree(pid_num: int) -> tuple[bool, bool]:
  """Walks and terminates creation-time-verified Windows descendants."""
  if pid_num <= 0:
    return False, False
  if os.name != "nt":
    try:
      os.kill(pid_num, signal.SIGTERM)
      return True, False
    except OSError:
      return False, False
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      try:
        os.kill(pid_num, signal.SIGTERM)
        return True, False
      except OSError:
        return False, False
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
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    def _get_live_creation_ft(target_pid: int) -> int | None:
      handle = k32.OpenProcess(
          _PROCESS_QUERY_LIMITED_INFORMATION, 0, target_pid
      )
      if not handle:
        return None
      try:
        ec = wintypes.DWORD(0)
        if (
            not k32.GetExitCodeProcess(handle, ctypes.byref(ec))
            or int(ec.value) != _STILL_ACTIVE
        ):
          return None
        c_ft = ctypes.c_uint64(0)
        e_ft = ctypes.c_uint64(0)
        k_ft = ctypes.c_uint64(0)
        u_ft = ctypes.c_uint64(0)
        if not k32.GetProcessTimes(
            handle,
            ctypes.byref(c_ft),
            ctypes.byref(e_ft),
            ctypes.byref(k_ft),
            ctypes.byref(u_ft),
        ):
          return None
        return int(c_ft.value)
      finally:
        k32.CloseHandle(handle)

    root_cft_opt = _get_live_creation_ft(pid_num)
    if root_cft_opt is None:
      return False, False
    root_cft: int = root_cft_opt if root_cft_opt is not None else 0

    children_by_ppid: dict[int, list[int]] = {}
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    invalid_h = ctypes.c_void_p(-1).value
    if not snap or snap == invalid_h:
      try:
        os.kill(pid_num, signal.SIGTERM)
        return True, False
      except OSError:
        return False, False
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
    tree_cfts: dict[int, int] = {pid_num: root_cft}
    idx = 0
    while idx < len(tree_pids):
      cur_p = tree_pids[idx]
      idx += 1
      parent_cft = tree_cfts[cur_p]
      for ch in children_by_ppid.get(cur_p, ()):
        if ch in tree_cfts:
          continue
        ch_cft = _get_live_creation_ft(ch)
        if ch_cft is not None and ch_cft >= parent_cft:
          tree_cfts[ch] = ch_cft
          tree_pids.append(ch)

    for target_pid in reversed(tree_pids):
      handle = k32.OpenProcess(
          _PROCESS_TERMINATE | _PROCESS_SYNCHRONIZE, 0, target_pid
      )
      if not handle:
        continue
      try:
        if k32.TerminateProcess(handle, 1):
          k32.WaitForSingleObject(handle, 3000)
      finally:
        k32.CloseHandle(handle)

    root_after = _get_live_creation_ft(pid_num)
    root_stopped = root_after is None or root_after != root_cft
    all_exited = True
    for tid, orig_cft in tree_cfts.items():
      cur_cft = _get_live_creation_ft(tid)
      if cur_cft is not None and cur_cft == orig_cft:
        all_exited = False
        break
    return root_stopped, bool(root_stopped and all_exited)
  except Exception:  # pylint: disable=broad-exception-caught
    try:
      os.kill(pid_num, signal.SIGTERM)
      return True, False
    except OSError:
      return False, False


def _pid_matches_job(
    pid_num: int, started_epoch_s: float, run_dir: str
) -> bool:
  """Verifies `pid_num` is alive and matches the recorded job start/cmdline."""
  chk = subprocess.run(
      ["tasklist", "/FI", f"PID eq {pid_num}", "/FO", "CSV", "/NH"],
      capture_output=True,
      text=True,
      check=False,
  )
  if chk.returncode != 0:
    return False
  image_name = ""
  matched_pid = False
  for row in csv.reader(io.StringIO(chk.stdout or "")):
    if len(row) >= 2 and row[1].strip().isdigit():
      if int(row[1].strip()) == pid_num:
        image_name = row[0].strip().lower()
        matched_pid = True
        break
  if not matched_pid:
    return False

  verified_start = False
  if os.name == "nt" and started_epoch_s > 0.0:
    try:
      win_dll_cls = getattr(ctypes, "WinDLL", None)
      if win_dll_cls is not None:
        k32 = win_dll_cls("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        ]
        k32.GetProcessTimes.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid_num)
        if handle:
          try:
            c_ft = ctypes.c_uint64(0)
            e_ft = ctypes.c_uint64(0)
            k_ft = ctypes.c_uint64(0)
            u_ft = ctypes.c_uint64(0)
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
              created_epoch = (c_ft.value / 10_000_000.0) - _FILETIME_EPOCH_DIFF
              verified_start = abs(created_epoch - started_epoch_s) <= 120.0
          finally:
            k32.CloseHandle(handle)
    except Exception:  # pylint: disable=broad-exception-caught
      return False
    if not verified_start:
      return False

  verified_cmdline = False
  if (
      os.name == "nt"
      and image_name in ("cmd.exe", "python.exe", "pythonw.exe")
      and run_dir
  ):
    try:
      ps = subprocess.run(
          [
              "powershell.exe",
              "-NoProfile",
              "-NonInteractive",
              "-Command",
              (
                  "(Get-CimInstance Win32_Process -Filter"
                  f" 'ProcessId={pid_num}' -ErrorAction"
                  " SilentlyContinue).CommandLine"
              ),
          ],
          capture_output=True,
          text=True,
          check=False,
          timeout=8,
      )
    except (OSError, subprocess.SubprocessError):
      return False
    cmdline = (ps.stdout or "").strip().lower()
    if not cmdline or run_dir.lower() not in cmdline:
      return False
    verified_cmdline = True

  # Fail closed unless at least one positive job-identity check succeeded.
  return verified_start or verified_cmdline


def main(cfg: dict[str, Any]) -> None:
  """Cancels a detached Windows CAE job PID tree via `taskkill /T /F /PID`."""
  pid_num = int(cfg.get("pid") or 0)
  run_dir = str(cfg.get("run_dir") or "")
  started_epoch_s = float(cfg.get("started_epoch_s") or 0.0)
  marker = str(cfg.get("marker") or "")
  raw_cleanup = cfg.get("cleanup_paths") or []
  cleanup_paths = (
      [str(p) for p in raw_cleanup if str(p or "").strip()]
      if isinstance(raw_cleanup, (list, tuple))
      else []
  )
  stopped = False
  tree_killed = False
  if pid_num > 0 and _pid_matches_job(pid_num, started_epoch_s, run_dir):
    tk = subprocess.run(
        ["taskkill", "/T", "/F", "/PID", str(pid_num)],
        capture_output=True,
        text=True,
        check=False,
    )
    if tk.returncode == 0:
      stopped = True
      tree_killed = True
    else:
      stopped, tree_killed = _terminate_win32_process_tree(pid_num)
  cleaned_paths: list[str] = []
  for path_to_clean in cleanup_paths:
    if os.path.isfile(path_to_clean):
      try:
        os.unlink(path_to_clean)
        cleaned_paths.append(path_to_clean)
      except OSError:
        pass
  print(
      marker + json.dumps({
          "pid": pid_num,
          "stopped": stopped,
          "process_tree_killed": tree_killed,
          "cleaned_paths": cleaned_paths,
      })
  )
