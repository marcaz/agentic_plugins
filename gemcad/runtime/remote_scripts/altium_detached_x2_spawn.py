"""Detached Windows Altium X2.EXE process launcher and PID handle.

Prepended into `altium_adapter.py`'s remote runner (after
`win32_process_enum.py`) so async `job_id` handoffs keep `X2.EXE` alive after
the remote runner exits and closes a parent Windows OpenSSH job object.
"""

# pylint: disable=broad-exception-caught

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import ctypes
from ctypes import wintypes
import glob
import importlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

__all__ = (
    "AltiumLicenseUnreachableError",
    "DetachedPidHandle",
    "_DetachedPidHandle",
    "check_altium_license_preflight",
    "_check_altium_license_preflight",
    "spawn_altium_x2",
    "_spawn_altium_x2",
)

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_CIM_CREATE_PROCESS_PS = (
    "try { "
    "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
    "-Arguments @{CommandLine=$env:GEMCAD_X2_CMD; "
    "CurrentDirectory=$env:GEMCAD_X2_WD} -ErrorAction Stop; "
    "if (-not $r -or $r.ReturnValue -ne 0) { exit 1 } "
    "} catch { exit 1 }"
)


def _is_unc_or_device_path(raw_path: str) -> bool:
  """Returns True for UNC, mixed-slash network, or Win32/NT device paths."""
  norm = raw_path.strip().replace("/", "\\")
  low = norm.lower()
  return (
      norm.startswith("\\\\")
      or low.startswith("\\??\\")
      or low.startswith("\\device\\")
  )


def _validate_safe_launch_path(raw_path: str, label: str) -> str:
  """Rejects UNC/device paths, control chars, and embedded double quotes."""
  val = str(raw_path or "").strip()
  if not val:
    raise PermissionError(f"Empty {label} path.")
  if _is_unc_or_device_path(val):
    raise PermissionError(f"Refusing UNC/device {label} path: {val!r}")
  if '"' in val or any(ord(ch) < 32 for ch in val):
    raise PermissionError(
        f"Refusing control characters or quotes in {label} path: {val!r}"
    )
  return val


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
  """Returns True for POSIX symlinks and Windows symlinks/NTFS junctions."""
  attrs = int(getattr(st, "st_file_attributes", 0) or 0)
  return (
      stat.S_ISLNK(st.st_mode)
      or bool(int(getattr(st, "st_reparse_tag", 0) or 0))
      or bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
  )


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
  """Atomically replaces `target_path` via temp file (`0o600`) + `os.replace`."""
  _assert_safe_target_file(target_path)
  parent = os.path.dirname(os.path.abspath(target_path))
  fd, tmp_path = tempfile.mkstemp(prefix=".gemcad_x2_", dir=parent)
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
        1,
        0x00000001,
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
    rc_set = adv.SetNamedSecurityInfoW(
        path,
        1,
        0x00000004 | 0x80000000,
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
  """Creates or hardens a user-private directory (0o700 / owner-only ACL)."""
  _validate_safe_launch_path(path, "sandbox")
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
      raise PermissionError(f"Directory {path!r} is not owned by current user.")
    os.chmod(path, 0o700)


class DetachedPidHandle:
  """Minimal `Popen`-compatible handle wrapping a detached `X2.EXE` PID."""

  def __init__(self, pid: int, exe_path: str) -> None:
    self.pid = int(pid)
    self._exe = str(exe_path or "X2.EXE")
    self.returncode: int | None = None
    self._kernel32: Any = None
    self._h_proc: Any = None
    if os.name == "nt":
      self._ensure_win32_handle()

  def _ensure_win32_handle(self) -> Any:
    """Opens and caches a limited-query Win32 handle for `self.pid`."""
    if self._h_proc:
      return self._h_proc
    try:
      win_dll = getattr(ctypes, "WinDLL", None)
      if win_dll is None:
        return None
      k32 = win_dll("kernel32", use_last_error=True)
      k32.OpenProcess.argtypes = [
          wintypes.DWORD,
          wintypes.BOOL,
          wintypes.DWORD,
      ]
      k32.OpenProcess.restype = wintypes.HANDLE
      k32.GetExitCodeProcess.argtypes = [
          wintypes.HANDLE,
          ctypes.POINTER(wintypes.DWORD),
      ]
      k32.GetExitCodeProcess.restype = wintypes.BOOL
      k32.CloseHandle.argtypes = [wintypes.HANDLE]
      k32.CloseHandle.restype = wintypes.BOOL
      h_proc = k32.OpenProcess(0x1000, False, self.pid)
      if h_proc:
        self._kernel32 = k32
        self._h_proc = h_proc
    except Exception:
      pass
    return self._h_proc

  def close(self) -> None:
    """Closes the retained Win32 process handle if open."""
    h_proc = self._h_proc
    k32 = self._kernel32
    self._h_proc = None
    if h_proc and k32 is not None:
      try:
        k32.CloseHandle(h_proc)
      except Exception:
        pass

  def __del__(self) -> None:
    self.close()

  def _is_active_x2_pid(self) -> bool | None:
    """Checks whether `self.pid` currently maps to an active `X2.EXE`."""
    find_procs = globals().get("_find_active_processes")
    if not callable(find_procs):
      return None
    active = {
        int(p["Id"])
        for p in find_procs(("x2",))
        if str(p.get("ProcessName") or "").lower() == "x2"
    }
    return self.pid in active

  def poll(self) -> int | None:
    """Returns exit code when exited, or None while still running."""
    if self.returncode is not None:
      return self.returncode
    if os.name == "nt":
      h_proc = self._ensure_win32_handle()
      if h_proc and self._kernel32 is not None:
        try:
          code = wintypes.DWORD(0)
          if self._kernel32.GetExitCodeProcess(h_proc, ctypes.byref(code)):
            if int(code.value) == 259:
              return None
            self.returncode = int(code.value)
            self.close()
            return self.returncode
        except Exception:
          pass
      if self._is_active_x2_pid():
        return None
      self.close()
      self.returncode = 0
      return 0
    try:
      os.kill(self.pid, 0)
      return None
    except OSError:
      self.returncode = 0
      return 0

  def wait(self, timeout: float | None = None) -> int:
    """Waits until process exits or raises `subprocess.TimeoutExpired`."""
    end_t = (time.monotonic() + float(timeout)) if timeout is not None else None
    while True:
      rc = self.poll()
      if rc is not None:
        return rc
      if end_t is not None and time.monotonic() >= end_t:
        raise subprocess.TimeoutExpired([self._exe], timeout or 0.0)
      time.sleep(0.1)

  def _stop(self, force: bool = False) -> None:
    """Terminates the exact detached `X2.EXE` PID tree if still alive."""
    if self.poll() is not None:
      return
    if os.name == "nt":
      is_x2 = self._is_active_x2_pid()
      if is_x2 is not None and not is_x2:
        return
      run_fn = getattr(subprocess, "run", None)
      if run_fn is not None:
        try:
          run_fn(
              ["taskkill", "/PID", str(self.pid), "/T", "/F"],
              check=False,
              stdout=getattr(subprocess, "DEVNULL", None),
              stderr=getattr(subprocess, "DEVNULL", None),
              timeout=5.0,
              creationflags=0x08000000,
          )
        except Exception:
          pass
      return
    try:
      sig = (
          getattr(signal, "SIGKILL", signal.SIGTERM)
          if force
          else signal.SIGTERM
      )
      os.kill(self.pid, sig)
    except OSError:
      pass

  def terminate(self) -> None:
    """Requests process tree termination."""
    self._stop(force=False)

  def kill(self) -> None:
    """Force-terminates the process tree."""
    self._stop(force=True)


def _read_pid_file(pid_path: str, wait_s: float = 4.0) -> int | None:
  """Polls `pid_path` until a positive integer PID is written or timeout."""
  deadline = time.monotonic() + max(0.2, float(wait_s))
  while True:
    try:
      st = os.lstat(pid_path)
    except FileNotFoundError:
      st = None
    except OSError:
      st = None
    if st is not None:
      if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(
            f"Refusing symlink/reparse/non-regular PID file: {pid_path!r}"
        )
      try:
        with open(pid_path, "r", encoding="utf-8", errors="replace") as pf:
          raw = pf.read().strip()
        if raw and raw.isdigit() and int(raw) > 0:
          return int(raw)
      except OSError:
        pass
    if time.monotonic() >= deadline:
      return None
    time.sleep(0.1)


_ALTIUM_LICENSE_ENV_VARS = ("ALTIUM_LICENSE_SERVER", "AD_LICENSE_SERVER")


class AltiumLicenseUnreachableError(RuntimeError):
  """Raised when an explicit Altium Private License Server is unreachable."""

  def __init__(self, payload: dict[str, Any]) -> None:
    self.payload = dict(payload)
    super().__init__(str(payload.get("error") or "license_unreachable"))


def _resolve_altium_preflight_api() -> tuple[Any, Any] | None:
  """Resolves `parse_license_spec` and `check_license_endpoints_reachable`."""
  parse_fn = globals().get("parse_license_spec")
  check_fn = globals().get("check_license_endpoints_reachable")
  if callable(parse_fn) and callable(check_fn):
    return parse_fn, check_fn
  try:
    mod = importlib.import_module("license_preflight")
  except ImportError:
    return None
  parse_fn = getattr(mod, "parse_license_spec", None)
  check_fn = getattr(mod, "check_license_endpoints_reachable", None)
  if callable(parse_fn) and callable(check_fn):
    return parse_fn, check_fn
  return None


def _env_get_ci(env: Mapping[str, str], key: str, default: str = "") -> str:
  """Case-insensitive environment lookup for Windows `dict(os.environ)` maps."""
  direct = env.get(key)
  if direct is not None:
    return str(direct).strip() or default
  target = key.lower()
  for k, v in env.items():
    if str(k).lower() == target and v is not None:
      val = str(v).strip()
      if val:
        return val
  return default


def _discover_altium_alf_files(
    x2_exe: str = "", env: Mapping[str, str] | None = None
) -> list[str]:
  """Discovers local standalone Altium `.alf` license files."""
  eff_env = env if env is not None else os.environ
  patterns: list[str] = []
  if os.name == "nt":
    prog_data = _env_get_ci(eff_env, "ProgramData", r"C:\ProgramData")
    prog_files = _env_get_ci(eff_env, "ProgramFiles", r"C:\Program Files")
    prog_files_x86 = _env_get_ci(
        eff_env, "ProgramFiles(x86)", r"C:\Program Files (x86)"
    )
    if prog_data:
      esc_pd = glob.escape(prog_data)
      patterns.append(os.path.join(esc_pd, "Altium", "*.alf"))
      patterns.append(os.path.join(esc_pd, "Altium", "*", "*.alf"))
    if prog_files:
      esc_pf = glob.escape(prog_files)
      patterns.append(os.path.join(esc_pf, "Altium", "*", "*.alf"))
    if prog_files_x86:
      esc_pf86 = glob.escape(prog_files_x86)
      patterns.append(os.path.join(esc_pf86, "Altium", "*", "*.alf"))
  if x2_exe:
    x2_dir = os.path.dirname(x2_exe)
    if x2_dir and os.path.isdir(x2_dir):
      patterns.append(os.path.join(glob.escape(x2_dir), "*.alf"))
  hits: list[str] = []
  for pat in patterns:
    try:
      for cand in glob.glob(pat):
        if os.path.isfile(cand):
          hits.append(cand)
    except OSError:
      continue
  return sorted(set(hits))[:20]


def check_altium_license_preflight(
    child_env: Mapping[str, str] | None = None,
    *,
    x2_exe: str = "",
    has_live_session: bool = False,
    alf_paths: Sequence[str] | None = None,
    allow_in_tests: bool = False,
    force_refresh: bool = False,
    probe_fn: Any = None,
) -> dict[str, Any]:
  """Runs selective fail-open <1.5s TCP preflight for Altium Private Server.

  Strictly fails open in 0ms for:
    - Live `X2.EXE` sessions (`has_live_session=True`).
    - Altium 365 cloud / On-Demand (neither `ALTIUM_LICENSE_SERVER` nor
      `AD_LICENSE_SERVER` set; never injects default endpoints).
    - Standalone `.alf` license files present on disk or in license env vars.
    - `GEMCAD_SKIP_LICENSE_PREFLIGHT=1` and `TEST_TMPDIR` unit tests.

  Args:
    child_env: Child environment mapping inspected for PLS variables.
    x2_exe: Optional path to `X2.EXE` whose parent directory is checked for
      `.alf` files.
    has_live_session: True when an active `X2.EXE` session already holds a seat.
    alf_paths: Optional explicit list of candidate `.alf` license file paths.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    force_refresh: Bypass TTL cache and run fresh probes.
    probe_fn: Optional injectable `(host, port, timeout_s) -> bool` probe.

  Returns:
    Structured `license_preflight` result dictionary (`status`, `ok`,
    `reachable`, and on failure `error_code="license_unreachable"`).
  """
  api = _resolve_altium_preflight_api()
  if api is None:
    return {
        "status": "skipped",
        "ok": True,
        "reachable": True,
        "suite": "altium",
        "skipped_reason": "preflight_helper_unavailable",
        "checked_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    }
  parse_fn, check_fn = api

  eff_env: dict[str, str] = dict(child_env or {})
  for inherited_k in (
      "TEST_TMPDIR",
      "GEMCAD_SKIP_LICENSE_PREFLIGHT",
      "GEMCAD_FORCE_LICENSE_PREFLIGHT",
  ):
    if inherited_k not in eff_env and inherited_k in os.environ:
      eff_env[inherited_k] = os.environ[inherited_k]

  if has_live_session:
    return check_fn(
        (),
        suite="altium",
        timeout_s=1.5,
        force_refresh=force_refresh,
        allow_in_tests=allow_in_tests,
        has_live_session=True,
        env=eff_env,
        probe_fn=probe_fn,
    )

  raw_specs = [
      str(eff_env.get(var_name) or "").strip()
      for var_name in _ALTIUM_LICENSE_ENV_VARS
      if str(eff_env.get(var_name) or "").strip()
  ]
  if not raw_specs:
    return check_fn(
        (),
        suite="altium",
        timeout_s=1.5,
        force_refresh=force_refresh,
        allow_in_tests=allow_in_tests,
        has_live_session=False,
        env=eff_env,
        probe_fn=probe_fn,
    )

  if alf_paths is not None:
    has_alf = any(bool(p) and os.path.isfile(p) for p in alf_paths)
  else:
    has_alf = bool(_discover_altium_alf_files(x2_exe=x2_exe, env=eff_env))

  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  for raw in raw_specs:
    parsed = parse_fn(
        raw,
        default_port=27000,
        is_windows=(os.name == "nt"),
        read_files=True,
    )
    if getattr(parsed, "has_nodelocked_or_local_file", False):
      has_alf = True
    for host, port in getattr(parsed, "endpoints", ()):
      key = (str(host).lower(), int(port))
      if key not in seen:
        seen.add(key)
        endpoints.append((str(host), int(port)))

  return check_fn(
      endpoints,
      suite="altium",
      timeout_s=1.5,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      has_live_session=False,
      has_nodelocked_or_local_file=has_alf,
      env=eff_env,
      probe_fn=probe_fn,
  )


def spawn_altium_x2(
    x2_exe: str,
    script_arg: str,
    sb_dir: str,
    stdout_log: str,
    stderr_log: str,
    child_env: dict[str, str],
    allow_async_detach: bool = True,
    pid_wait_s: float = 4.0,
    has_live_session: bool | None = None,
) -> tuple[Any, str, bool]:
  """Spawns Altium `X2.EXE` detached from parent job objects when possible."""
  if has_live_session is None:
    eff_live = False
    find_procs = globals().get("_find_active_processes")
    if callable(find_procs):
      try:
        eff_live = any(
            str(p.get("ProcessName") or "").lower() == "x2"
            for p in find_procs(("x2",)) or ()
        )
      except Exception:
        eff_live = False
  else:
    eff_live = bool(has_live_session)
  preflight = check_altium_license_preflight(
      child_env,
      x2_exe=x2_exe,
      has_live_session=eff_live,
  )
  if not preflight.get("ok", True):
    raise AltiumLicenseUnreachableError(preflight)

  devnull = getattr(subprocess, "DEVNULL", None)
  if os.name != "nt":
    with open(stdout_log, "wb") as xo, open(stderr_log, "wb") as xe:
      proc = subprocess.Popen(
          [x2_exe, script_arg],
          stdin=devnull,
          stdout=xo,
          stderr=xe,
          env=child_env,
          close_fds=True,
          start_new_session=True,
      )
    return proc, "posix_new_session", False

  c_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
  c_det = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
  c_brk = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
  breakaway_denied = False
  try:
    with open(stdout_log, "wb") as xo, open(stderr_log, "wb") as xe:
      proc = subprocess.Popen(
          [x2_exe, script_arg],
          stdin=devnull,
          stdout=xo,
          stderr=xe,
          env=child_env,
          close_fds=True,
          creationflags=c_grp | c_det | c_brk,
      )
    return proc, "breakaway_popen", False
  except OSError as exc:
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 5:
      breakaway_denied = True
    else:
      raise

  run_fn = getattr(subprocess, "run", None)
  if allow_async_detach and run_fn is not None:
    safe_sb = _validate_safe_launch_path(sb_dir, "sandbox")
    _mkdir_private(safe_sb)
    launch_json = os.path.join(safe_sb, "gemcad_x2_launch.json")
    launch_py = os.path.join(safe_sb, "gemcad_x2_launch.py")
    pid_file = os.path.join(safe_sb, "gemcad_x2_pid.txt")
    _assert_safe_target_file(pid_file)
    try:
      os.unlink(pid_file)
    except FileNotFoundError:
      pass
    except OSError:
      pass
    launch_payload = json.dumps({
        "x2": x2_exe,
        "script_arg": script_arg,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "pid_file": pid_file,
        "env": dict(child_env),
    }).encode("utf-8")
    _atomic_write_bytes(launch_json, launch_payload)
    launcher_src = (
        "import json, os, subprocess, tempfile\n"
        f"with open({launch_json!r}, 'r', encoding='utf-8') as _jf:\n"
        "  _cfg = json.load(_jf)\n"
        "_env = dict(os.environ)\n"
        "_env.update(_cfg.get('env') or {})\n"
        "_env['PYTHONUTF8'] = '1'\n"
        "with open(_cfg['stdout_log'], 'wb') as _xo,"
        " open(_cfg['stderr_log'], 'wb') as _xe:\n"
        "  _p = subprocess.Popen(\n"
        "      [_cfg['x2'], _cfg['script_arg']],\n"
        "      stdin=subprocess.DEVNULL, stdout=_xo, stderr=_xe,\n"
        "      env=_env, close_fds=True, creationflags=0x00000208)\n"
        "_fd, _tmp = tempfile.mkstemp("
        "prefix='.gemcad_pid_', dir=os.path.dirname(_cfg['pid_file']))\n"
        "with os.fdopen(_fd, 'w', encoding='utf-8') as _pf:\n"
        "  _pf.write(str(int(_p.pid)))\n"
        "os.replace(_tmp, _cfg['pid_file'])\n"
    )
    _atomic_write_bytes(launch_py, launcher_src.encode("utf-8"))
    py_exe = sys.executable or "python"
    pyw_cand = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
    py_launch = _validate_safe_launch_path(
        pyw_cand if os.path.isfile(pyw_cand) else py_exe, "python"
    )
    _validate_safe_launch_path(launch_py, "launcher")
    list2cmd = getattr(subprocess, "list2cmdline", None)
    tr_cmd = (
        list2cmd([py_launch, launch_py])
        if callable(list2cmd)
        else f'"{py_launch}" "{launch_py}"'
    )

    task_name = (
        f"GemCadAltium_{os.getpid()}_{int(time.time() * 1000) % 1000000}"
    )
    created_task = False
    try:
      cr = run_fn(
          [
              "schtasks",
              "/Create",
              "/TN",
              task_name,
              "/TR",
              tr_cmd,
              "/SC",
              "ONCE",
              "/ST",
              "00:00",
              "/IT",
              "/F",
          ],
          check=False,
          stdout=devnull,
          stderr=devnull,
          timeout=10.0,
          creationflags=0x08000000,
      )
      if getattr(cr, "returncode", -1) == 0:
        created_task = True
        rr = run_fn(
            ["schtasks", "/Run", "/TN", task_name],
            check=False,
            stdout=devnull,
            stderr=devnull,
            timeout=10.0,
            creationflags=0x08000000,
        )
        if getattr(rr, "returncode", -1) == 0:
          lpid = _read_pid_file(pid_file, wait_s=pid_wait_s)
          if lpid is not None:
            return DetachedPidHandle(lpid, x2_exe), "schtasks_it", True
        run_fn(
            ["schtasks", "/End", "/TN", task_name],
            check=False,
            stdout=devnull,
            stderr=devnull,
            timeout=5.0,
            creationflags=0x08000000,
        )
        lpid = _read_pid_file(pid_file, wait_s=min(0.2, pid_wait_s))
        if lpid is not None:
          return DetachedPidHandle(lpid, x2_exe), "schtasks_it", True
    except PermissionError:
      raise
    except Exception:
      pass
    finally:
      if created_task:
        try:
          run_fn(
              ["schtasks", "/Delete", "/TN", task_name, "/F"],
              check=False,
              stdout=devnull,
              stderr=devnull,
              timeout=5.0,
              creationflags=0x08000000,
          )
        except Exception:
          pass

    try:
      enc_ps = base64.b64encode(
          _CIM_CREATE_PROCESS_PS.encode("utf-16-le")
      ).decode("ascii")
      ps_env = dict(os.environ)
      ps_env["GEMCAD_X2_CMD"] = tr_cmd
      ps_env["GEMCAD_X2_WD"] = safe_sb
      pr = run_fn(
          [
              "powershell",
              "-NoProfile",
              "-NonInteractive",
              "-EncodedCommand",
              enc_ps,
          ],
          check=False,
          stdout=devnull,
          stderr=devnull,
          env=ps_env,
          timeout=15.0,
          creationflags=0x08000000,
      )
      if getattr(pr, "returncode", -1) == 0:
        lpid = _read_pid_file(pid_file, wait_s=pid_wait_s)
        if lpid is not None:
          return DetachedPidHandle(lpid, x2_exe), "cim_win32_process", True
    except PermissionError:
      raise
    except Exception:
      pass

  with open(stdout_log, "wb") as xo, open(stderr_log, "wb") as xe:
    proc = subprocess.Popen(
        [x2_exe, script_arg],
        stdin=devnull,
        stdout=xo,
        stderr=xe,
        env=child_env,
        close_fds=True,
        creationflags=c_grp | c_det,
    )
  return proc, "popen_direct", breakaway_denied


_DetachedPidHandle = DetachedPidHandle
_check_altium_license_preflight = check_altium_license_preflight
_spawn_altium_x2 = spawn_altium_x2
