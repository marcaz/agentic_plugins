"""Execution host adapters, install-root detection, and FlexLM `lmstat` parser.

Provides a unified `ExecutionHost` interface across these implementations:
  - `LocalWindowsHost`: native Windows execution when running directly on a
    Windows host.
  - `LocalLinuxHost`: explicit-only Linux execution (`target="linux"`).
  - `FakeHost`: deterministic hermetic in-memory host for unit tests and stdio
    contract checks (`SIGRITY_MCP_FAKE_HOST=1`).

Never embeds version numbers, hostnames, IP addresses, license server addresses,
or user home paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import glob
import importlib.util
import json
import os
import pathlib
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import zlib

_USED_PACKAGE_IMPORTS = False
try:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import license_preflight  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

SIGRITY_LICENSE_ENV_VARS: tuple[str, ...] = ("CDS_LIC_FILE", "LM_LICENSE_FILE")
SIGRITY_DEFAULT_LICENSE_PORT: int = 5280

WINDOWS_CADENCE_PARENT = "C:\\Cadence"
WINDOWS_WORK_ROOT = "C:\\Temp\\sigrity_mcp"
LINUX_EDATOOLS_CADENCE_PARENT = "/opt/cadence"

VALID_TARGETS: frozenset[str] = frozenset({
    "auto",
    "local",
    "windows",
    "linux",
})

SOLVER_PROCESS_NAMES: frozenset[str] = frozenset({
    "powersi",
    "powerdc",
    "clarity3dlayout",
    "clarity3dworkbench",
    "fdtddesigner",
    "optimizepi",
    "xtractim",
    "celsius3d",
    "celsiuscfd",
    "broadbandspice",
    "bbscon",
    "xcitepi",
    # External PDN batch runner executable that shares Sigrity license seats.
    "pdn_main",
})

_LMSTAT_USERS_RE = re.compile(
    r"Users\s+of\s+([A-Za-z0-9_.\-]+)\s*:\s*"
    r"\(\s*Total\s+of\s+(\d+)\s+licenses?\s+issued;\s*"
    r"Total\s+of\s+(\d+)\s+licenses?\s+in\s+use\s*\)",
    re.IGNORECASE,
)

_LMSTAT_ERROR_RE = re.compile(
    r"Users\s+of\s+([A-Za-z0-9_.\-]+)\s*:\s*\(\s*Error:\s*([^)]+)\)",
    re.IGNORECASE,
)

_LMSTAT_SERVER_UP_RE = re.compile(
    r":\s*license\s+server\s+(UP|DOWN)\b", re.IGNORECASE
)

_LMSTAT_FATAL_LINE_RE = re.compile(
    r"(?:Error\s+getting\s+status\s*:[^\r\n]+"
    r"|Cannot\s+connect\s+to\s+license\s+server[^\r\n]+"
    r"|Cannot\s+find\s+license\s+file[^\r\n]+"
    r"|WinSock\s*:[^\r\n]+"
    r"|lmgrd\s+is\s+not\s+running[^\r\n]+)",
    re.IGNORECASE,
)

_REDACT_LIC_SPEC_RE = re.compile(r"\b\d+@[A-Za-z0-9_.\-]+")


def redact_license_endpoint(text: str) -> str:
  """Redacts `<port>@<host>` license endpoints from surfaced error messages."""
  return _REDACT_LIC_SPEC_RE.sub("<port>@<license-server>", text)


class HostError(Exception):
  """Structured host execution or configuration error."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      details: dict[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.details = details


@dataclasses.dataclass(frozen=True)
class HostExecResult:
  """Outcome of a blocking command execution on an `ExecutionHost`."""

  rc: int
  stdout: str
  stderr: str
  pid: int = 0
  timed_out: bool = False
  elapsed_s: float = 0.0


@dataclasses.dataclass(frozen=True)
class HostSpawnResult:
  """Outcome of starting a detached background or GUI process."""

  pid: int
  session_id: int | None = 1
  stdout_path: str = ""
  stderr_path: str = ""
  screenshot_local_path: str = ""


def _natural_sort_key(path_or_name: str) -> list[int | str]:
  """Builds a natural alphanumeric sort key so newer install roots sort higher."""
  base = os.path.basename(path_or_name.rstrip("\\/")).lower()
  parts = re.split(r"(\d+)", base)
  return [int(p) if p.isdigit() else p for p in parts]


def _lmutil_path_sort_key(full_path: str) -> list[int | str]:
  """Builds a natural sort key over the full candidate `lmutil` path."""
  norm = full_path.replace("/", "\\").lower()
  parts = re.split(r"(\d+)", norm)
  return [int(p) if p.isdigit() else p for p in parts]


def select_newest_install_root(candidates: Sequence[str]) -> str:
  """Returns the newest Sigrity install directory from `candidates`."""
  cleaned = [c.strip() for c in candidates if c and c.strip()]
  if not cleaned:
    return ""
  ordered = sorted(cleaned, key=_natural_sort_key)
  return ordered[-1]


def quote_windows_cmdline(argv: Sequence[str]) -> str:
  """Formats an `argv` sequence into a safely quoted Windows command line."""
  return subprocess.list2cmdline([str(a) for a in argv])


def make_minimal_png_bytes(width: int = 64, height: int = 48) -> bytes:
  """Encodes a valid solid-slate RGB PNG using only Python stdlib (`zlib`)."""
  raw_rows = bytearray()
  row_pixels = b"\x22\x30\x42" * width
  for _ in range(height):
    raw_rows.append(0)  # filter type 0 (None)
    raw_rows.extend(row_pixels)

  def _chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  idat = zlib.compress(bytes(raw_rows), level=6)
  return (
      b"\x89PNG\r\n\x1a\n"
      + _chunk(b"IHDR", ihdr)
      + _chunk(b"IDAT", idat)
      + _chunk(b"IEND", b"")
  )


def parse_lmstat_output(
    text: str, *, feature_filter: str = ""
) -> dict[str, Any]:
  """Parses `lmutil lmstat` stdout into structured seat availability counts."""
  filt_low = feature_filter.strip().lower()
  features: list[dict[str, Any]] = []
  errors: list[dict[str, str]] = []
  servers_up = 0
  servers_down = 0

  for m_srv in _LMSTAT_SERVER_UP_RE.finditer(text):
    if m_srv.group(1).upper() == "UP":
      servers_up += 1
    else:
      servers_down += 1

  for m in _LMSTAT_USERS_RE.finditer(text):
    feat_name = m.group(1)
    issued = int(m.group(2))
    in_use = int(m.group(3))
    if filt_low and filt_low not in feat_name.lower():
      continue
    available = max(0, issued - in_use)
    features.append({
        "feature": feat_name,
        "issued": issued,
        "in_use": in_use,
        "available": available,
    })

  for m_err in _LMSTAT_ERROR_RE.finditer(text):
    feat_name = m_err.group(1)
    if filt_low and filt_low not in feat_name.lower():
      continue
    errors.append({
        "feature": feat_name,
        "message": redact_license_endpoint(m_err.group(2).strip()),
    })

  server_errors: list[str] = []
  for m_fatal in _LMSTAT_FATAL_LINE_RE.finditer(text):
    cleaned_err = redact_license_endpoint(m_fatal.group(0).strip())
    if cleaned_err and cleaned_err not in server_errors:
      server_errors.append(cleaned_err)

  total_available = sum(int(f["available"]) for f in features)
  return {
      "servers_up": servers_up,
      "servers_down": servers_down,
      "feature_count": len(features),
      "total_available_seats": total_available,
      "features": features,
      "feature_errors": errors,
      "server_errors": server_errors,
  }


def is_fake_host_env_enabled(env: Mapping[str, str] | None = None) -> bool:
  """Returns True when any fake/mock host environment flag is truthy."""
  src = os.environ if env is None else env
  for var_name in (
      "SIGRITY_MCP_FAKE_HOST",
      "SIGRITY_MCP_MOCK",
      "SIGRITY_FAKE_HOST",
      "MCP_FAKE_HOST",
  ):
    val = src.get(var_name, "").strip().lower()
    if val in ("1", "true", "yes", "on", "fake"):
      return True
  return False


_MODAL_TITLE_RE = re.compile(
    r"(?:choose\s+license\s+suites|license\s+error|no\s+license"
    r"|initialization\s+failed|license\s+call\s+failed)",
    re.IGNORECASE,
)

_MODAL_TEXT_RE = re.compile(
    r"(?:no\s+license\s+available|choose\s+license\s+suites"
    r"|license\s+required\s+to\s+run|lmf-02005|flexnet\s+error)",
    re.IGNORECASE,
)

_PRINTWINDOW_CAPTURE_PY = """\
import ctypes
from ctypes import wintypes
import os
import struct
import sys
import zlib

hwnd = int(sys.argv[1])
out_path = sys.argv[2]
try:
  ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
  pass
u32 = ctypes.windll.user32
gdi = ctypes.windll.gdi32
if u32.IsIconic(hwnd):
  u32.ShowWindow(hwnd, 9)
rect = (ctypes.c_long * 4)()
if not u32.GetWindowRect(hwnd, rect):
  sys.exit(2)
w, h = int(rect[2] - rect[0]), int(rect[3] - rect[1])
if w <= 1 or h <= 1:
  sys.exit(3)


class BITMAPINFOHEADER(ctypes.Structure):
  _fields_ = [
      ("biSize", wintypes.DWORD),
      ("biWidth", ctypes.c_long),
      ("biHeight", ctypes.c_long),
      ("biPlanes", wintypes.WORD),
      ("biBitCount", wintypes.WORD),
      ("biCompression", wintypes.DWORD),
      ("biSizeImage", wintypes.DWORD),
      ("biXPelsPerMeter", ctypes.c_long),
      ("biYPelsPerMeter", ctypes.c_long),
      ("biClrUsed", wintypes.DWORD),
      ("biClrImportant", wintypes.DWORD),
  ]


hdc = u32.GetWindowDC(hwnd)
memdc = gdi.CreateCompatibleDC(hdc)
bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
old = gdi.SelectObject(memdc, bmp)
ok = u32.PrintWindow(hwnd, memdc, 2) or u32.PrintWindow(hwnd, memdc, 0)
bmi = BITMAPINFOHEADER(
    ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, w * h * 4, 0, 0, 0, 0
)
buf = ctypes.create_string_buffer(w * h * 4)
gdi.GetDIBits(memdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
gdi.SelectObject(memdc, old)
gdi.DeleteObject(bmp)
gdi.DeleteDC(memdc)
u32.ReleaseDC(hwnd, hdc)
if not ok:
  sys.exit(4)

step = max(1, (max(w, h) + 1599) // 1600)
out_w = (w + step - 1) // step
out_h = (h + step - 1) // step
mv = memoryview(buf)
rows = []
for y in range(0, h, step):
  row = mv[y * w * 4 : (y + 1) * w * 4]
  scan = bytearray(1 + out_w * 3)
  scan[1::3] = row[2 :: 4 * step]
  scan[2::3] = row[1 :: 4 * step]
  scan[3::3] = row[0 :: 4 * step]
  rows.append(bytes(scan))


def _chunk(tag: bytes, data: bytes) -> bytes:
  crc = zlib.crc32(tag + data) & 0xFFFFFFFF
  return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)
idat = zlib.compress(b"".join(rows), 6)
png_bytes = (
    b"\\x89PNG\\r\\n\\x1a\\n"
    + _chunk(b"IHDR", ihdr)
    + _chunk(b"IDAT", idat)
    + _chunk(b"IEND", b"")
)
os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
with open(out_path, "wb") as fp:
  fp.write(png_bytes)
print(f"{out_w}x{out_h}")
"""


def build_window_title_regex(title: str) -> str:
  """Builds a whitespace-tolerant case-insensitive regex for a window title."""
  parts = [re.escape(part) for part in title.strip().split() if part]
  return r"\s+".join(parts)


_SHELL_CHROME_CLASSES: frozenset[str] = frozenset({
    "shell_traywnd",
    "shell_secondarytraywnd",
    "progman",
    "workerw",
    "dv2controlhost",
    "windows.ui.core.corewindow",
})


def window_dimensions(
    win: Mapping[str, Any],
    screenshot_size: Sequence[int] | None = None,
) -> tuple[int, int]:
  """Extracts `(width, height)` in pixels for a Session 1 window entry."""
  width = int(win.get("width") or 0)
  height = int(win.get("height") or 0)
  rect = win.get("rect")
  if (
      (width <= 0 or height <= 0)
      and isinstance(rect, Sequence)
      and len(rect) == 4
  ):
    width = int(rect[2]) - int(rect[0])
    height = int(rect[3]) - int(rect[1])
  if (
      (width <= 0 or height <= 0)
      and isinstance(screenshot_size, Sequence)
      and len(screenshot_size) == 2
  ):
    width = int(screenshot_size[0])
    height = int(screenshot_size[1])
  return max(width, 0), max(height, 0)


def window_area(win: Mapping[str, Any]) -> int:
  """Returns pixel area (`width * height`) for ranking candidate windows."""
  width, height = window_dimensions(win)
  return width * height


def is_shell_chrome_window(win: Mapping[str, Any]) -> bool:
  """Returns True when `win` is OS shell/taskbar/desktop chrome."""
  cls_low = str(win.get("class_name") or "").strip().lower()
  if cls_low in _SHELL_CHROME_CLASSES:
    return True
  title = str(win.get("title") or "").strip()
  width, height = window_dimensions(win)
  if not title and 0 < height <= 80 and width >= 600:
    return True
  return False


def classify_gui_window(
    matched_window: Mapping[str, Any] | None,
    screenshot_size: Sequence[int] | None = None,
) -> dict[str, Any]:
  """Classifies a captured Session 1 window as main_window, splash, or license_modal."""
  if not isinstance(matched_window, Mapping):
    return {
        "screen_state": "desktop_fallback",
        "status_code": "WINDOW_NOT_FOUND",
        "license_modal": False,
    }

  title = str(matched_window.get("title") or "").strip()
  title_low = title.lower()
  width, height = window_dimensions(matched_window, screenshot_size)

  children = matched_window.get("children")
  has_modal_child = False
  if isinstance(children, Sequence):
    for ch in children:
      if isinstance(ch, Mapping) and _MODAL_TEXT_RE.search(
          str(ch.get("text") or "")
      ):
        has_modal_child = True
        break

  is_compact_qt_modal = (
      title_low in ("layout workbench", "xcitepi")
      and 150 <= width <= 420
      and 120 <= height <= 260
  )
  is_xcitepi_unlicensed_splash = (
      title_low == "xcitepi" and 440 <= width <= 480 and 280 <= height <= 320
  )
  if (
      _MODAL_TITLE_RE.search(title)
      or has_modal_child
      or is_compact_qt_modal
      or is_xcitepi_unlicensed_splash
  ):
    return {
        "screen_state": "license_modal",
        "status_code": "LICENSE_MODAL",
        "license_modal": True,
    }

  if (
      title_low == "layout workbench"
      and 440 <= width <= 480
      and 280 <= height <= 320
  ):
    return {
        "screen_state": "splash",
        "status_code": "SPLASH",
        "license_modal": False,
    }

  return {
      "screen_state": "main_window",
      "status_code": "OK",
      "license_modal": False,
  }


def _pick_best_window(
    items: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
  """Selects the largest non-splash window from `items` (or largest splash)."""
  if not items:
    return None
  non_splash = [
      w for w in items if classify_gui_window(w)["screen_state"] != "splash"
  ]
  pool = non_splash if non_splash else items
  return max(pool, key=window_area)


def select_session1_window(
    windows: Sequence[Any],
    title_patterns: Sequence[re.Pattern[str]],
    *,
    fallback_patterns: Sequence[re.Pattern[str]] = (),
    pid: int | None = None,
    candidate_pids: Sequence[int] = (),
    skip_splash: bool = False,
) -> tuple[Mapping[str, Any] | None, str]:
  """Selects the best matching Session 1 application window and match reason."""
  candidates = [
      w
      for w in windows
      if isinstance(w, Mapping) and not is_shell_chrome_window(w)
  ]
  if skip_splash:
    candidates = [
        w
        for w in candidates
        if classify_gui_window(w)["screen_state"] != "splash"
    ]

  pid_set: set[int] = set()
  if pid is not None and int(pid) > 0:
    pid_set.add(int(pid))
  for cp in candidate_pids:
    if int(cp) > 0:
      pid_set.add(int(cp))

  if pid_set:
    pid_wins = [w for w in candidates if int(w.get("pid") or 0) in pid_set]
    if pid_wins:
      for pat in title_patterns:
        matches = [w for w in pid_wins if pat.search(str(w.get("title") or ""))]
        if matches:
          return _pick_best_window(matches), "pid_and_title"
      return _pick_best_window(pid_wins), "pid_largest_window"

  for pat in title_patterns:
    matches = [w for w in candidates if pat.search(str(w.get("title") or ""))]
    if matches:
      return _pick_best_window(matches), "title"

  for pat in fallback_patterns:
    matches = [w for w in candidates if pat.search(str(w.get("title") or ""))]
    if matches:
      return _pick_best_window(matches), "fallback_title"

  modal_wins = [
      w for w in candidates if classify_gui_window(w)["license_modal"]
  ]
  if modal_wins:
    return _pick_best_window(modal_wins), "license_modal"

  return None, "none"


def _build_window_search_inputs(
    *,
    pid: int | None,
    window_title: str,
    fallback_window_title: str,
    exe_name: str,
    processes: Sequence[Mapping[str, Any]],
) -> tuple[
    list[re.Pattern[str]],
    list[re.Pattern[str]],
    list[int],
    list[dict[str, Any]],
]:
  """Builds title regexes, fallback regexes, candidate PIDs, and GUI selectors."""
  title_patterns: list[re.Pattern[str]] = []
  fallback_patterns: list[re.Pattern[str]] = []
  candidate_pids: list[int] = []
  selectors: list[dict[str, Any]] = []

  if pid is not None and int(pid) > 0:
    selectors.append({"pid": int(pid)})

  if window_title.strip():
    title_rx = build_window_title_regex(window_title)
    if len(title_rx) >= 2:
      selectors.append({"title_regex": title_rx})
      title_patterns.append(re.compile(title_rx, re.IGNORECASE))

  if exe_name.strip():
    stem = os.path.splitext(os.path.basename(exe_name.replace("\\", "/")))[0]
    if len(stem) >= 2:
      stem_low = stem.lower()
      for proc in reversed(list(processes)):
        proc_name = str(proc.get("name") or "").lower().removesuffix(".exe")
        proc_pid = int(proc.get("pid") or 0)
        if proc_name == stem_low and proc_pid > 0:
          if proc_pid not in candidate_pids and proc_pid != (pid or 0):
            candidate_pids.append(proc_pid)
            selectors.append({"pid": proc_pid})
      stem_rx = re.escape(stem)
      if (
          not window_title.strip()
          or stem.lower() != window_title.strip().lower()
      ):
        selectors.append({"title_regex": stem_rx})
        title_patterns.append(re.compile(stem_rx, re.IGNORECASE))

  if fallback_window_title.strip():
    fb_rx = build_window_title_regex(fallback_window_title)
    if (
        len(fb_rx) >= 2
        and fb_rx.lower() != build_window_title_regex(window_title).lower()
    ):
      fallback_patterns.append(re.compile(fb_rx, re.IGNORECASE))

  selectors.append({})
  return title_patterns, fallback_patterns, candidate_pids, selectors


class ExecutionHost:
  """Abstract interface shared by all execution host adapters."""

  kind: str = "base"
  os_kind: str = "windows"
  host_label: str = "local"
  work_root: str = WINDOWS_WORK_ROOT

  def join_path(self, *parts: str) -> str:
    """Joins path segments using the target OS separator."""
    sep = "/" if self.os_kind == "linux" else "\\"
    cleaned: list[str] = []
    for idx, p in enumerate(parts):
      if not p:
        continue
      norm = (
          p.replace("\\", "/")
          if self.os_kind == "linux"
          else p.replace("/", "\\")
      )
      if idx == 0:
        cleaned.append(norm.rstrip(sep))
      else:
        cleaned.append(norm.strip(sep))
    return sep.join(c for c in cleaned if c)

  def detect_install_roots(
      self, *, explicit_install_dir: str = ""
  ) -> tuple[list[str], str]:
    raise NotImplementedError

  def list_processes(self) -> list[dict[str, Any]]:
    raise NotImplementedError

  def discover_lmutil(self, selected_install_root: str = "") -> dict[str, Any]:
    """Discovers an existing `lmutil` binary in priority order."""
    checked: list[str] = []
    if selected_install_root.strip():
      lmutil_rel = (
          "tools/bin/lmutil"
          if self.os_kind == "linux"
          else "tools\\bin\\lmutil.exe"
      )
      inst_cand = self.join_path(selected_install_root.strip(), lmutil_rel)
      checked.append(inst_cand)
      if self.file_exists(inst_cand):
        return {
            "lmutil_path": inst_cand,
            "lmutil_source": "install_tools_bin",
            "lmutil_reason": None,
            "checked_locations": checked,
        }
    reason = (
        f"lmutil executable not found; checked: {', '.join(checked)}."
        if checked
        else "lmutil executable not found (no Sigrity install root selected)."
    )
    return {
        "lmutil_path": None,
        "lmutil_source": None,
        "lmutil_reason": reason,
        "checked_locations": checked,
    }

  def check_license_tcp_preflight(
      self,
      *,
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    """Runs a fast `<1.5s` FlexLM TCP reachability pre-check for this host."""
    del timeout_s, force, force_refresh
    return license_preflight.LicensePreflightResult(
        ok=True, suite="sigrity", skipped_reason="fake_host"
    )

  def run_lmstat(
      self,
      lmutil_exe: str,
      *,
      feature: str = "",
      timeout: float = 30.0,
  ) -> HostExecResult:
    """Executes read-only `lmutil lmstat` against `feature` or all features."""
    argv = (
        [lmutil_exe, "lmstat", "-f", feature]
        if feature
        else [lmutil_exe, "lmstat", "-a"]
    )
    return self.run_command(argv, timeout=timeout)

  def probe_environment(
      self, *, install_dir: str = "", include_processes: bool = True
  ) -> dict[str, Any]:
    """Probes target OS, Sigrity install roots, lmutil path, and processes."""
    roots, selected = self.detect_install_roots(
        explicit_install_dir=install_dir
    )
    lm_info = self.discover_lmutil(selected)
    procs = self.list_processes() if include_processes else []
    solver_procs = [
        p
        for p in procs
        if str(p.get("name", "")).lower().removesuffix(".exe")
        in SOLVER_PROCESS_NAMES
    ]
    return {
        "host_kind": self.kind,
        "os_kind": self.os_kind,
        "host_label": self.host_label,
        "reachable": True,
        "installed": bool(selected),
        "install_roots": roots,
        "selected_install_root": selected,
        "lmutil_path": lm_info["lmutil_path"],
        "lmutil_source": lm_info["lmutil_source"],
        "lmutil_reason": lm_info["lmutil_reason"],
        "work_root": self.work_root,
        "process_count": len(procs),
        "active_solver_processes": solver_procs,
    }

  def mkdirs(self, remote_dir: str) -> None:
    raise NotImplementedError

  def write_text_file(self, remote_path: str, content: str) -> None:
    raise NotImplementedError

  def read_text_file(
      self, remote_path: str, *, max_bytes: int = 512_000
  ) -> str:
    raise NotImplementedError

  def file_exists(self, remote_path: str) -> bool:
    raise NotImplementedError

  def stage_input_file(self, src_path: str, dest_dir: str) -> str:
    raise NotImplementedError

  def list_dir_files(self, remote_dir: str) -> list[dict[str, Any]]:
    raise NotImplementedError

  def download_file(
      self, remote_path: str, local_path: str, *, timeout: float = 120.0
  ) -> dict[str, Any]:
    raise NotImplementedError

  def run_command(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      timeout: float = 300.0,
  ) -> HostExecResult:
    raise NotImplementedError

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      work_dir: str = "",
      gui: bool = False,
      capture_screenshot: bool = False,
      screenshot_delay: float = 4.0,
      screenshot_local_path: str = "",
      timeout: float = 60.0,
  ) -> HostSpawnResult:
    """Spawns a detached GUI or headless process on the target host."""
    raise NotImplementedError

  def is_pid_alive(self, pid: int) -> bool:
    if pid <= 0:
      return False
    return any(int(p.get("pid", -1)) == pid for p in self.list_processes())

  def terminate_pid(
      self,
      pid: int,
      *,
      match_token: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    raise NotImplementedError

  def capture_window(
      self,
      *,
      pid: int | None = None,
      window_title: str = "",
      fallback_window_title: str = "",
      exe_name: str = "",
      local_output_path: str = "",
      delay_seconds: float = 0.0,
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    raise NotImplementedError


def _discover_sigrity_roots(
    exe_names: Sequence[str],
    parents: Sequence[str],
) -> tuple[list[str], str]:
  """Discovers Sigrity install roots via `PATH` executables and parent dirs."""
  roots: list[str] = []
  for exe_name in exe_names:
    found = shutil.which(exe_name)
    if found:
      cand = pathlib.Path(found).resolve().parent
      for _ in range(3):
        if cand.name.lower() in ("bin", "tools", "tools.lnx86"):
          cand = cand.parent
      if cand.is_dir():
        roots.append(str(cand))
  for parent in dict.fromkeys(parents):
    if not os.path.isdir(parent):
      continue
    for entry in os.listdir(parent):
      full = os.path.join(parent, entry)
      if entry.lower().startswith("sigrity") and os.path.isdir(full):
        roots.append(full)
  roots_sorted = sorted(set(roots), key=_natural_sort_key)
  return roots_sorted, select_newest_install_root(roots_sorted)


class LocalWindowsHost(ExecutionHost):
  """Native Windows host adapter used when the server runs on Windows."""

  kind = "local_windows"
  os_kind = "windows"
  host_label = "local_windows"
  work_root = WINDOWS_WORK_ROOT

  def __init__(
      self,
      *,
      cadence_parent: str = WINDOWS_CADENCE_PARENT,
      work_root: str = "",
  ) -> None:
    self._cadence_parent = cadence_parent
    default_work = (
        os.environ.get("SIGRITY_LOCAL_WORK_DIR", "").strip()
        or WINDOWS_WORK_ROOT
    )
    self.work_root = work_root or default_work

  def detect_install_roots(
      self, *, explicit_install_dir: str = ""
  ) -> tuple[list[str], str]:
    override = (
        explicit_install_dir.strip()
        or os.environ.get("SIGRITY_INSTALL_DIR", "").strip()
        or os.environ.get("SIGRITY_HOME", "").strip()
        or os.environ.get("SIGRITY_ROOT", "").strip()
        or os.environ.get("SIGRITY_EDA_DIR", "").strip()
    )
    if override and os.path.isdir(override):
      return [override], override
    pf = os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
    parents = [self._cadence_parent]
    if self._cadence_parent == WINDOWS_CADENCE_PARENT:
      parents.extend([
          os.path.join(pf, "Cadence"),
          r"D:\Cadence",
          r"E:\Cadence",
      ])
    return _discover_sigrity_roots(
        ("PowerSI.exe", "PowerDC.exe", "Clarity3DLayout.exe"),
        parents,
    )

  def discover_lmutil(self, selected_install_root: str = "") -> dict[str, Any]:
    checked: list[str] = []
    if selected_install_root.strip():
      inst_cand = os.path.join(
          selected_install_root.strip(), "tools", "bin", "lmutil.exe"
      )
      checked.append(inst_cand)
      if os.path.isfile(inst_cand):
        return {
            "lmutil_path": inst_cand,
            "lmutil_source": "install_tools_bin",
            "lmutil_reason": None,
            "checked_locations": checked,
        }

    shared_pat = os.path.join(
        self._cadence_parent, "*", "license", "flex", "lmutil.exe"
    )
    checked.append(shared_pat)
    shared_hits = [
        p
        for p in glob.glob(shared_pat)
        if os.path.isfile(p)
        and os.path.basename(
            os.path.dirname(os.path.dirname(os.path.dirname(p)))
        ).lower()
        != "daltools"
    ]
    if shared_hits:
      best_shared = sorted(shared_hits, key=_lmutil_path_sort_key)[-1]
      return {
          "lmutil_path": best_shared,
          "lmutil_source": "cadence_shared_flex",
          "lmutil_reason": None,
          "checked_locations": checked,
      }

    dal_pat = os.path.join(
        self._cadence_parent, "dalTools", "*", "license", "flex", "lmutil.exe"
    )
    checked.append(dal_pat)
    dal_hits = [p for p in glob.glob(dal_pat) if os.path.isfile(p)]
    if dal_hits:
      best_dal = sorted(dal_hits, key=_lmutil_path_sort_key)[-1]
      return {
          "lmutil_path": best_dal,
          "lmutil_source": "cadence_daltools_flex",
          "lmutil_reason": None,
          "checked_locations": checked,
      }

    checked.append("PATH")
    which_hit = shutil.which("lmutil.exe") or shutil.which("lmutil")
    if which_hit and os.path.isfile(which_hit):
      return {
          "lmutil_path": which_hit,
          "lmutil_source": "path",
          "lmutil_reason": None,
          "checked_locations": checked,
      }

    return {
        "lmutil_path": None,
        "lmutil_source": None,
        "lmutil_reason": (
            f"lmutil executable not found; checked: {', '.join(checked)}."
        ),
        "checked_locations": checked,
    }

  def check_license_tcp_preflight(
      self,
      *,
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    return license_preflight.check_license_preflight(
        suite="sigrity",
        env_vars=SIGRITY_LICENSE_ENV_VARS,
        default_port=SIGRITY_DEFAULT_LICENSE_PORT,
        timeout_s=timeout_s,
        is_windows=(self.os_kind == "windows"),
        force=force,
        force_refresh=force_refresh,
    )

  def run_lmstat(
      self,
      lmutil_exe: str,
      *,
      feature: str = "",
      timeout: float = 30.0,
  ) -> HostExecResult:
    res = super().run_lmstat(lmutil_exe, feature=feature, timeout=timeout)
    cds_lic = os.environ.get("CDS_LIC_FILE", "").strip()
    if (
        cds_lic
        and "cannot find license file" in f"{res.stdout}\n{res.stderr}".lower()
    ):
      retry_argv = (
          [lmutil_exe, "lmstat", "-c", cds_lic, "-f", feature]
          if feature
          else [lmutil_exe, "lmstat", "-c", cds_lic, "-a"]
      )
      return self.run_command(retry_argv, timeout=timeout)
    return res

  def list_processes(self) -> list[dict[str, Any]]:
    if os.name != "nt":
      return []
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "Get-Process | Select-Object Id,ProcessName,SI | ConvertTo-Json"
                " -Compress"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    raw = (completed.stdout or "").strip()
    if not raw:
      return []
    parsed: Any = None
    try:
      parsed = json.loads(raw)
    except ValueError:
      return []
    items = (
        [parsed]
        if isinstance(parsed, dict)
        else (parsed if isinstance(parsed, list) else [])
    )
    return [
        {
            "pid": int(it["Id"]),
            "name": str(it.get("ProcessName") or ""),
            "session_id": it.get("SI"),
        }
        for it in items
        if isinstance(it, Mapping) and "Id" in it
    ]

  def mkdirs(self, remote_dir: str) -> None:
    os.makedirs(remote_dir, exist_ok=True)

  def write_text_file(self, remote_path: str, content: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(remote_path)), exist_ok=True)
    with open(remote_path, "w", encoding="utf-8") as fp:
      fp.write(content)

  def read_text_file(
      self, remote_path: str, *, max_bytes: int = 512_000
  ) -> str:
    if not os.path.isfile(remote_path):
      raise HostError("FILE_NOT_FOUND", f"File not found: {remote_path}")
    with open(remote_path, "rb") as fp:
      return fp.read(max_bytes).decode("utf-8", errors="replace")

  def file_exists(self, remote_path: str) -> bool:
    return os.path.isfile(remote_path)

  def stage_input_file(self, src_path: str, dest_dir: str) -> str:
    if not os.path.isfile(src_path):
      raise HostError("FILE_NOT_FOUND", f"Input file not found: {src_path}")
    os.makedirs(dest_dir, exist_ok=True)
    dst = os.path.join(dest_dir, os.path.basename(src_path))
    if os.path.abspath(src_path) != os.path.abspath(dst):
      shutil.copy2(src_path, dst)
    return dst

  def list_dir_files(self, remote_dir: str) -> list[dict[str, Any]]:
    if not os.path.isdir(remote_dir):
      return []
    out: list[dict[str, Any]] = []
    for root, _, filenames in os.walk(remote_dir):
      for fname in sorted(filenames):
        full = os.path.join(root, fname)
        rel = os.path.relpath(full, remote_dir)
        out.append({"relpath": rel, "bytes": os.path.getsize(full)})
    return out

  def download_file(
      self, remote_path: str, local_path: str, *, timeout: float = 120.0
  ) -> dict[str, Any]:
    del timeout
    if not os.path.isfile(remote_path):
      raise HostError("FILE_NOT_FOUND", f"File not found: {remote_path}")
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    if os.path.abspath(remote_path) != os.path.abspath(local_path):
      shutil.copy2(remote_path, local_path)
    return {
        "ok": True,
        "path": os.path.abspath(local_path),
        "bytes": os.path.getsize(local_path),
    }

  def run_command(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      timeout: float = 300.0,
  ) -> HostExecResult:
    t0 = time.monotonic()
    try:
      completed = subprocess.run(
          [str(a) for a in argv],
          cwd=cwd or None,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          timeout=timeout,
          check=False,
      )
      return HostExecResult(
          rc=int(completed.returncode),
          stdout=completed.stdout or "",
          stderr=completed.stderr or "",
          timed_out=False,
          elapsed_s=time.monotonic() - t0,
      )
    except subprocess.TimeoutExpired as exc:
      return HostExecResult(
          rc=-9,
          stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
          stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
          timed_out=True,
          elapsed_s=time.monotonic() - t0,
      )
    except OSError as exc:
      raise HostError("EXEC_FAILED", str(exc)) from exc

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      work_dir: str = "",
      gui: bool = False,
      capture_screenshot: bool = False,
      screenshot_delay: float = 4.0,
      screenshot_local_path: str = "",
      timeout: float = 60.0,
  ) -> HostSpawnResult:
    del timeout
    eff_work = work_dir or cwd or tempfile.mkdtemp(prefix="sigrity_local_")
    run_cwd = cwd or eff_work
    os.makedirs(eff_work, exist_ok=True)
    os.makedirs(run_cwd, exist_ok=True)
    out_path = os.path.join(eff_work, "stdout.log")
    err_path = os.path.join(eff_work, "stderr.log")
    if gui:
      with (
          open(out_path, "wb") as out_f,
          open(err_path, "wb") as err_f,
      ):
        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            [str(a) for a in argv],
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
        )
    else:
      rc_path = os.path.join(eff_work, ".sigrity_exit_code")
      runner = (
          "import json, os, subprocess, sys\n"
          "argv, run_cwd, out_p, err_p, rc_p = json.loads(sys.argv[1])\n"
          "with open(out_p, 'wb') as out_f, open(err_p, 'wb') as err_f:\n"
          "  p = subprocess.run(argv, cwd=run_cwd, stdin=subprocess.DEVNULL,"
          " stdout=out_f, stderr=err_f)\n"
          "rc_tmp = rc_p + '.tmp'\n"
          "with open(rc_tmp, 'w', encoding='utf-8') as f:\n"
          "  f.write(str(p.returncode) + '\\n')\n"
          "os.replace(rc_tmp, rc_p)\n"
      )
      payload = json.dumps(
          [[str(a) for a in argv], run_cwd, out_path, err_path, rc_path]
      )
      py_exe = (
          sys.executable
          or shutil.which("python3")
          or (shutil.which("python") if os.name == "nt" else None)
          or ("python" if os.name == "nt" else "python3")
      )
      proc = subprocess.Popen(  # pylint: disable=consider-using-with
          [py_exe, "-B", "-c", runner, payload],
          cwd=run_cwd,
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          start_new_session=(os.name != "nt"),
      )
    shot = ""
    if capture_screenshot and screenshot_local_path:
      cap = self.capture_window(
          pid=proc.pid,
          local_output_path=screenshot_local_path,
          delay_seconds=screenshot_delay,
      )
      shot = str(cap.get("output_path") or "")
    return HostSpawnResult(
        pid=int(proc.pid),
        session_id=1,
        stdout_path=out_path,
        stderr_path=err_path,
        screenshot_local_path=shot,
    )

  def terminate_pid(
      self,
      pid: int,
      *,
      match_token: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    del match_token
    if pid <= 0:
      raise HostError("INVALID_PID", f"Refusing invalid PID {pid}.")
    if os.name == "nt":
      completed = subprocess.run(
          [
              "powershell.exe",
              "-NoProfile",
              "-NonInteractive",
              "-Command",
              f"Stop-Process -Id {int(pid)} -Force -ErrorAction Stop",
          ],
          capture_output=True,
          text=True,
          timeout=timeout,
          check=False,
      )
      return {"stopped": completed.returncode == 0, "pid": pid}
    try:
      os.kill(int(pid), signal.SIGTERM)
      return {"stopped": True, "pid": pid}
    except ProcessLookupError:
      return {"stopped": False, "already_exited": True, "pid": pid}

  def capture_window(
      self,
      *,
      pid: int | None = None,
      window_title: str = "",
      fallback_window_title: str = "",
      exe_name: str = "",
      local_output_path: str = "",
      delay_seconds: float = 0.0,
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    del exe_name, timeout
    if os.name != "nt":
      raise HostError(
          "UNSUPPORTED_ON_NON_WINDOWS",
          "Local Win32 window capture requires Windows Session 1.",
      )
    if delay_seconds > 0:
      time.sleep(min(delay_seconds, 15.0))
    if not local_output_path:
      fd, local_output_path = tempfile.mkstemp(
          prefix="sigrity_local_win_", suffix=".png"
      )
      os.close(fd)
    from PIL import ImageGrab  # type: ignore[import-not-found]  # pylint: disable=g-import-not-at-top

    img = ImageGrab.grab()
    os.makedirs(
        os.path.dirname(os.path.abspath(local_output_path)), exist_ok=True
    )
    img.save(local_output_path)
    eff_title = window_title or fallback_window_title
    matched_win: dict[str, Any] | None = None
    if eff_title or (pid is not None and int(pid) > 0):
      matched_win = {"title": eff_title, "pid": pid}
    size = list(img.size)
    if matched_win is None:
      return {
          "ok": False,
          "matched": False,
          "output_path": local_output_path,
          "pid": pid,
          "window_title": window_title,
          "screenshot_size": size,
          "matched_window": None,
          "warnings": [
              "No target window selector matched; captured desktop fallback."
          ],
          **classify_gui_window(None, size),
      }
    return {
        "ok": True,
        "matched": True,
        "output_path": local_output_path,
        "pid": pid,
        "window_title": eff_title,
        "screenshot_size": size,
        "matched_window": matched_win,
        "warnings": [],
        **classify_gui_window(matched_win, size),
    }


class LocalLinuxHost(LocalWindowsHost):
  """Explicit-only Linux host adapter (`target='linux'`)."""

  kind = "local_linux"
  os_kind = "linux"
  host_label = "local_linux"

  def __init__(
      self,
      *,
      edatools_parent: str = LINUX_EDATOOLS_CADENCE_PARENT,
      work_root: str = "",
  ) -> None:
    resolved_work = work_root or os.path.join(
        tempfile.gettempdir(), "sigrity_mcp"
    )
    super().__init__(cadence_parent=edatools_parent, work_root=resolved_work)

  def detect_install_roots(
      self, *, explicit_install_dir: str = ""
  ) -> tuple[list[str], str]:
    override = (
        explicit_install_dir.strip()
        or os.environ.get("SIGRITY_LINUX_INSTALL_DIR", "").strip()
        or os.environ.get("SIGRITY_INSTALL_DIR", "").strip()
        or os.environ.get("SIGRITY_ROOT", "").strip()
        or os.environ.get("SIGRITY_HOME", "").strip()
        or os.environ.get("SIGRITY_EDA_DIR", "").strip()
    )
    if override and os.path.isdir(override):
      return [override], override
    parents = [self._cadence_parent]
    if self._cadence_parent == LINUX_EDATOOLS_CADENCE_PARENT:
      parents.extend([
          "/usr/local/cadence",
          str(pathlib.Path.home() / "cadence"),
      ])
    return _discover_sigrity_roots(
        ("powersi", "powerdc", "clarity3dlayout"),
        parents,
    )

  def discover_lmutil(self, selected_install_root: str = "") -> dict[str, Any]:
    checked: list[str] = []
    if selected_install_root.strip():
      for rel in (("tools", "bin", "lmutil"), ("tools.lnx86", "bin", "lmutil")):
        inst_cand = os.path.join(selected_install_root.strip(), *rel)
        checked.append(inst_cand)
        if os.path.isfile(inst_cand):
          return {
              "lmutil_path": inst_cand,
              "lmutil_source": "install_tools_bin",
              "lmutil_reason": None,
              "checked_locations": checked,
          }

    if self._cadence_parent:
      for pat, src_tag in (
          (
              os.path.join(
                  self._cadence_parent, "*", "license", "flex", "lmutil"
              ),
              "cadence_shared_flex",
          ),
          (
              os.path.join(
                  self._cadence_parent,
                  "dalTools",
                  "*",
                  "license",
                  "flex",
                  "lmutil",
              ),
              "cadence_daltools_flex",
          ),
      ):
        checked.append(pat)
        hits = [p for p in glob.glob(pat) if os.path.isfile(p)]
        if hits:
          best = sorted(hits, key=_lmutil_path_sort_key)[-1]
          return {
              "lmutil_path": best,
              "lmutil_source": src_tag,
              "lmutil_reason": None,
              "checked_locations": checked,
          }

    checked.append("PATH")
    which_hit = shutil.which("lmutil")
    if which_hit and os.path.isfile(which_hit):
      return {
          "lmutil_path": which_hit,
          "lmutil_source": "path",
          "lmutil_reason": None,
          "checked_locations": checked,
      }

    return {
        "lmutil_path": None,
        "lmutil_source": None,
        "lmutil_reason": (
            f"lmutil executable not found; checked: {', '.join(checked)}."
        ),
        "checked_locations": checked,
    }

  def list_processes(self) -> list[dict[str, Any]]:
    proc_root = "/proc"
    if not os.path.isdir(proc_root):
      return []
    out: list[dict[str, Any]] = []
    for entry in os.listdir(proc_root):
      if not entry.isdigit():
        continue
      pid = int(entry)
      comm_path = os.path.join(proc_root, entry, "comm")
      try:
        with open(comm_path, "r", encoding="utf-8", errors="replace") as fp:
          name = fp.read().strip()
      except OSError:
        continue
      if name:
        out.append({"pid": pid, "name": name, "session_id": None})
    return out

  def capture_window(
      self,
      *,
      pid: int | None = None,
      window_title: str = "",
      fallback_window_title: str = "",
      exe_name: str = "",
      local_output_path: str = "",
      delay_seconds: float = 0.0,
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    del pid, window_title, fallback_window_title, exe_name
    del local_output_path, delay_seconds, timeout
    raise HostError(
        "UNSUPPORTED_ON_LINUX",
        "GUI window capture requires Windows Session 1 (target='local' on"
        " Windows"
        ").",
    )


class SharedFakeState:
  """Shared virtual filesystem and process table across FakeHost views."""

  def __init__(self) -> None:
    self.install_roots: list[str] = [
        "C:\\Cadence\\Sigrity_Alpha",
        "C:\\Cadence\\Sigrity_Beta",
    ]
    self.linux_install_roots: list[str] = [
        f"{LINUX_EDATOOLS_CADENCE_PARENT}/sigrity_alpha",
        f"{LINUX_EDATOOLS_CADENCE_PARENT}/sigrity_beta",
    ]
    self.files: dict[str, bytes] = {}
    self.file_paths: dict[str, str] = {}
    self.dirs: set[str] = {WINDOWS_WORK_ROOT}
    self.processes: dict[int, dict[str, Any]] = {}
    self.windows: list[dict[str, Any]] | None = None
    self.next_pid: int = 41000
    self.exec_history: list[dict[str, Any]] = []
    self.next_exec_override: HostExecResult | None = None
    self.next_workdir_files: dict[str, str] = {}
    self.default_install_lmutil_exists: bool = True
    self.path_lmutil: str | None = None
    self.lmstat_text: str = (
        "lmutil - FlexNet Licensing status\nLicense server status:"
        " 27000@127.0.0.1\n  127.0.0.1: license server UP (MASTER)\nVendor"
        " daemon status (on 127.0.0.1):\n  cdslmd: UP\nFeature usage"
        " info:\nUsers of PowerDC:  (Total of 8 licenses issued;  Total of 2"
        " licenses in use)\nUsers of PowerSI_II:  (Total of 6 licenses issued; "
        " Total of 1 license in use)\nUsers of Clarity_3DSolverG:  (Total of 4"
        " licenses issued;  Total of 0 licenses in use)\nUsers of Clarity_3D: "
        " (Total of 4 licenses issued;  Total of 0 licenses in use)\nUsers of"
        " OptimizePI_20:  (Total of 4 licenses issued;  Total of 1 license in"
        " use)\nUsers of XtractIM_20:  (Total of 2 licenses issued;  Total of 0"
        " licenses in use)\nUsers of BroadbandSPICE:  (Total of 2 licenses"
        " issued;  Total of 0 licenses in use)\nUsers of SLNK:  (Total of 6"
        " licenses issued;  Total of 0 licenses in use)\nUsers of SPDGEN: "
        " (Total of 2 licenses issued;  Total of 0 licenses in use)\nUsers of"
        " SigrX_Token:  (Total of 16 licenses issued;  Total of 4 licenses in"
        " use)\nUsers of Celsius_Thermal_Solver_3D:  (Total of 4 licenses"
        " issued;  Total of 0 licenses in use)\nUsers of Celsius_3D:  (Total of"
        " 4 licenses issued;  Total of 0 licenses in use)\n"
    )

  def norm_key(self, path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").lower()


class FakeHost(ExecutionHost):
  """Deterministic hermetic fake host for unit tests and contract suites."""

  def __init__(
      self,
      *,
      kind: str = "fake_windows",
      os_kind: str = "windows",
      host_label: str = "fake_host",
      state: SharedFakeState | None = None,
  ) -> None:
    self.kind = kind
    self.os_kind = os_kind
    self.host_label = host_label
    self.state = state or SharedFakeState()
    self.work_root = (
        "/tmp/sigrity_mcp_fake" if os_kind == "linux" else WINDOWS_WORK_ROOT
    )

  def detect_install_roots(
      self, *, explicit_install_dir: str = ""
  ) -> tuple[list[str], str]:
    if explicit_install_dir.strip():
      return [explicit_install_dir.strip()], explicit_install_dir.strip()
    roots = (
        list(self.state.linux_install_roots)
        if self.os_kind == "linux"
        else list(self.state.install_roots)
    )
    roots_sorted = sorted(roots, key=_natural_sort_key)
    return roots_sorted, select_newest_install_root(roots_sorted)

  def list_processes(self) -> list[dict[str, Any]]:
    return [
        dict(info)
        for info in self.state.processes.values()
        if info.get("alive", True)
    ]

  def add_external_process(
      self, name: str, *, pid: int | None = None, session_id: int = 1
  ) -> int:
    alloc_pid = pid if pid is not None else self._alloc_pid()
    self.state.processes[alloc_pid] = {
        "pid": alloc_pid,
        "name": name,
        "session_id": session_id,
        "alive": True,
        "external": True,
    }
    return alloc_pid

  def _alloc_pid(self) -> int:
    pid = self.state.next_pid
    self.state.next_pid += 1
    return pid

  def mkdirs(self, remote_dir: str) -> None:
    self.state.dirs.add(self.state.norm_key(remote_dir))

  def write_text_file(self, remote_path: str, content: str) -> None:
    parent = os.path.dirname(remote_path.replace("\\", "/"))
    if parent:
      self.mkdirs(parent)
    norm = self.state.norm_key(remote_path)
    self.state.files[norm] = content.encode("utf-8")
    self.state.file_paths[norm] = remote_path

  def write_bytes_file(self, remote_path: str, payload: bytes) -> None:
    parent = os.path.dirname(remote_path.replace("\\", "/"))
    if parent:
      self.mkdirs(parent)
    norm = self.state.norm_key(remote_path)
    self.state.files[norm] = bytes(payload)
    self.state.file_paths[norm] = remote_path

  def discover_lmutil(self, selected_install_root: str = "") -> dict[str, Any]:
    checked: list[str] = []
    if selected_install_root.strip():
      lmutil_rel = (
          "tools/bin/lmutil"
          if self.os_kind == "linux"
          else "tools\\bin\\lmutil.exe"
      )
      inst_cand = self.join_path(selected_install_root.strip(), lmutil_rel)
      checked.append(inst_cand)
      if (
          self.file_exists(inst_cand)
          or self.state.default_install_lmutil_exists
      ):
        return {
            "lmutil_path": inst_cand,
            "lmutil_source": "install_tools_bin",
            "lmutil_reason": None,
            "checked_locations": checked,
        }

    if self.os_kind == "windows":
      shared_rx = re.compile(
          r"^c:\\cadence\\(?!daltools\\)[^\\]+\\license\\flex\\lmutil\.exe$",
          re.IGNORECASE,
      )
      checked.append("C:\\Cadence\\*\\license\\flex\\lmutil.exe")
      shared_hits = [
          self.state.file_paths.get(k, k)
          for k in self.state.files
          if shared_rx.match(k)
      ]
      if shared_hits:
        best_shared = sorted(shared_hits, key=_lmutil_path_sort_key)[-1]
        return {
            "lmutil_path": best_shared,
            "lmutil_source": "cadence_shared_flex",
            "lmutil_reason": None,
            "checked_locations": checked,
        }

      dal_rx = re.compile(
          r"^c:\\cadence\\daltools\\[^\\]+\\license\\flex\\lmutil\.exe$",
          re.IGNORECASE,
      )
      checked.append("C:\\Cadence\\dalTools\\*\\license\\flex\\lmutil.exe")
      dal_hits = [
          self.state.file_paths.get(k, k)
          for k in self.state.files
          if dal_rx.match(k)
      ]
      if dal_hits:
        best_dal = sorted(dal_hits, key=_lmutil_path_sort_key)[-1]
        return {
            "lmutil_path": best_dal,
            "lmutil_source": "cadence_daltools_flex",
            "lmutil_reason": None,
            "checked_locations": checked,
        }

    checked.append("PATH")
    if self.state.path_lmutil:
      return {
          "lmutil_path": self.state.path_lmutil,
          "lmutil_source": "path",
          "lmutil_reason": None,
          "checked_locations": checked,
      }

    return {
        "lmutil_path": None,
        "lmutil_source": None,
        "lmutil_reason": (
            f"lmutil executable not found; checked: {', '.join(checked)}."
        ),
        "checked_locations": checked,
    }

  def read_text_file(
      self, remote_path: str, *, max_bytes: int = 512_000
  ) -> str:
    key = self.state.norm_key(remote_path)
    if key in self.state.files:
      return self.state.files[key][:max_bytes].decode("utf-8", errors="replace")
    if os.path.isfile(remote_path):
      with open(remote_path, "rb") as fp:
        return fp.read(max_bytes).decode("utf-8", errors="replace")
    raise HostError("FILE_NOT_FOUND", f"FakeHost file not found: {remote_path}")

  def file_exists(self, remote_path: str) -> bool:
    return self.state.norm_key(
        remote_path
    ) in self.state.files or os.path.isfile(remote_path)

  def stage_input_file(self, src_path: str, dest_dir: str) -> str:
    base_name = os.path.basename(src_path.replace("\\", "/"))
    dst = self.join_path(dest_dir, base_name)
    src_key = self.state.norm_key(src_path)
    if src_key in self.state.files:
      self.state.files[self.state.norm_key(dst)] = self.state.files[src_key]
      return dst
    if os.path.isfile(src_path):
      with open(src_path, "rb") as fp:
        self.state.files[self.state.norm_key(dst)] = fp.read()
      return dst
    raise HostError("FILE_NOT_FOUND", f"Input file not found: {src_path}")

  def list_dir_files(self, remote_dir: str) -> list[dict[str, Any]]:
    prefix = self.state.norm_key(remote_dir) + "\\"
    out: list[dict[str, Any]] = []
    for key, data in sorted(self.state.files.items()):
      if key.startswith(prefix):
        rel = key[len(prefix) :]
        out.append({"relpath": rel, "bytes": len(data)})
    return out

  def download_file(
      self, remote_path: str, local_path: str, *, timeout: float = 120.0
  ) -> dict[str, Any]:
    del timeout
    key = self.state.norm_key(remote_path)
    if key not in self.state.files:
      raise HostError("FILE_NOT_FOUND", f"Remote file not found: {remote_path}")
    data = self.state.files[key]
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    with open(local_path, "wb") as fp:
      fp.write(data)
    return {
        "ok": True,
        "path": os.path.abspath(local_path),
        "bytes": len(data),
    }

  def run_command(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      timeout: float = 300.0,
  ) -> HostExecResult:
    del timeout
    argv_list = [str(a) for a in argv]
    self.state.exec_history.append({"argv": argv_list, "cwd": cwd})
    if self.state.next_workdir_files and cwd:
      pending_files = dict(self.state.next_workdir_files)
      self.state.next_workdir_files.clear()
      for rel_name, file_text in pending_files.items():
        self.write_text_file(self.join_path(cwd, rel_name), file_text)
    if self.state.next_exec_override is not None:
      override = self.state.next_exec_override
      self.state.next_exec_override = None
      return override

    exe_low = os.path.basename(argv_list[0].replace("\\", "/")).lower()
    if "lmutil" in exe_low and "lmstat" in [a.lower() for a in argv_list]:
      return HostExecResult(
          rc=0,
          stdout=self.state.lmstat_text,
          stderr="",
          pid=self._alloc_pid(),
          elapsed_s=0.01,
      )

    # Simulate CLI11 legacy flag rejection if `-noui` is passed to CLI11.
    if exe_low in (
        "clarity3dworkbench.exe",
        "fdtddesigner.exe",
        "celsius3d.exe",
        "celsiuscfd.exe",
    ) and "-noui" in [a.lower() for a in argv_list]:
      return HostExecResult(
          rc=1,
          stdout="You are using the legacy command line syntax.\n",
          stderr="",
          pid=self._alloc_pid(),
          elapsed_s=0.01,
      )

    # Materialize simulated solver log / output artifacts inside `cwd` if set.
    if cwd:
      self.write_text_file(
          self.join_path(cwd, "solver_batch.log"),
          f"Simulated batch completion for {exe_low}\n",
      )
      for arg in argv_list[1:]:
        if arg.lower().endswith((".spd", ".cir", ".csv", ".s2p", ".snp")):
          out_cand = (
              arg
              if (":" in arg or arg.startswith(("/", "\\")))
              else self.join_path(cwd, arg)
          )
          if not self.file_exists(out_cand):
            self.write_text_file(out_cand, f"! Simulated artifact {arg}\n")

    return HostExecResult(
        rc=0,
        stdout=f"Batch run succeeded: {' '.join(argv_list)}\n",
        stderr="",
        pid=self._alloc_pid(),
        elapsed_s=0.01,
    )

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      cwd: str = "",
      work_dir: str = "",
      gui: bool = False,
      capture_screenshot: bool = False,
      screenshot_delay: float = 4.0,
      screenshot_local_path: str = "",
      timeout: float = 60.0,
  ) -> HostSpawnResult:
    del screenshot_delay, timeout
    pid = self._alloc_pid()
    exe_base = os.path.splitext(
        os.path.basename(str(argv[0]).replace("\\", "/"))
    )[0]
    eff_work = work_dir or cwd
    self.state.processes[pid] = {
        "pid": pid,
        "name": exe_base,
        "session_id": 1 if gui else 0,
        "alive": True,
        "argv": [str(a) for a in argv],
        "cwd": cwd,
        "work_dir": eff_work,
    }
    stdout_path = self.join_path(eff_work, "stdout.log") if eff_work else ""
    stderr_path = self.join_path(eff_work, "stderr.log") if eff_work else ""
    if stdout_path:
      self.write_text_file(
          stdout_path, f"Spawned {exe_base} (pid={pid}, gui={gui})\n"
      )
    if stderr_path:
      self.write_text_file(stderr_path, "")

    shot_path = ""
    if capture_screenshot and screenshot_local_path:
      cap = self.capture_window(
          pid=pid,
          window_title=exe_base,
          local_output_path=screenshot_local_path,
      )
      shot_path = str(cap.get("output_path") or "")

    return HostSpawnResult(
        pid=pid,
        session_id=1 if gui else 0,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        screenshot_local_path=shot_path,
    )

  def terminate_pid(
      self,
      pid: int,
      *,
      match_token: str = "",
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    del match_token, timeout
    if pid <= 0:
      raise HostError("INVALID_PID", f"Refusing invalid PID {pid}.")
    proc = self.state.processes.get(int(pid))
    if proc is None:
      return {"stopped": False, "already_exited": True, "pid": pid}
    was_alive = bool(proc.get("alive", True))
    proc["alive"] = False
    return {
        "stopped": was_alive,
        "already_exited": not was_alive,
        "pid": pid,
    }

  def capture_window(
      self,
      *,
      pid: int | None = None,
      window_title: str = "",
      fallback_window_title: str = "",
      exe_name: str = "",
      local_output_path: str = "",
      delay_seconds: float = 0.0,
      timeout: float = 30.0,
  ) -> dict[str, Any]:
    del delay_seconds, timeout
    if self.os_kind == "linux":
      raise HostError(
          "UNSUPPORTED_ON_LINUX",
          "GUI window capture requires Windows Session 1.",
      )
    if self.state.windows is not None:
      processes = (
          self.list_processes()
          if (pid is None or int(pid) <= 0) and exe_name.strip()
          else []
      )
      title_patterns, fallback_patterns, candidate_pids, _ = (
          _build_window_search_inputs(
              pid=pid,
              window_title=window_title,
              fallback_window_title=fallback_window_title,
              exe_name=exe_name,
              processes=processes,
          )
      )
      matched, reason = select_session1_window(
          self.state.windows,
          title_patterns,
          fallback_patterns=fallback_patterns,
          pid=pid,
          candidate_pids=candidate_pids,
          skip_splash=True,
      )
      if matched is None:
        matched, reason = select_session1_window(
            self.state.windows,
            title_patterns,
            fallback_patterns=fallback_patterns,
            pid=pid,
            candidate_pids=candidate_pids,
            skip_splash=False,
        )
      if matched is None:
        return {
            "ok": False,
            "matched": False,
            "output_path": "",
            "pid": pid,
            "window_title": window_title,
            "screenshot_size": None,
            "matched_window": None,
            "screen_state": "desktop_fallback",
            "status_code": "WINDOW_NOT_FOUND",
            "license_modal": False,
            "warnings": [
                "No matching Session 1 application window found; refusing to"
                " treat desktop or taskbar fallback as a valid window capture."
            ],
        }
      if not local_output_path:
        fd, local_output_path = tempfile.mkstemp(
            prefix="sigrity_fake_win_", suffix=".png"
        )
        os.close(fd)
      w_px, h_px = window_dimensions(matched)
      size = [w_px, h_px] if w_px > 0 and h_px > 0 else [64, 48]
      png_bytes = make_minimal_png_bytes(
          min(max(size[0], 1), 64), min(max(size[1], 1), 48)
      )
      os.makedirs(
          os.path.dirname(os.path.abspath(local_output_path)), exist_ok=True
      )
      with open(local_output_path, "wb") as fp:
        fp.write(png_bytes)
      warnings: list[str] = []
      matched_title = str(matched.get("title") or "")
      if window_title.strip() and reason in (
          "pid_largest_window",
          "fallback_title",
      ):
        title_pat = re.compile(
            build_window_title_regex(window_title), re.IGNORECASE
        )
        if not title_pat.search(matched_title):
          warnings.append(
              f"Requested window title {window_title!r} did not match;"
              f" captured window {matched_title!r}"
              f" (pid={matched.get('pid')})."
          )
      eff_pid = int(matched.get("pid") or 0) or pid
      return {
          "ok": True,
          "matched": True,
          "output_path": os.path.abspath(local_output_path),
          "pid": eff_pid,
          "window_title": matched_title,
          "screenshot_size": size,
          "matched_window": dict(matched),
          "warnings": warnings,
          **classify_gui_window(matched, size),
      }

    if not local_output_path:
      fd, local_output_path = tempfile.mkstemp(
          prefix="sigrity_fake_win_", suffix=".png"
      )
      os.close(fd)
    png_bytes = make_minimal_png_bytes(64, 48)
    os.makedirs(
        os.path.dirname(os.path.abspath(local_output_path)), exist_ok=True
    )
    with open(local_output_path, "wb") as fp:
      fp.write(png_bytes)
    title = (
        window_title or fallback_window_title or exe_name or "Sigrity Window"
    )
    matched_win = {"title": title, "pid": pid}
    size = [64, 48]
    return {
        "ok": True,
        "matched": True,
        "output_path": os.path.abspath(local_output_path),
        "pid": pid,
        "window_title": title,
        "screenshot_size": size,
        "matched_window": matched_win,
        "warnings": [],
        **classify_gui_window(matched_win, size),
    }


class HostRouter:
  """Selects the appropriate `ExecutionHost` for `target` and `host` args."""

  def __init__(
      self,
      *,
      default_host: ExecutionHost | None = None,
      fake_mode: bool | None = None,
  ) -> None:
    self._default_host = default_host
    self._fake_mode = (
        is_fake_host_env_enabled() if fake_mode is None else bool(fake_mode)
    )
    self._shared_fake_state = (
        default_host.state
        if isinstance(default_host, FakeHost)
        else SharedFakeState()
    )

  def resolve(self, target: str = "auto", host: str = "") -> ExecutionHost:
    """Returns the `ExecutionHost` matching `target` (one of `VALID_TARGETS`)."""
    t_norm = (target or "auto").strip().lower()
    if t_norm not in VALID_TARGETS:
      valid = ", ".join(sorted(VALID_TARGETS))
      raise HostError(
          "INVALID_TARGET",
          f"Unknown target {target!r}; choose from: {valid}.",
      )

    if isinstance(self._default_host, FakeHost) or self._fake_mode:
      if t_norm == "linux":
        return FakeHost(
            kind="fake_linux",
            os_kind="linux",
            host_label=host or "fake_linux",
            state=self._shared_fake_state,
        )
      label = host or ("fake_local" if t_norm == "local" else "fake_windows")
      kind_name = "fake_local_windows"
      return FakeHost(
          kind=kind_name,
          os_kind="windows",
          host_label=label,
          state=self._shared_fake_state,
      )

    if self._default_host is not None and not host.strip() and t_norm == "auto":
      return self._default_host

    if t_norm == "linux":
      return LocalLinuxHost()


    if t_norm == "windows":
      if os.name == "nt":
        return LocalWindowsHost()
      raise HostError(
          "WINDOWS_HOST_UNAVAILABLE",
          "target='windows' needs the server to run on a Windows machine with"
          " Sigrity installed; use target='linux' or 'auto' on this machine.",
      )

    if t_norm == "local":
      if os.name == "nt":
        return LocalWindowsHost()
      return LocalLinuxHost(edatools_parent="")

    # `auto`: LocalWindowsHost on Windows.
    if os.name == "nt" and not host.strip():
      return LocalWindowsHost()
    # Without a remote host, `auto` always runs on the local machine.
    return LocalWindowsHost() if os.name == "nt" else LocalLinuxHost()
