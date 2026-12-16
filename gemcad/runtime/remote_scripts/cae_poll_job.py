"""Windows CAE async job status poll script (Uplink v2 Python fast path)."""

from __future__ import annotations

import csv
import ctypes
import glob
import io
import json
import os
import subprocess
import time
from typing import Any

_FILETIME_EPOCH_DIFF = 11644473600.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_STILL_ACTIVE = 259


def _sample_win32_process_tree_activity(pid_num: int) -> dict[str, Any]:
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
    for p in tree_pids:
      handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, p)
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


def _pid_is_running_job(
    pid_num: int, started_epoch_s: float, run_dir: str
) -> bool:
  """Checks exact CSV PID match and start-time/cmdline against PID recycling."""
  chk = subprocess.run(
      ["tasklist", "/FI", f"PID eq {pid_num}", "/FO", "CSV", "/NH"],
      capture_output=True,
      text=True,
      check=False,
  )
  if chk.returncode != 0:
    return False
  image_name = ""
  matched = False
  for row in csv.reader(io.StringIO(chk.stdout or "")):
    if len(row) >= 2 and row[1].strip().isdigit():
      if int(row[1].strip()) == pid_num:
        image_name = row[0].strip().lower()
        matched = True
        break
  if not matched:
    return False
  if os.name == "nt" and started_epoch_s > 0.0:
    verified_start = False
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
  return True


def main(cfg: dict[str, Any]) -> None:
  """Polls running state, exit code, log tails, and artifacts for a CAE job."""
  pid_num = int(cfg.get("pid") or 0)
  run_dir = str(cfg.get("run_dir") or "")
  out_log = str(cfg.get("out_log") or "")
  started_epoch_s = float(cfg.get("started_epoch_s") or 0.0)
  marker = str(cfg.get("marker") or "")

  running = (
      _pid_is_running_job(pid_num, started_epoch_s, run_dir)
      if pid_num > 0
      else False
  )

  def _tail(path: str, n: int) -> str:
    if not path or not os.path.isfile(path):
      return ""
    try:
      with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return "\n".join(fh.read().splitlines()[-n:])
    except OSError:
      return ""

  log_text = _tail(out_log, 200)
  stdout_tail = _tail(str(cfg.get("stdout_log") or ""), 120)
  stderr_tail = _tail(str(cfg.get("stderr_log") or ""), 80)

  exit_code: int | None = None
  ec_file = os.path.join(run_dir, "gemcad_exitcode.txt") if run_dir else ""
  if ec_file and os.path.isfile(ec_file):
    try:
      with open(ec_file, "r", encoding="utf-8", errors="replace") as ef:
        txt = ef.read().strip()
      if txt.lstrip("-").isdigit():
        exit_code = int(txt)
    except OSError:
      pass

  arts: list[str] = []
  if run_dir and os.path.isdir(run_dir):
    arts = sorted(
        os.path.join(run_dir, fn)
        for fn in os.listdir(run_dir)
        if os.path.isfile(os.path.join(run_dir, fn))
    )

  info_json_path = ""
  info_json_text = ""
  dat_path = ""
  dat_text = ""
  verified_output_path = ""
  verified_output_size_bytes = 0
  solver_key = str(cfg.get("solver_key") or "")
  if solver_key == "simcenter_floefd" and run_dir and os.path.isdir(run_dir):
    cands: list[tuple[float, str]] = []
    for p in glob.glob(
        os.path.join(run_dir, "**", "*.info.json"), recursive=True
    ):
      try:
        mt = os.path.getmtime(p)
        if started_epoch_s <= 0 or mt >= (started_epoch_s - 2.0):
          cands.append((mt, p))
      except OSError:
        continue
    if cands:
      cands.sort(reverse=True)
      info_json_path = cands[0][1]
      try:
        with open(info_json_path, "r", encoding="utf-8", errors="replace") as f:
          info_json_text = f.read()
      except OSError:
        pass
  elif solver_key == "simulia_abaqus" and out_log:
    dat_path = os.path.splitext(out_log)[0] + ".dat"
    dat_text = _tail(dat_path, 400)
  elif solver_key in ("revit", "navisworks"):
    if run_dir and os.path.isdir(run_dir):
      bim_res_path = os.path.join(run_dir, "gemcad_bim_export_result.json")
      if os.path.isfile(bim_res_path):
        info_json_path = bim_res_path
        try:
          with open(bim_res_path, "r", encoding="utf-8", errors="replace") as f:
            info_json_text = f.read()
        except OSError:
          pass
    expected_out = str(cfg.get("expected_output_path") or "").strip()
    output_dir = str(cfg.get("output_dir") or "").strip()
    export_fmt = str(cfg.get("export_format") or "").strip().lower()
    output_base_name = str(cfg.get("output_base_name") or "").strip()
    if not output_base_name and expected_out:
      output_base_name = os.path.splitext(os.path.basename(expected_out))[0]
    input_path_cfg = str(cfg.get("input_path") or "").strip()
    norm_input = (
        os.path.normcase(os.path.abspath(input_path_cfg))
        if input_path_cfg
        else ""
    )
    win_started_epoch_s = float(cfg.get("windows_started_epoch_s") or 0.0)
    elapsed_s = float(cfg.get("elapsed_s") or 0.0)
    if win_started_epoch_s > 0.0:
      min_mtime = win_started_epoch_s - 2.0
    elif elapsed_s > 0.0:
      # Use elapsed duration relative to the Windows host's own clock to avoid
      # Linux-vs-Windows clock skew.
      min_mtime = time.time() - elapsed_s - 2.0
    elif started_epoch_s > 0.0:
      min_mtime = started_epoch_s - 2.0
    else:
      min_mtime = 0.0

    def _is_valid_bim_out(cand: str) -> tuple[bool, float, int]:
      if not cand or not os.path.isfile(cand):
        return False, 0.0, 0
      if norm_input and os.path.normcase(os.path.abspath(cand)) == norm_input:
        return False, 0.0, 0
      try:
        mt = os.path.getmtime(cand)
        sz = int(os.path.getsize(cand))
      except OSError:
        return False, 0.0, 0
      if sz <= 0 or (min_mtime > 0.0 and mt < min_mtime):
        return False, 0.0, 0
      return True, mt, sz

    if expected_out:
      ok_exp, _, exp_sz = _is_valid_bim_out(expected_out)
      if ok_exp:
        verified_output_path = expected_out
        verified_output_size_bytes = exp_sz
    if (
        not verified_output_path
        and output_dir
        and export_fmt
        and os.path.isdir(output_dir)
    ):
      base_prefix = output_base_name.lower()
      out_cands: list[tuple[float, str, int]] = []
      for p in glob.glob(
          os.path.join(glob.escape(output_dir), f"*.{export_fmt}")
      ):
        if base_prefix and not os.path.basename(p).lower().startswith(
            base_prefix
        ):
          continue
        ok_c, mt, sz = _is_valid_bim_out(p)
        if ok_c:
          out_cands.append((mt, p, sz))
      if out_cands:
        out_cands.sort(reverse=True)
        verified_output_path = out_cands[0][1]
        verified_output_size_bytes = out_cands[0][2]

  log_total_bytes = 0
  log_mtime_epoch = 0.0
  seen_log_paths = set()
  for p_chk in (
      out_log,
      str(cfg.get("stdout_log") or ""),
      str(cfg.get("stderr_log") or ""),
      info_json_path,
      dat_path,
  ):
    if p_chk and os.path.isfile(p_chk):
      norm_p = os.path.normcase(os.path.abspath(p_chk))
      if norm_p in seen_log_paths:
        continue
      seen_log_paths.add(norm_p)
      try:
        st = os.stat(p_chk)
        log_total_bytes += int(st.st_size)
        if st.st_mtime > log_mtime_epoch:
          log_mtime_epoch = float(st.st_mtime)
      except OSError:
        pass

  proc_activity = (
      _sample_win32_process_tree_activity(pid_num)
      if running and pid_num > 0
      else {"available": False, "proc_tree_count": 0}
  )

  payload: dict[str, Any] = {
      "running": running,
      "pid": pid_num,
      "returncode": exit_code,
      "log_text": log_text,
      "stdout_tail": stdout_tail,
      "stderr_tail": stderr_tail,
      "info_json_path": info_json_path,
      "info_json_text": info_json_text,
      "dat_text": dat_text,
      "artifacts": arts,
      "process_activity": proc_activity,
      "log_total_bytes": int(log_total_bytes),
      "log_mtime_epoch": round(log_mtime_epoch, 3),
  }
  if solver_key in ("revit", "navisworks"):
    payload["verified_output_path"] = verified_output_path
    payload["verified_output_size_bytes"] = int(verified_output_size_bytes)
  print(marker + json.dumps(payload))
