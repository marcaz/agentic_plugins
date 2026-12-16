"""Windows Altium live-dispatcher atomic IPC command helper."""

from __future__ import annotations

import base64
import ctypes
import glob
import json
import os
import re
import shutil
import stat
import tempfile
import time
from typing import Any

_ALLOWED_ALTIUM_BACKUP_EXTS = frozenset(
    {".prjpcb", ".pcbdoc", ".schdoc", ".libpkg"}
)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _is_unc_or_device_path(raw_path: str) -> bool:
  """Returns True for UNC, mixed-slash network, or Win32/NT device paths."""
  norm = raw_path.strip().replace("/", "\\")
  low = norm.lower()
  return (
      norm.startswith("\\\\")
      or low.startswith("\\??\\")
      or low.startswith("\\device\\")
  )


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
  """Returns True for POSIX symlinks and Windows symlinks/NTFS junctions."""
  attrs = int(getattr(st, "st_file_attributes", 0) or 0)
  return (
      stat.S_ISLNK(st.st_mode)
      or bool(int(getattr(st, "st_reparse_tag", 0) or 0))
      or bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
  )


def _is_valid_altium_backup_source(raw_path: Any) -> bool:
  """Returns True only for local, non-symlink Altium project/board files."""
  if not isinstance(raw_path, str):
    return False
  path = raw_path.strip()
  if not path:
    return False
  # Reject UNC / mixed-slash network / extended device paths before lstat.
  if _is_unc_or_device_path(path):
    return False
  _, ext = os.path.splitext(path)
  if ext.lower() not in _ALLOWED_ALTIUM_BACKUP_EXTS:
    return False
  try:
    st = os.lstat(path)
  except OSError:
    return False
  if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
    return False
  real = os.path.realpath(path)
  if _is_unc_or_device_path(real):
    return False
  return True


def _validate_ancestors_no_reparse(path: str) -> None:
  """Rejects symlinks/reparse points on any existing ancestor of `path`."""
  abs_p = os.path.abspath(path)
  ancestors: list[str] = []
  cur = os.path.dirname(abs_p)
  while cur and cur != os.path.dirname(cur):
    ancestors.append(cur)
    cur = os.path.dirname(cur)
  for anc in reversed(ancestors):
    try:
      ast_st = os.lstat(anc)
    except FileNotFoundError:
      break
    if _is_reparse_or_symlink(ast_st) or not stat.S_ISDIR(ast_st.st_mode):
      raise PermissionError(
          f"Refusing symlink/non-directory ancestor path: {anc!r}"
      )


def _assert_safe_target_file(path: str) -> None:
  """Raises `PermissionError` if `path` exists as a symlink/reparse/non-file."""
  try:
    st = os.lstat(path)
  except FileNotFoundError:
    return
  if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
    raise PermissionError(
        f"Refusing symlink/reparse/non-regular file: {path!r}"
    )


def _atomic_write_bytes(target_path: str, data: bytes) -> None:
  """Atomically replaces `target_path` via temp file + `os.replace`."""
  _assert_safe_target_file(target_path)
  parent = os.path.dirname(os.path.abspath(target_path))
  fd, tmp_path = tempfile.mkstemp(prefix=".gemcad_tmp_", dir=parent)
  try:
    try:
      if os.name != "nt":
        os.fchmod(fd, 0o600)
      with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    except BaseException:
      try:
        os.close(fd)
      except OSError:
        pass
      raise
    _assert_safe_target_file(target_path)
    os.replace(tmp_path, target_path)
  except BaseException:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def _enforce_windows_private_dir_acl(path: str) -> None:
  """Verifies exact owner SID and atomically sets owner-only DACL via Win32."""
  win_dll = getattr(ctypes, "WinDLL", None)
  if win_dll is None:
    raise PermissionError("Win32 ctypes.WinDLL unavailable on Windows.")
  k32 = win_dll("kernel32", use_last_error=True)
  adv = win_dll("advapi32", use_last_error=True)
  c_void_p = ctypes.c_void_p
  c_uint32 = ctypes.c_uint32
  c_int = ctypes.c_int

  k32.GetCurrentProcess.argtypes = []
  k32.GetCurrentProcess.restype = c_void_p
  k32.CloseHandle.argtypes = [c_void_p]
  k32.CloseHandle.restype = c_int
  k32.LocalFree.argtypes = [c_void_p]
  k32.LocalFree.restype = c_void_p

  adv.OpenProcessToken.argtypes = [c_void_p, c_uint32, ctypes.POINTER(c_void_p)]
  adv.OpenProcessToken.restype = c_int
  adv.GetTokenInformation.argtypes = [
      c_void_p,
      c_uint32,
      c_void_p,
      c_uint32,
      ctypes.POINTER(c_uint32),
  ]
  adv.GetTokenInformation.restype = c_int
  adv.EqualSid.argtypes = [c_void_p, c_void_p]
  adv.EqualSid.restype = c_int
  adv.ConvertSidToStringSidW.argtypes = [c_void_p, ctypes.POINTER(c_void_p)]
  adv.ConvertSidToStringSidW.restype = c_int
  adv.GetNamedSecurityInfoW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      c_uint32,
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
  ]
  adv.GetNamedSecurityInfoW.restype = c_uint32
  adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_uint32),
  ]
  adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = c_int
  adv.GetSecurityDescriptorDacl.argtypes = [
      c_void_p,
      ctypes.POINTER(c_int),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_int),
  ]
  adv.GetSecurityDescriptorDacl.restype = c_int
  adv.SetNamedSecurityInfoW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      c_uint32,
      c_void_p,
      c_void_p,
      c_void_p,
      c_void_p,
  ]
  adv.SetNamedSecurityInfoW.restype = c_uint32

  token = c_void_p(0)
  if not adv.OpenProcessToken(
      k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
  ):
    raise PermissionError("Failed to open current Windows process token.")
  owner_sd = c_void_p(0)
  sddl_sd = c_void_p(0)
  sid_wptr = c_void_p(0)
  try:
    needed = c_uint32(0)
    adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
    if not needed.value:
      raise PermissionError("Failed to query current Windows user SID.")
    buf = ctypes.create_string_buffer(needed.value)
    if not adv.GetTokenInformation(
        token, 1, buf, needed.value, ctypes.byref(needed)
    ):
      raise PermissionError("Failed to read current Windows user SID.")
    cur_sid = c_void_p.from_buffer(buf)

    owner_sid = c_void_p(0)
    rc = adv.GetNamedSecurityInfoW(
        path,
        1,  # SE_FILE_OBJECT
        0x00000001,  # OWNER_SECURITY_INFORMATION
        ctypes.byref(owner_sid),
        None,
        None,
        None,
        ctypes.byref(owner_sd),
    )
    if rc != 0 or not owner_sid.value or not adv.EqualSid(owner_sid, cur_sid):
      raise PermissionError(
          f"Directory {path!r} is not owned by the current Windows user."
      )

    if (
        not adv.ConvertSidToStringSidW(cur_sid, ctypes.byref(sid_wptr))
        or not sid_wptr.value
    ):
      raise PermissionError("Failed to format current Windows user SID.")
    sid_str = ctypes.wstring_at(sid_wptr.value)
    sddl = f"D:P(A;OICI;FA;;;{sid_str})"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sddl_sd), None
    ):
      raise PermissionError("Failed to build private SDDL security descriptor.")
    dacl_present = c_int(0)
    dacl_defaulted = c_int(0)
    dacl_ptr = c_void_p(0)
    if (
        not adv.GetSecurityDescriptorDacl(
            sddl_sd,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl_ptr),
            ctypes.byref(dacl_defaulted),
        )
        or not dacl_present.value
    ):
      raise PermissionError("Failed to extract DACL from private SDDL.")
    # Atomic protected DACL replacement (disables inheritance, removes all
    # non-owner ACEs, grants owner-only FullControl in a single Win32 call).
    rc_set = adv.SetNamedSecurityInfoW(
        path,
        1,  # SE_FILE_OBJECT
        0x00000004 | 0x80000000,  # DACL | PROTECTED_DACL_SECURITY_INFORMATION
        None,
        None,
        dacl_ptr,
        None,
    )
    if rc_set != 0:
      raise PermissionError(
          f"SetNamedSecurityInfoW failed on {path!r} (rc={rc_set})."
      )
  finally:
    if sid_wptr.value:
      k32.LocalFree(sid_wptr)
    if sddl_sd.value:
      k32.LocalFree(sddl_sd)
    if owner_sd.value:
      k32.LocalFree(owner_sd)
    if token.value:
      k32.CloseHandle(token)


def _mkdir_private(path: str) -> None:
  """Creates or validates a user-private directory (0o700 / atomic NTFS ACL)."""
  if _is_unc_or_device_path(path):
    raise PermissionError(f"Refusing UNC/device directory path: {path!r}")
  _validate_ancestors_no_reparse(path)
  try:
    pre_st = os.lstat(path)
    if _is_reparse_or_symlink(pre_st) or not stat.S_ISDIR(pre_st.st_mode):
      raise PermissionError(f"Refusing symlink/non-directory path: {path!r}")
  except FileNotFoundError:
    os.makedirs(path, mode=0o700, exist_ok=True)
  _validate_ancestors_no_reparse(path)
  st = os.lstat(path)
  if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
    raise PermissionError(f"Refusing symlink/non-directory path: {path!r}")
  if os.name == "nt":
    _enforce_windows_private_dir_acl(path)
  else:
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
      raise PermissionError(
          f"Directory {path!r} owned by uid {st.st_uid}, expected"
          f" {os.getuid()}."
      )
    os.chmod(path, 0o700)


def _validate_req_id(raw_id: Any) -> str:
  req_id = str(raw_id or "").strip()
  if not _SAFE_REQ_ID_RE.fullmatch(req_id):
    raise ValueError(f"Invalid req_id for Altium IPC: {raw_id!r}")
  return req_id


def main(cfg: dict[str, Any]) -> None:
  """Sends an atomic `.ini` request to Altium Dispatcher and awaits JSON."""
  ipc_dir = str(cfg["ipc_dir"])
  req_id = _validate_req_id(cfg["req_id"])
  act = str(cfg["act"])
  do_backup = bool(cfg["do_backup"])
  backup_root = str(cfg["backup_root"])
  allow_backup_fallback = bool(cfg["allow_backup_fallback"])
  wait_s = float(cfg["wait_s"])
  ini_b64 = str(cfg["ini_b64"])

  _mkdir_private(ipc_dir)
  hb_path = os.path.join(ipc_dir, "heartbeat.json")

  def _read_hb() -> tuple[dict[str, Any], float | None]:
    try:
      hst = os.lstat(hb_path)
    except OSError:
      return {}, None
    if _is_reparse_or_symlink(hst) or not stat.S_ISREG(hst.st_mode):
      return {}, None
    age = round(max(0.0, time.time() - hst.st_mtime), 2)
    try:
      with open(hb_path, "r", encoding="utf-8", errors="replace") as hf:
        obj = json.loads(hf.read())
    except Exception:  # pylint: disable=broad-exception-caught
      obj = {}
    return obj, age

  hb, hb_age_s = _read_hb()
  existing_reqs = sorted(
      os.path.basename(p)
      for p in glob.glob(os.path.join(ipc_dir, "request.*.ini"))
      if os.path.basename(p) != f"request.{req_id}.ini"
  )
  if hb_age_s is None or hb_age_s > 60.0:
    print(
        json.dumps({
            "status": "dispatcher_timeout",
            "backup_dir": "",
            "heartbeat_age_s": hb_age_s,
            "heartbeat": hb,
            "fast_failed": True,
        })
    )
    return
  if act != "stop_dispatcher" and existing_reqs and hb_age_s <= 15.0:
    print(
        json.dumps({
            "status": "dispatcher_busy",
            "heartbeat_age_s": hb_age_s,
            "in_flight_requests": existing_reqs,
            "heartbeat": hb,
        })
    )
    return

  backup_dir = ""
  if do_backup:
    src_files = [
        p
        for p in (hb.get("focused_project", ""), hb.get("active_board", ""))
        if _is_valid_altium_backup_source(p)
    ]
    if src_files:
      backup_dir = os.path.join(backup_root, f"backup_{req_id}")
      try:
        _mkdir_private(backup_root)
        _mkdir_private(backup_dir)
      except OSError:
        if not allow_backup_fallback:
          raise
        la = os.environ.get("LOCALAPPDATA", "").strip()
        up = os.environ.get("USERPROFILE", "").strip()
        if la:
          fb_base = os.path.join(la, "GemCAD", "altium_backups")
        elif up:
          fb_base = os.path.join(
              up, "AppData", "Local", "GemCAD", "altium_backups"
          )
        else:
          fb_base = os.path.join(
              tempfile.gettempdir(), "GemCAD", "altium_backups"
          )
        _mkdir_private(fb_base)
        backup_dir = os.path.join(fb_base, f"backup_{req_id}")
        _mkdir_private(backup_dir)
      for sf in src_files:
        shutil.copy2(sf, os.path.join(backup_dir, os.path.basename(sf)))

  fin_req = os.path.join(ipc_dir, f"request.{req_id}.ini")
  resp_path = os.path.join(ipc_dir, f"response.{req_id}.json")
  _atomic_write_bytes(fin_req, base64.b64decode(ini_b64))

  deadline = time.monotonic() + wait_s
  resp_obj = None
  while time.monotonic() < deadline:
    try:
      rst = os.lstat(resp_path)
    except OSError:
      rst = None
    if (
        rst is not None
        and not _is_reparse_or_symlink(rst)
        and stat.S_ISREG(rst.st_mode)
    ):
      try:
        with open(resp_path, "r", encoding="utf-8", errors="replace") as jf:
          resp_obj = json.loads(jf.read())
        try:
          os.remove(resp_path)
        except OSError:
          pass
        break
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    time.sleep(0.1)

  if resp_obj is None:
    if act == "stop_dispatcher":
      try:
        _atomic_write_bytes(os.path.join(ipc_dir, "stop.flag"), b"stop\n")
      except OSError:
        pass
    try:
      if os.path.isfile(fin_req):
        os.remove(fin_req)
    except OSError:
      pass
    hb_end, hb_end_age = _read_hb()
    if hb_end_age is not None and hb_end_age <= 15.0:
      print(
          json.dumps({
              "status": "dispatcher_busy",
              "backup_dir": backup_dir,
              "heartbeat_age_s": hb_end_age,
              "in_flight_requests": existing_reqs,
              "heartbeat": hb_end,
          })
      )
    else:
      print(
          json.dumps({
              "status": "dispatcher_timeout",
              "backup_dir": backup_dir,
              "heartbeat_age_s": hb_end_age,
              "heartbeat": hb_end,
          })
      )
  else:
    print(
        json.dumps(
            {"status": "ok", "backup_dir": backup_dir, "response": resp_obj}
        )
    )
