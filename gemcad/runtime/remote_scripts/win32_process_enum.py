"""Win32 Toolhelp32 + EnumWindows active process enumeration helper.

Executed on Windows hosts by `altium_adapter.py` (standalone or prepended into
`altium_windows_probe.py`). Uses pure stdlib `ctypes` with zero external shell
or `tasklist` subprocess overhead.
"""

# pylint: disable=broad-exception-caught

from __future__ import annotations

from collections.abc import Sequence
import ctypes
from ctypes import wintypes
import os
import sys
from typing import Any

__all__ = ("find_active_processes", "_find_active_processes")

os.environ["PYTHONUTF8"] = "1"
if hasattr(sys.stdout, "reconfigure"):
  sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
  sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _score_window_title(title: str) -> int:
  """Prefers CAD/ECAD document titles over floating dialogs when choosing MainWindowTitle."""
  text = str(title or "").strip()
  if not text:
    return 0
  low = text.lower()
  if any(
      ext in low
      for ext in (
          ".prjpcb",
          ".pcbdoc",
          ".schdoc",
          ".asc",
          ".ipt",
          ".iam",
          ".idw",
          ".dwg",
          ".f3d",
          ".catpart",
          ".catproduct",
      )
  ):
    return 2
  if any(
      app in low
      for app in ("altium", "ltspice", "inventor", "fusion", "autocad", "catia")
  ):
    return 1
  return 0


def _is_blocking_dialog_window(
    cls_name: str,
    title_str: str,
    owner_hwnd: Any,
    owner_enabled: bool = True,
) -> bool:
  """Returns True for `#32770` dialogs or modal popups disabling their owner."""
  if cls_name == "#32770":
    return True
  return bool(
      owner_hwnd
      and (not owner_enabled)
      and title_str
      and _score_window_title(title_str) == 0
  )


def find_active_processes(
    target_names: Sequence[str] = ("x2", "ltspice", "xviix64", "xviix86"),
) -> list[dict[str, Any]]:
  """Enumerates matching Win32 processes and their visible window titles."""
  out = []
  targets = {n.lower() for n in target_names}
  try:

    class _PROCESSENTRY32W(ctypes.Structure):  # pylint: disable=invalid-name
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
          ("szExeFile", ctypes.c_wchar * 260),
      ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
      return out
    try:
      entry = _PROCESSENTRY32W()
      entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)  # pylint: disable=invalid-name
      if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
        while True:
          exe_stem = os.path.splitext(entry.szExeFile)[0]
          if exe_stem.lower() in targets:
            out.append({
                "Id": int(entry.th32ProcessID),
                "ProcessName": exe_stem,
                "MainWindowTitle": "",
                "WindowTitles": [],
            })
          if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
            break
    finally:
      kernel32.CloseHandle(snap)

    if out:
      pid_map = {p["Id"]: p for p in out}
      try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_cb_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )
        user32.EnumWindows.argtypes = [enum_cb_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [
            wintypes.HWND,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.IsWindowEnabled.argtypes = [wintypes.HWND]
        user32.IsWindowEnabled.restype = wintypes.BOOL

        def _enum_cb(hwnd, lparam):
          del lparam
          pid = wintypes.DWORD(0)
          user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
          rec = pid_map.get(int(pid.value))
          if rec is not None and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            title_str = ""
            if n > 0:
              buf = ctypes.create_unicode_buffer(n + 1)
              user32.GetWindowTextW(hwnd, buf, n + 1)
              title_str = str(buf.value or "").strip()
            if title_str:
              titles_list = rec.setdefault("WindowTitles", [])
              if title_str not in titles_list:
                titles_list.append(title_str)
              cur_title = rec.get("MainWindowTitle") or ""
              if not cur_title or _score_window_title(
                  title_str
              ) > _score_window_title(cur_title):
                rec["MainWindowTitle"] = title_str
            cls_buf = ctypes.create_unicode_buffer(128)
            cls_len = user32.GetClassNameW(hwnd, cls_buf, 128)
            cls_name = str(cls_buf.value or "").strip() if cls_len > 0 else ""
            owner_hwnd = user32.GetWindow(hwnd, 4)  # GW_OWNER = 4
            owner_enabled = (
                bool(user32.IsWindowEnabled(owner_hwnd)) if owner_hwnd else True
            )
            if _is_blocking_dialog_window(
                cls_name, title_str, owner_hwnd, owner_enabled
            ):
              dlgs = rec.setdefault("BlockingDialogs", [])
              hwnd_int = int(hwnd or 0)
              if not any(d.get("hwnd") == hwnd_int for d in dlgs):
                dlgs.append({
                    "hwnd": hwnd_int,
                    "pid": int(pid.value),
                    "class_name": cls_name,
                    "title": title_str,
                })
          return True

        user32.EnumWindows(enum_cb_type(_enum_cb), 0)
      except Exception:
        pass
  except Exception:
    pass
  return out


_find_active_processes = find_active_processes
