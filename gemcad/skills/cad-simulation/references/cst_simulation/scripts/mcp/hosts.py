r"""Windows execution host abstraction for CST Studio Suite (`hosts.py`).

Supports Windows execution via:
- `LocalWindowsHost`: direct execution when running natively on Windows (and
  read-only / dry-run local fallback when probing from Linux).
- `FakeHost`: deterministic, zero-side-effect hermetic host for unit tests and
  stdio smoke verification.

Key invariants:
- Dynamic install-root discovery across `$CST_INSTALL_DIR`, `$CST_STUDIO_DIR`,
  `C:\Program Files (x86)\CST Studio Suite*`, and
  `C:\Program Files\CST Studio Suite*` using natural version sorting (zero
  hardcoded release years, hostnames, IPs, or LDAPs).
- Bundled Python runtime (`<install_root>\Opera\code\bin\python.exe`) with
  `PYTHONPATH=<install_root>\AMD64\python_cst_libraries`.
- `check_license` reports seat counts ONLY when `lmutil lmstat` actually
  succeeds (`verified_seats=True`), probing semicolon-separated license servers
  resiliently when primary servers time out (~15 s), and redacting all
  `port@host` / hostname / IP endpoints.
- GUI window capture dismisses ONLY the startup `'CST License Expiring'` modal
  via `PostMessageW(hwnd, WM_CLOSE, 0, 0)` and NEVER clicks inside the dialog
  or touches the `'Don't tell me again'` checkbox.
"""

from __future__ import annotations

import abc
import base64
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import hashlib
import importlib.util
import json
import ntpath
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import uuid
import zlib

if __package__:
  from . import license_preflight  # pylint: disable=g-import-not-at-top
else:
  import license_preflight  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

CST_LICENSE_ENV_VARS: tuple[str, ...] = (
    "CSTD_LICENSE_FILE",
    "CST_LICENSE_FILE",
    "LM_LICENSE_FILE",
)
CST_DEFAULT_LICENSE_PORT: int = 27000


_LICENSE_ENDPOINT_RE = re.compile(
    r"(?:\b\d{1,5}@|\b@)[A-Za-z0-9_.-]+(?:\.[A-Za-z0-9_.-]+)*"
)
_FQDN_RE = re.compile(
    r"\b[A-Za-z0-9][-A-Za-z0-9_]{1,62}\.(?:corp|internal|local|lan|ad|net|com|org)"
    r"(?:\.[A-Za-z0-9_.-]+)*\b",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

_LMSTAT_USERS_RE = re.compile(
    r"Users of ([A-Za-z0-9_.-]+):\s*\(Total of (\d+) licenses? issued;\s*"
    r"Total of (\d+) licenses? in use\)",
    re.IGNORECASE,
)


_VALID_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_host_alias(host: str) -> str:
  """Validates a Windows host alias/hostname, rejecting leading '-' and metacharacters."""
  cleaned = (host or "").strip()
  if not cleaned:
    return ""
  if not _VALID_HOST_ALIAS_RE.match(cleaned):
    raise HostError(
        "INVALID_HOST",
        f"Invalid Windows host alias {host!r}: must start with an ASCII letter"
        " or digit and contain only letters, digits, '.', '_', or '-'.",
    )
  return cleaned


def natural_sort_key(path_str: str) -> list[int | str]:
  parts = re.split(r"(\d+)", path_str.lower())
  return [int(p) if p.isdigit() else p for p in parts]


def select_newest_install_root(roots: Sequence[str]) -> str:
  """Selects the latest CST Studio Suite install directory via natural sort."""
  cleaned = [r.strip() for r in roots if r and r.strip()]
  if not cleaned:
    raise HostError(
        "INSTALL_ROOT_NOT_FOUND",
        "No CST Studio Suite installation directory was found.",
        suggestion=(
            "Set `CST_INSTALL_DIR` or pass `install_dir` pointing to a valid"
            " CST Studio Suite installation root."
        ),
    )
  return sorted(cleaned, key=natural_sort_key)[-1]


def scrub_license_endpoints(text: str) -> str:
  """Redacts `port@host`, FQDNs, and IPv4 addresses from license diagnostics."""
  if not text:
    return text
  out = _LICENSE_ENDPOINT_RE.sub("<redacted-license-endpoint>", text)
  out = _FQDN_RE.sub("<redacted-host>", out)
  out = _IPV4_RE.sub("<redacted-ip>", out)
  return out


def parse_lmstat_features(output: str) -> dict[str, dict[str, int]]:
  """Extracts `{feature: {issued, in_use, available}}` from `lmstat` stdout."""
  features: dict[str, dict[str, int]] = {}
  for m in _LMSTAT_USERS_RE.finditer(output):
    feat = m.group(1)
    issued = int(m.group(2))
    in_use = int(m.group(3))
    features[feat] = {
        "issued": issued,
        "in_use": in_use,
        "available": max(0, issued - in_use),
    }
  return features


def _match_requested_feature(
    feats: dict[str, dict[str, int]] | None, feature: str
) -> dict[str, int] | None:
  """Looks up a requested FlexNet feature name case-insensitively."""
  if not feats or not feature:
    return None
  exact = feats.get(feature)
  if exact is not None:
    return exact
  low = feature.lower()
  for k, v in feats.items():
    if k.lower() == low:
      return v
  return None


def classify_window_state(title: str, class_name: str = "") -> str:
  """Classifies a captured CST top-level window into a canonical screen state."""
  t = title.strip().lower()
  c = class_name.strip().lower()
  if not t and not c:
    return "minimized_or_hidden"
  if "cst license expiring" in t:
    return "license_modal"
  if any(
      tok in t
      for tok in (
          "no license for",
          "unsupport license",
          "antenna magus: licence",
          "antenna magus: license",
          "license warning",
          "license error",
          "flexnet licensing",
      )
  ):
    return "license_modal"
  if any(tok in t for tok in ("splash", "starting cst", "initializing")):
    return "splash"
  if any(tok in t for tok in ("fatal error", "unhandled exception", "crash")):
    return "error_dialog"
  return "main_window"


def build_cst_runtime_env(
    install_root: str,
    *,
    extra_env: Mapping[str, str] | None = None,
    existing_path: str = "",
    existing_pythonpath: str = "",
) -> dict[str, str]:
  """Constructs the mandatory CST Studio Suite runtime environment."""
  root = install_root.rstrip("\\/")
  py_cst_lib = f"{root}\\AMD64\\python_cst_libraries"
  pythonpath = (
      f"{py_cst_lib};{existing_pythonpath}"
      if existing_pythonpath
      else py_cst_lib
  )
  prepend_bins = [
      f"{root}\\AMD64",
      f"{root}\\Python",
      f"{root}\\Opera\\code\\bin",
      f"{root}\\Opera\\code\\bin\\Library\\bin",
      f"{root}\\License Manager",
  ]
  path_val = ";".join(prepend_bins)
  if existing_path:
    path_val = f"{path_val};{existing_path}"

  env: dict[str, str] = {
      "CST_INSTALL_DIR": root,
      "PYTHONPATH": pythonpath,
      "PATH": path_val,
      "PYTHONDONTWRITEBYTECODE": "1",
      "PYTEST_ADDOPTS": "-p no:cacheprovider",
  }
  if extra_env:
    env.update({str(k): str(v) for k, v in extra_env.items()})
  return env


def build_synthetic_cst_archive_bytes(
    project_name: str = "sample_coax",
    parameters: Mapping[str, float] | None = None,
) -> bytes:
  r"""Builds a valid 34-byte `DE\x03\x04` packed `.cst` archive for FakeHost/tests."""
  params = dict(parameters or {"trace_w": 0.25, "sub_h": 0.2})
  mod_lines = [
      "' CST Model History\n",
      'With Units\n  .Geometry "mm"\n  .Frequency "GHz"\nEnd With\n',
  ]
  for k, v in params.items():
    mod_lines.append(f'StoreDoubleParameter "{k}", "{v}"\n')
  mod_bytes = "".join(mod_lines).encode("utf-8")

  # Minimal 2x2 24-bit DIB (BITMAPINFOHEADER without 14-byte 'BM' file header,
  # matching real CST Model/3D/Model.dib storage).
  dib_header = struct.pack(
      "<IiiHHIIiiII",
      40,  # biSize
      2,  # biWidth
      2,  # biHeight
      1,  # biPlanes
      24,  # biBitCount
      0,  # biCompression (BI_RGB)
      16,  # biSizeImage (2 rows * 8 padded bytes)
      2835,
      2835,
      0,
      0,
  )
  dib_pixels = bytes.fromhex("2040802040800000") * 2
  dib_bytes = dib_header + dib_pixels

  entries = {
      "Model/3D/Model.mod": mod_bytes,
      "Model/3D/Model.dib": dib_bytes,
      "Model/Parameters.json": (
          json.dumps({"project": project_name, "parameters": params}).encode(
              "utf-8"
          )
      ),
  }

  out_chunks: list[bytes] = []
  cd_chunks: list[bytes] = []
  offset = 0
  ts = 1_700_000_000
  for fname, content in entries.items():
    fn_bytes = fname.encode("utf-8")
    crc = zlib.crc32(content) & 0xFFFFFFFF
    usize = len(content)
    co = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
    raw_comp = co.compress(content) + co.flush()
    csize = len(raw_comp)
    lh = struct.pack(
        "<4sHHHIIIIIHH",
        b"DE\x03\x04",
        20,
        0,
        8,
        ts,
        0,
        crc,
        csize,
        usize,
        len(fn_bytes),
        0,
    )
    out_chunks.extend([lh, fn_bytes, raw_comp])
    cd = struct.pack(
        "<4sHHHHIIIIIHHHHHII",
        b"DE\x01\x02",
        20,
        20,
        0,
        8,
        ts,
        0,
        crc,
        csize,
        usize,
        len(fn_bytes),
        0,
        0,
        0,
        0,
        0,
        offset,
    )
    cd_chunks.extend([cd, fn_bytes])
    offset += len(lh) + len(fn_bytes) + csize

  cd_data = b"".join(cd_chunks)
  eocd = struct.pack(
      "<4sHHHHIIH",
      b"PK\x05\x06",
      0,
      0,
      len(entries),
      len(entries),
      len(cd_data),
      offset,
      0,
  )
  return b"".join(out_chunks) + cd_data + eocd


class HostError(RuntimeError):
  """Structured execution host failure."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      suggestion: str | None = None,
      details: dict[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion
    self.details = details


@dataclasses.dataclass(frozen=True)
class SpawnedProcess:
  """Process handle metadata returned by `ExecutionHost.spawn_process`."""

  pid: int
  command: tuple[str, ...]
  work_dir: str
  stdout_path: str
  stderr_path: str
  child_pid: int | None = None


class ExecutionHost(abc.ABC):
  """Abstract Windows execution substrate for CST Studio Suite."""

  os_family: str = "windows"
  transport: str = "local"
  is_fake: bool = False

  def join_path(self, *parts: str) -> str:
    return ntpath.join(*parts)

  @abc.abstractmethod
  def discover_install_roots(self) -> list[str]:
    """Returns sorted CST Studio Suite installation roots on this host."""

  def resolve_install_root(self, override: str = "") -> str:
    """Validates an explicit `install_dir` or picks the newest discovered root."""
    if override and override.strip():
      cand = override.strip()
      if not self.path_exists(cand):
        raise HostError(
            "INSTALL_DIR_NOT_FOUND",
            f"Explicit `install_dir` does not exist on target host: {cand!r}",
        )
      return cand
    return select_newest_install_root(self.discover_install_roots())

  def resolve_install_root_for_dry_run(
      self, override: str = ""
  ) -> tuple[str, bool]:
    """Resolves `install_dir` or falls back to `<CST_INSTALL_DIR>` for dry-run previews."""
    if override and override.strip():
      return self.resolve_install_root(override), True
    try:
      return self.resolve_install_root(""), True
    except HostError as exc:
      if exc.code == "INSTALL_ROOT_NOT_FOUND":
        return "<CST_INSTALL_DIR>", False
      raise

  @abc.abstractmethod
  def path_exists(self, path: str) -> bool:
    """Returns True if `path` exists on the target host."""

  @abc.abstractmethod
  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    """Probes OS, transport, install roots, and bundled Python paths."""

  def check_license_tcp_preflight(
      self,
      *,
      lic_spec: str = "",
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    """Runs a fast `<1.5s` FlexLM TCP reachability pre-check for this host."""
    del lic_spec, timeout_s, force, force_refresh
    return license_preflight.LicensePreflightResult(
        ok=True, suite="cst", skipped_reason="fake_host"
    )

  @abc.abstractmethod
  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    """Queries FlexNet seats via `lmutil lmstat` (truthful `verified_seats`)."""

  @abc.abstractmethod
  def create_work_dir(self, job_id: str) -> str:
    """Creates and returns an isolated per-job working directory."""

  @abc.abstractmethod
  def write_bytes(self, path: str, data: bytes) -> None:
    """Writes raw bytes to `path` on the target host."""

  def write_text(self, path: str, text: str) -> None:
    self.write_bytes(path, text.encode("utf-8"))

  @abc.abstractmethod
  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    """Reads up to `max_bytes` from `path` on the target host."""

  def read_text(self, path: str, max_bytes: int = 1024 * 1024) -> str:
    return self.read_bytes(path, max_bytes=max_bytes).decode(
        "utf-8", errors="replace"
    )

  def file_sha256(self, path: str) -> str:
    """Computes the lowercase hex SHA-256 of `path` on the target host."""
    data = self.read_bytes(path, max_bytes=64 * 1024 * 1024)
    return hashlib.sha256(data).hexdigest()

  @abc.abstractmethod
  def list_files(self, directory: str) -> list[dict[str, Any]]:
    """Lists regular files inside `directory` with sizes and relative paths."""

  @abc.abstractmethod
  def list_processes(self) -> list[dict[str, Any]]:
    """Returns running processes (`pid`, `name`, `command_line`)."""

  @abc.abstractmethod
  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      cwd: str = "",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    """Spawns a detached headless batch process or Session 1 GUI process."""

  @abc.abstractmethod
  def is_pid_running(self, pid: int) -> bool:
    """Returns True if `pid` is currently alive on the host."""

  @abc.abstractmethod
  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    """Terminates `pid` (and optional `child_pid` process tree)."""

  @abc.abstractmethod
  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    """Captures a top-level window PNG and classifies `screen_state`."""


# ---------------------------------------------------------------------------
# Win32 window capture + WM_CLOSE ('CST License Expiring' ONLY) helper script
# ---------------------------------------------------------------------------
_WIN32_CAPTURE_HELPER_PY = r"""
import ctypes, ctypes.wintypes, json, os, struct, sys, time, zlib

cfg = json.loads(sys.stdin.read())
seed_pids = {int(x) for x in (cfg.get("pid"), cfg.get("child_pid")) if x and int(x) > 0}
expected_title = str(cfg.get("expected_title") or "").strip().lower()
dismiss_warning = bool(cfg.get("dismiss_license_warning", True))
out_png = str(cfg["out_png"])
wait_sec = float(cfg.get("wait_sec", 30.0))

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32
WM_CLOSE = 0x0010
TH32CS_SNAPPROCESS = 0x00000002

class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.wintypes.WORD),
        ("biBitCount", ctypes.wintypes.WORD),
        ("biCompression", ctypes.wintypes.DWORD),
        ("biSizeImage", ctypes.wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.wintypes.DWORD),
        ("biClrImportant", ctypes.wintypes.DWORD),
    ]

def expand_tree_pids(seeds):
    tree = set(seeds)
    if not tree:
        return tree
    edges = []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap != ctypes.wintypes.HANDLE(-1).value:
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if kernel32.Process32First(snap, ctypes.byref(pe)):
            while True:
                edges.append((int(pe.th32ParentProcessID), int(pe.th32ProcessID)))
                if not kernel32.Process32Next(snap, ctypes.byref(pe)):
                    break
        kernel32.CloseHandle(snap)
    changed = True
    while changed:
        changed = False
        for ppid, cpid in edges:
            if ppid in tree and cpid not in tree:
                tree.add(cpid)
                changed = True
    return tree

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

def enum_visible_windows(target_pids):
    found = []
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        wpid = ctypes.wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        length = user32.GetWindowTextLengthW(hwnd)
        tbuf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, tbuf, length + 1)
        cbuf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cbuf, 256)
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w <= 8 or h <= 8:
            return True
        title = tbuf.value.strip()
        pid_match = (not target_pids) or (int(wpid.value) in target_pids)
        title_match = bool(expected_title and expected_title in title.lower())
        if pid_match or title_match:
            found.append({
                "hwnd": int(hwnd),
                "pid": int(wpid.value),
                "title": title,
                "class_name": cbuf.value.strip(),
                "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                "area": w * h,
            })
        return True
    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found

dismissed = []
chosen = None
deadline = time.monotonic() + max(1.0, wait_sec)
while time.monotonic() < deadline:
    tpids = expand_tree_pids(seed_pids)
    wins = enum_visible_windows(tpids)
    # Dismiss ONLY 'CST License Expiring' via WM_CLOSE; never click checkboxes!
    closed_any = False
    if dismiss_warning:
        for w in list(wins):
            if "cst license expiring" in w["title"].lower():
                user32.PostMessageW(ctypes.wintypes.HWND(w["hwnd"]), WM_CLOSE, 0, 0)
                dismissed.append({
                    "title": w["title"],
                    "hwnd": w["hwnd"],
                    "action": "PostMessageW(WM_CLOSE)",
                    "checkbox_touched": False,
                })
                closed_any = True
    if closed_any:
        time.sleep(0.6)
        continue
    non_expiring = [w for w in wins if "cst license expiring" not in w["title"].lower()]
    pool = non_expiring or wins
    if pool:
        if expected_title:
            titled = [w for w in pool if expected_title in w["title"].lower()]
            if titled:
                chosen = sorted(titled, key=lambda x: x["area"], reverse=True)[0]
                break
        with_title = [w for w in pool if w["title"]]
        chosen = sorted(with_title or pool, key=lambda x: x["area"], reverse=True)[0]
        if chosen["title"] or (time.monotonic() + 2.0 >= deadline):
            break
    time.sleep(0.5)

if chosen is None:
    print(json.dumps({"ok": False, "dismissed": dismissed}))
    sys.exit(0)

hwnd = ctypes.wintypes.HWND(chosen["hwnd"])
rect = chosen["rect"]
w = max(16, int(rect[2] - rect[0]))
h = max(16, int(rect[3] - rect[1]))

hdc = user32.GetWindowDC(hwnd)
memdc = gdi32.CreateCompatibleDC(hdc)
bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
old = gdi32.SelectObject(memdc, bmp)
ok_pw = user32.PrintWindow(hwnd, memdc, 2) or user32.PrintWindow(hwnd, memdc, 0)
if not ok_pw:
    scr_dc = user32.GetDC(0)
    gdi32.BitBlt(memdc, 0, 0, w, h, scr_dc, int(rect[0]), int(rect[1]), 0x00CC0020)
    user32.ReleaseDC(0, scr_dc)
bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
buf = ctypes.create_string_buffer(w * h * 4)
gdi32.GetDIBits(memdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
gdi32.SelectObject(memdc, old)
gdi32.DeleteObject(bmp)
gdi32.DeleteDC(memdc)
user32.ReleaseDC(hwnd, hdc)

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

def _chunk(tag, data):
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)
idat = zlib.compress(b"".join(rows), 6)
png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
with open(out_png, "wb") as fp:
    fp.write(png_bytes)

print(json.dumps({
    "ok": True,
    "window": chosen,
    "dismissed": dismissed,
    "saved": True,
    "size": len(png_bytes),
    "dimensions": [out_w, out_h],
}))
""".strip()


# ---------------------------------------------------------------------------
# FakeHost (hermetic in-memory backend for unit tests and CI)
# ---------------------------------------------------------------------------
class FakeHost(ExecutionHost):
  """Deterministic hermetic CST Windows host with zero external side effects."""

  os_family = "windows"
  transport = "fake"
  is_fake = True

  def __init__(
      self,
      *,
      license_ok: bool = True,
      foreign_processes: Sequence[Mapping[str, Any]] = (),
      spawn_handler: Callable[[Sequence[str], str, str], None] | None = None,
  ) -> None:
    self.license_ok = license_ok
    self.spawn_handler = spawn_handler
    self._temp_base = tempfile.mkdtemp(prefix="cst_fake_host_")
    self._next_pid = 41000
    self._processes: dict[int, dict[str, Any]] = {}
    self._foreign_processes: list[dict[str, Any]] = [
        dict(p) for p in foreign_processes
    ]
    self._pending_expiring_modal_pids: set[int] = set()
    self._feature_license_modal_pids: dict[int, str] = {}
    self._dismissed_modals_by_pid: dict[int, list[dict[str, Any]]] = {}

    self.install_roots = [
        r"C:\Program Files (x86)\CST Studio Suite Alpha",
        r"C:\Program Files (x86)\CST Studio Suite Beta",
    ]
    self._virtual_existing_dirs = set(self.install_roots)

  def cleanup(self) -> None:
    shutil.rmtree(self._temp_base, ignore_errors=True)

  def _normalize_temp_path(self, path: str) -> str:
    return path.replace("\\", "/") if path.startswith("/") else path

  def join_path(self, *parts: str) -> str:
    if parts and parts[0].startswith("/"):
      return os.path.join(*(p.replace("\\", "/") for p in parts))
    return super().join_path(*parts)

  def _map_virtual_to_local(self, vpath: str) -> pathlib.Path:
    norm_vpath = self._normalize_temp_path(vpath)
    p = pathlib.Path(norm_vpath)
    if p.exists() or norm_vpath.startswith(tempfile.gettempdir()):
      return p
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", vpath.strip("\\/"))
    return pathlib.Path(self._temp_base) / safe

  def discover_install_roots(self) -> list[str]:
    return list(self.install_roots)

  def path_exists(self, path: str) -> bool:
    if not path:
      return False
    norm = self._normalize_temp_path(path.strip())
    if norm in self._virtual_existing_dirs:
      return True
    for root in self.install_roots:
      if norm.lower().startswith(root.lower()):
        return True
    p = pathlib.Path(norm)
    if p.exists():
      return True
    return self._map_virtual_to_local(norm).exists()

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    info: dict[str, Any] = {
        "os_family": "windows",
        "host_platform": sys.platform,
        "cst_installed": bool(chosen),
        "transport": self.transport,
        "discovered_install_roots": list(self.install_roots),
        "selected_install_root": chosen,
        "bundled_python_exe": f"{chosen}\\Opera\\code\\bin\\python.exe",
        "python_cst_libraries": f"{chosen}\\AMD64\\python_cst_libraries",
        "design_environment_exe": (
            f"{chosen}\\AMD64\\CST DESIGN ENVIRONMENT_AMD64.exe"
        ),
        "lmutil_path": f"{chosen}\\License Manager\\lmutil.exe",
        "license_configured": self.license_ok,
        "com_progid": "CSTStudio.Application",
        "runtime_env_defaults": {
            "CST_INSTALL_DIR": chosen,
            "PYTHONPATH": f"{chosen}\\AMD64\\python_cst_libraries",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    }
    return info

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    if not self.license_ok:
      return {
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": "<redacted-license-endpoint>",
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
          "message": "lmstat query failed; seat counts are unverified.",
      }

    all_features: dict[str, dict[str, int]] = {
        "cst_design_env": {"issued": 8, "in_use": 1, "available": 7},
        "mws": {"issued": 8, "in_use": 1, "available": 7},
        "ds": {"issued": 8, "in_use": 1, "available": 7},
        "ems": {"issued": 4, "in_use": 0, "available": 4},
        "ps": {"issued": 2, "in_use": 0, "available": 2},
        "cs": {"issued": 4, "in_use": 0, "available": 4},
        "pcb_studio": {"issued": 4, "in_use": 0, "available": 4},
        "idem": {"issued": 4, "in_use": 0, "available": 4},
        "opera_fea": {"issued": 2, "in_use": 0, "available": 2},
    }
    if feature and feature.strip():
      key = feature.strip()
      matched = _match_requested_feature(all_features, key)
      filtered = {key: matched} if matched else {}
      return {
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": True,
          "verified_seats": True,
          "license_source": "<redacted-license-endpoint>",
          "features": filtered,
          "requested_feature": key,
          "feature_available": bool(matched and matched["available"] > 0),
          "total_seats": matched["issued"] if matched else 0,
          "in_use_seats": matched["in_use"] if matched else 0,
          "available_seats": matched["available"] if matched else 0,
      }
    return {
        "install_root": chosen,
        "lmutil_found": True,
        "lmstat_succeeded": True,
        "verified_seats": True,
        "license_source": "<redacted-license-endpoint>",
        "features": all_features,
        "requested_feature": None,
        "feature_available": True,
        "total_seats": sum(v["issued"] for v in all_features.values()),
        "in_use_seats": sum(v["in_use"] for v in all_features.values()),
        "available_seats": sum(v["available"] for v in all_features.values()),
    }

  def create_work_dir(self, job_id: str) -> str:
    wd = pathlib.Path(self._temp_base) / "jobs" / job_id
    wd.mkdir(parents=True, exist_ok=True)
    return str(wd)

  def write_bytes(self, path: str, data: bytes) -> None:
    norm_path = self._normalize_temp_path(path)
    p = pathlib.Path(norm_path)
    if not norm_path.startswith(self._temp_base) and not p.parent.exists():
      p = self._map_virtual_to_local(norm_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)

  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    norm_path = self._normalize_temp_path(path)
    p = pathlib.Path(norm_path)
    if not p.is_file():
      p = self._map_virtual_to_local(norm_path)
    if not p.is_file():
      raise HostError("FILE_NOT_FOUND", f"File does not exist: {path!r}")
    return p.read_bytes()[:max_bytes]

  def list_files(self, directory: str) -> list[dict[str, Any]]:
    norm_dir = self._normalize_temp_path(directory)
    d = pathlib.Path(norm_dir)
    if not d.is_dir():
      d = self._map_virtual_to_local(norm_dir)
    if not d.is_dir():
      return []
    items: list[dict[str, Any]] = []
    for p in sorted(d.rglob("*")):
      if p.is_file() and not p.name.startswith(".cst_"):
        items.append({
            "name": p.name,
            "rel_path": str(p.relative_to(d)),
            "path": str(p),
            "size_bytes": p.stat().st_size,
        })
    return items

  def list_processes(self) -> list[dict[str, Any]]:
    out = [dict(p) for p in self._foreign_processes]
    for pid, info in self._processes.items():
      if info["running"]:
        out.append({
            "pid": pid,
            "name": info["exe_name"],
            "command_line": " ".join(info["argv"]),
        })
    return out

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      cwd: str = "",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    del install_root, cwd, extra_env
    self._next_pid += 1
    pid = self._next_pid
    child_pid = pid + 10000 if mode == "gui" else None
    wd = pathlib.Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    stdout_p = wd / "stdout.log"
    stderr_p = wd / "stderr.log"
    rc_p = wd / ".cst_exit_code"
    exe_name = (
        ntpath.basename(argv[0]) if argv else "CST DESIGN ENVIRONMENT_AMD64.exe"
    )
    joined_low = " ".join(argv).lower()

    if mode == "gui":
      stdout_p.write_text(
          f"Launched Session 1 GUI {exe_name} (pid={pid}).\n", encoding="utf-8"
      )
      stderr_p.write_text("", encoding="utf-8")
      self._processes[pid] = {
          "running": True,
          "exe_name": exe_name,
          "argv": list(argv),
          "mode": "gui",
          "work_dir": str(wd),
          "child_pid": child_pid,
      }
      if "cst design environment" in exe_name.lower():
        self._pending_expiring_modal_pids.add(pid)
      if "-fest3d" in joined_low:
        self._feature_license_modal_pids[pid] = "No license for Fest3D found."
      elif "-spark3d" in joined_low:
        self._feature_license_modal_pids[pid] = "No license for Spark3D found."
      elif "-waspnet" in joined_low:
        self._feature_license_modal_pids[pid] = "WASP-NET unsupport license"
      elif "-antennamagus" in joined_low:
        self._feature_license_modal_pids[pid] = "Antenna Magus: Licence"
    else:
      stdout_lines = [f"Executed headless CST batch: {' '.join(argv)}"]
      low_exe = exe_name.lower()
      exit_code = 0

      if "idemmp_" in low_exe:
        # Real IdEM CLI returns exit code 1 on normal completion and -help,
        # and -1 on invalid flags like '-h'.
        if any(a.strip() == "-h" for a in argv[1:]):
          exit_code = -1
          stdout_lines.append("Unknown option -h; use -help.")
        else:
          exit_code = 1
          stdout_lines.append(f"{exe_name} completed (status=1).")
          for idx, tok in enumerate(argv):
            if tok == "-out" and idx + 1 < len(argv):
              out_target = pathlib.Path(argv[idx + 1])
              if not out_target.is_absolute():
                out_target = wd / out_target
              out_target.parent.mkdir(parents=True, exist_ok=True)
              if out_target.name.endswith(".cir"):
                out_target.write_text(
                    "* IdEM Macromodel Subcircuit\n"
                    ".subckt pkg_model p1 p2 gnd\n"
                    "R1 p1 p2 50.0\n"
                    "C1 p1 gnd 1.0e-13\n"
                    ".ends pkg_model\n",
                    encoding="utf-8",
                )
              else:
                out_target.write_bytes(
                    b"HDF5_IDEM_MACROMODEL_ORDER_6_PASSIVE\n"
                )
          idem_log = wd / "idem_run.log"
          idem_log.write_text(
              "IdEM Rational Fitting Summary\n"
              "Selected Order: 6\n"
              "RMS Error: 1.42e-04\n"
              "Max Deviation: 4.85e-04\n"
              "Passivity Status: PASSIVE (min singular margin = +2.1e-03)\n"
              "Causality Status: CAUSAL\n",
              encoding="utf-8",
          )
      else:
        # Synthesize Touchstone + packed DE\x03\x04 .cst + solver log.
        snp_file = wd / "result_2port.s2p"
        if not snp_file.exists():
          snp_file.write_text(
              "! CST Studio Suite Touchstone Export\n"
              "# GHz S MA R 50\n"
              "0.0  0.02 0.0   0.98 0.0   0.98 0.0   0.02 0.0\n"
              "1.0  0.04 -12.0 0.96 -25.0 0.96 -25.0 0.04 -12.0\n"
              "5.0  0.08 -30.0 0.92 -65.0 0.92 -65.0 0.08 -30.0\n",
              encoding="utf-8",
          )
        cst_file = wd / "synth_project.cst"
        if not cst_file.exists():
          cst_file.write_bytes(build_synthetic_cst_archive_bytes())
        log_file = wd / "solver.log"
        log_file.write_text(
            "CST Time Domain Solver Log\n"
            "Mesh cells: 24,800\n"
            "Steady state accuracy -40 dB reached.\n"
            "Total solver time: 1.4 s\n",
            encoding="utf-8",
        )

      if self.spawn_handler is not None:
        self.spawn_handler(argv, str(wd), mode)

      stdout_p.write_text("\n".join(stdout_lines) + "\n", encoding="utf-8")
      stderr_p.write_text("", encoding="utf-8")
      rc_p.write_text(f"{exit_code}\n", encoding="utf-8")
      self._processes[pid] = {
          "running": False,
          "exe_name": exe_name,
          "argv": list(argv),
          "mode": "headless",
          "work_dir": str(wd),
          "child_pid": None,
          "returncode": exit_code,
      }

    return SpawnedProcess(
        pid=pid,
        command=tuple(argv),
        work_dir=str(wd),
        stdout_path=str(stdout_p),
        stderr_path=str(stderr_p),
        child_pid=child_pid,
    )

  def is_pid_running(self, pid: int) -> bool:
    info = self._processes.get(pid)
    return bool(info and info.get("running"))

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    del child_pid
    info = self._processes.get(pid)
    if not info:
      return False
    was_running = bool(info.get("running"))
    info["running"] = False
    self._pending_expiring_modal_pids.discard(pid)
    return was_running or True

  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    info = self._processes.get(pid)
    dismissed: list[dict[str, Any]] = list(
        self._dismissed_modals_by_pid.get(pid, ())
    )

    if pid in self._pending_expiring_modal_pids:
      if dismiss_license_warning:
        self._pending_expiring_modal_pids.discard(pid)
        rec = {
            "title": "CST License Expiring",
            "hwnd": 90000 + pid,
            "action": "PostMessageW(WM_CLOSE)",
            "checkbox_touched": False,
        }
        dismissed.append(rec)
        self._dismissed_modals_by_pid[pid] = dismissed
      else:
        title = "CST License Expiring"
        return {
            "pid": pid,
            "child_pid": child_pid,
            "window_title": title,
            "class_name": "Qt51511QWindowIcon",
            "screen_state": classify_window_state(title, "Qt51511QWindowIcon"),
            "dismissed_modals": dismissed,
            "screenshot_path": self._write_fake_png(pid),
            "screenshot_bytes": 68,
            "dimensions": [640, 400],
        }

    if pid in self._feature_license_modal_pids:
      title = self._feature_license_modal_pids[pid]
    elif expected_title:
      title = expected_title
    elif info:
      title = f"CST Studio Suite - {info['exe_name']}"
    else:
      title = "CST Studio Suite"

    cls_name = "Qt51511QWindowIcon"
    png_path = self._write_fake_png(pid)
    png_size = pathlib.Path(png_path).stat().st_size
    return {
        "pid": pid,
        "child_pid": child_pid or (info["child_pid"] if info else None),
        "window_title": title,
        "class_name": cls_name,
        "screen_state": classify_window_state(title, cls_name),
        "dismissed_modals": dismissed,
        "screenshot_path": png_path,
        "screenshot_bytes": png_size,
        "dimensions": [1280, 720],
    }

  def _write_fake_png(self, pid: int) -> str:
    """Writes a minimal valid 2x2 PNG file for FakeHost screenshot tests."""
    cap_dir = pathlib.Path(self._temp_base) / "captures"
    cap_dir.mkdir(parents=True, exist_ok=True)
    out = cap_dir / f"window_{pid}.png"

    def _chunk(tag: bytes, payload: bytes) -> bytes:
      crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
      return (
          struct.pack(">I", len(payload))
          + tag
          + payload
          + struct.pack(">I", crc)
      )

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes.fromhex("00102030102030") * 2, 6)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )
    out.write_bytes(png)
    return str(out)


# ---------------------------------------------------------------------------
# LocalWindowsHost (when MCP server runs directly on a Windows workstation)
# ---------------------------------------------------------------------------
class LocalWindowsHost(ExecutionHost):
  """Executes CST Studio Suite commands directly on the local Windows host."""

  os_family = "windows"
  transport = "local_windows"

  def __init__(self, work_root: str = "") -> None:
    default_work_dir = os.path.join(tempfile.gettempdir(), "cst_mcp")
    self.work_root = (
        work_root
        or os.environ.get("CST_LOCAL_WORK_DIR", "").strip()
        or default_work_dir
    )

  def discover_install_roots(self) -> list[str]:
    roots: list[str] = []
    for env_key in ("CST_INSTALL_DIR", "CST_STUDIO_DIR"):
      val = os.environ.get(env_key, "").strip()
      if val and os.path.isdir(val):
        roots.append(val)
    for exe_name in (
        "CST DESIGN ENVIRONMENT_AMD64.exe",
        "CST DESIGN ENVIRONMENT.exe",
    ):
      found_exe = shutil.which(exe_name)
      if found_exe:
        cand = pathlib.Path(found_exe).resolve().parent
        if cand.name.lower() == "amd64":
          cand = cand.parent
        if cand.is_dir():
          roots.append(str(cand))
    search_bases: list[pathlib.Path] = []
    for env_k, fallback in (
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramFiles", r"C:\Program Files"),
    ):
      raw = os.environ.get(env_k, "").strip() or fallback
      p_base = pathlib.Path(raw)
      if p_base.is_dir() and p_base not in search_bases:
        search_bases.append(p_base)
    for extra_drive in ("D:\\Program Files (x86)", "D:\\Program Files"):
      p_base = pathlib.Path(extra_drive)
      if p_base.is_dir() and p_base not in search_bases:
        search_bases.append(p_base)
    for p_base in search_bases:
      for d in p_base.glob("CST Studio Suite*"):
        if d.is_dir() and (
            (d / "AMD64" / "CST DESIGN ENVIRONMENT_AMD64.exe").is_file()
            or (d / "Opera" / "code" / "bin" / "python.exe").is_file()
        ):
          roots.append(str(d))
    dedup = list(dict.fromkeys(roots))
    return sorted(dedup, key=natural_sort_key)

  def path_exists(self, path: str) -> bool:
    return bool(path and os.path.exists(path))

  @classmethod
  def _resolve_bundled_python(cls, install_root: str) -> str | None:
    """Resolves bundled CST Python (`Python\\python.exe` on 2026+, else Opera)."""
    if not install_root:
      return None
    root = install_root.rstrip("\\/")
    root_path = pathlib.Path(root)
    candidates = (
        (("Python", "python.exe"), f"{root}\\Python\\python.exe"),
        (
            ("Opera", "code", "bin", "python.exe"),
            f"{root}\\Opera\\code\\bin\\python.exe",
        ),
        (
            ("AMD64", "python", "python.exe"),
            f"{root}\\AMD64\\python\\python.exe",
        ),
    )
    for parts, win_str in candidates:
      if (root_path.joinpath(*parts)).is_file() or os.path.isfile(win_str):
        return win_str
    return f"{root}\\Opera\\code\\bin\\python.exe"

  def describe_environment(self, install_dir: str = "") -> dict[str, Any]:
    roots = self.discover_install_roots()
    chosen = (
        self.resolve_install_root(install_dir) if (install_dir or roots) else ""
    )
    info: dict[str, Any] = {
        "os_family": "windows",
        "host_platform": sys.platform,
        "cst_installed": bool(chosen),
        "transport": self.transport,
        "discovered_install_roots": roots,
        "selected_install_root": chosen or None,
        "bundled_python_exe": self._resolve_bundled_python(chosen),
        "python_cst_libraries": (
            f"{chosen}\\AMD64\\python_cst_libraries" if chosen else None
        ),
        "design_environment_exe": (
            f"{chosen}\\AMD64\\CST DESIGN ENVIRONMENT_AMD64.exe"
            if chosen
            else None
        ),
        "lmutil_path": (
            f"{chosen}\\License Manager\\lmutil.exe" if chosen else None
        ),
        "com_progid": "CSTStudio.Application",
    }
    return info

  def check_license_tcp_preflight(
      self,
      *,
      lic_spec: str = "",
      timeout_s: float = license_preflight.DEFAULT_TIMEOUT_S,
      force: bool = False,
      force_refresh: bool = False,
  ) -> license_preflight.LicensePreflightResult:
    return license_preflight.check_license_preflight(
        suite="cst",
        env_vars=CST_LICENSE_ENV_VARS,
        raw_spec=lic_spec,
        default_port=CST_DEFAULT_LICENSE_PORT,
        timeout_s=timeout_s,
        is_windows=True,
        force=force,
        force_refresh=force_refresh,
    )

  def check_license(
      self, feature: str = "", install_dir: str = ""
  ) -> dict[str, Any]:
    chosen = self.resolve_install_root(install_dir)
    lmutil = f"{chosen}\\License Manager\\lmutil.exe"
    lic_raw = ""
    for k in ("CSTD_LICENSE_FILE", "CST_LICENSE_FILE", "LM_LICENSE_FILE"):
      if os.environ.get(k, "").strip():
        lic_raw = os.environ[k].strip()
        break
    if not os.path.isfile(lmutil):
      return {
          "install_root": chosen,
          "lmutil_found": False,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic_raw) or None,
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
      }
    preflight = self.check_license_tcp_preflight(lic_spec=lic_raw)
    if not preflight.ok:
      return {
          "ok": False,
          "install_root": chosen,
          "lmutil_found": True,
          "lmstat_succeeded": False,
          "verified_seats": False,
          "license_source": scrub_license_endpoints(lic_raw) or None,
          "features": None,
          "requested_feature": feature or None,
          "feature_available": None,
          "total_seats": None,
          "in_use_seats": None,
          "available_seats": None,
          "message": preflight.error_message,
          **preflight.to_error_details(),
      }

    endpoints = [s.strip() for s in lic_raw.split(";") if s.strip()] or [""]
    feats: dict[str, dict[str, int]] = {}
    for ep in endpoints:
      argv = [lmutil, "lmstat"]
      if ep:
        argv.extend(["-c", ep])
      argv.extend(["-f", feature] if feature else ["-a"])
      try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=22.0, check=False
        )
        txt = f"{proc.stdout}\n{proc.stderr}"
        parsed = parse_lmstat_features(txt)
        if parsed:
          feats = parsed
          break
      except (subprocess.TimeoutExpired, OSError):
        continue

    ok = bool(feats)
    matched = _match_requested_feature(feats if ok else None, feature)
    return {
        "install_root": chosen,
        "lmutil_found": True,
        "lmstat_succeeded": ok,
        "verified_seats": ok,
        "license_source": scrub_license_endpoints(lic_raw) or None,
        "features": feats if ok else None,
        "requested_feature": feature or None,
        "feature_available": (
            bool(matched and matched["available"] > 0)
            if (ok and feature)
            else (True if ok else None)
        ),
        "total_seats": (
            (matched["issued"] if matched else 0)
            if (ok and feature)
            else (sum(v["issued"] for v in feats.values()) if ok else None)
        ),
        "in_use_seats": (
            (matched["in_use"] if matched else 0)
            if (ok and feature)
            else (sum(v["in_use"] for v in feats.values()) if ok else None)
        ),
        "available_seats": (
            (matched["available"] if matched else 0)
            if (ok and feature)
            else (sum(v["available"] for v in feats.values()) if ok else None)
        ),
    }

  def create_work_dir(self, job_id: str) -> str:
    wd = pathlib.Path(self.work_root) / job_id
    wd.mkdir(parents=True, exist_ok=True)
    return str(wd)

  def write_bytes(self, path: str, data: bytes) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)

  def read_bytes(self, path: str, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    p = pathlib.Path(path)
    if not p.is_file():
      raise HostError("FILE_NOT_FOUND", f"File does not exist: {path!r}")
    with p.open("rb") as fh:
      return fh.read(max_bytes)

  def list_files(self, directory: str) -> list[dict[str, Any]]:
    d = pathlib.Path(directory)
    if not d.is_dir():
      return []
    return [
        {
            "name": p.name,
            "rel_path": str(p.relative_to(d)),
            "path": str(p),
            "size_bytes": p.stat().st_size,
        }
        for p in sorted(d.rglob("*"))
        if p.is_file() and not p.name.startswith(".cst_")
    ]

  def list_processes(self) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "try { Get-CimInstance Win32_Process -ErrorAction Stop |"
                " Select-Object ProcessId,Name,CommandLine | ConvertTo-Json"
                " -Compress } catch { Get-Process | Select-Object"
                " Id,ProcessName | ConvertTo-Json -Compress }"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    raw = proc.stdout.strip()
    if not raw:
      return []
    parsed = json.loads(raw.splitlines()[-1])
    items = [parsed] if isinstance(parsed, dict) else list(parsed)
    out: list[dict[str, Any]] = []
    for item in items:
      if not isinstance(item, Mapping):
        continue
      raw_pid = item.get("ProcessId") or item.get("Id")
      if not raw_pid:
        continue
      pname = str(item.get("Name") or item.get("ProcessName") or "")
      cmdline = str(item.get("CommandLine") or pname)
      out.append({
          "pid": int(raw_pid),
          "name": pname if pname.lower().endswith(".exe") else f"{pname}.exe",
          "command_line": cmdline,
      })
    return out

  def spawn_process(
      self,
      argv: Sequence[str],
      *,
      work_dir: str,
      install_root: str = "",
      mode: str = "headless",
      cwd: str = "",
      extra_env: Mapping[str, str] | None = None,
  ) -> SpawnedProcess:
    root = install_root or self.resolve_install_root()
    wd = pathlib.Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    stdout_p = wd / "stdout.log"
    stderr_p = wd / "stderr.log"
    rc_p = wd / ".cst_exit_code"
    run_cwd = cwd or str(wd)

    env = dict(os.environ)
    cst_env = build_cst_runtime_env(
        root,
        extra_env=extra_env,
        existing_path=env.get("PATH", ""),
        existing_pythonpath=env.get("PYTHONPATH", ""),
    )
    env.update(cst_env)

    if mode == "gui":
      out_f = stdout_p.open("wb")
      err_f = stderr_p.open("wb")
      try:
        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            [str(a) for a in argv],
            cwd=run_cwd,
            env=env,
            stdout=out_f,
            stderr=err_f,
        )
      finally:
        out_f.close()
        err_f.close()
      return SpawnedProcess(
          pid=proc.pid,
          command=tuple(str(a) for a in argv),
          work_dir=str(wd),
          stdout_path=str(stdout_p),
          stderr_path=str(stderr_p),
      )

    py_exe = self._resolve_bundled_python(root) or ""
    if not py_exe or not os.path.isfile(py_exe):
      py_exe = sys.executable or "python"
    cfg_p = wd / ".cst_runner_cfg.json"
    runner_p = wd / ".cst_runner.py"
    cfg_p.write_text(
        json.dumps({
            "argv": [str(a) for a in argv],
            "cwd": run_cwd,
            "stdout": str(stdout_p),
            "stderr": str(stderr_p),
            "rc": str(rc_p),
            "env": cst_env,
        }),
        encoding="utf-8",
    )
    runner_p.write_text(
        "import json, os, subprocess, sys\ncfg = json.loads(open(sys.argv[1],"
        " 'r', encoding='utf-8').read())\nos.environ.update({k: str(v) for k, v"
        " in cfg['env'].items()})\nwith open(cfg['stdout'], 'wb') as out_f,"
        " open(cfg['stderr'], 'wb') as err_f:\n  p ="
        " subprocess.run(cfg['argv'], cwd=cfg['cwd'], stdout=out_f,"
        " stderr=err_f)\nwith open(cfg['rc'], 'w', encoding='utf-8') as rc_f:\n"
        "  rc_f.write(str(p.returncode) + '\\n')\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(  # pylint: disable=consider-using-with
        [py_exe, "-B", str(runner_p), str(cfg_p)],
        cwd=str(wd),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return SpawnedProcess(
        pid=proc.pid,
        command=tuple(str(a) for a in argv),
        work_dir=str(wd),
        stdout_path=str(stdout_p),
        stderr_path=str(stderr_p),
    )

  def is_pid_running(self, pid: int) -> bool:
    if pid <= 0:
      return False
    proc = subprocess.run(
        ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    return str(int(pid)) in proc.stdout

  def terminate_pid(self, pid: int, *, child_pid: int | None = None) -> bool:
    if pid <= 0:
      return False
    killed = False
    for target in (child_pid, pid):
      if target and int(target) > 0:
        r = subprocess.run(
            ["taskkill", "/PID", str(int(target)), "/T", "/F"],
            capture_output=True,
            timeout=15.0,
            check=False,
        )
        if r.returncode == 0:
          killed = True
    return killed

  def capture_window(
      self,
      pid: int,
      *,
      child_pid: int | None = None,
      expected_title: str = "",
      dismiss_license_warning: bool = True,
  ) -> dict[str, Any]:
    root = self.resolve_install_root()
    py_exe = self._resolve_bundled_python(root) or ""
    if not py_exe or not os.path.isfile(py_exe):
      py_exe = sys.executable or "python"
    out_png = str(
        pathlib.Path(self.work_root)
        / "captures"
        / f"capture_{int(pid)}_{int(time.time() * 1000)}.png"
    )
    payload = json.dumps({
        "pid": pid,
        "child_pid": child_pid,
        "expected_title": expected_title,
        "dismiss_license_warning": dismiss_license_warning,
        "out_png": out_png,
        "wait_sec": 30.0,
    })
    proc = subprocess.run(
        [py_exe, "-B", "-c", _WIN32_CAPTURE_HELPER_PY],
        input=payload,
        capture_output=True,
        text=True,
        timeout=45.0,
        check=False,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    res = json.loads(lines[-1]) if lines else {"ok": False}
    if not res.get("ok"):
      raise HostError(
          "WINDOW_NOT_FOUND",
          f"No visible top-level window found for PID {pid}.",
      )
    win = res["window"]
    title = str(win["title"])
    cls = str(win["class_name"])
    return {
        "pid": pid,
        "child_pid": int(win["pid"]),
        "window_title": title,
        "class_name": cls,
        "screen_state": classify_window_state(title, cls),
        "dismissed_modals": list(res.get("dismissed") or []),
        "screenshot_path": out_png if res.get("saved") else None,
        "screenshot_bytes": int(res.get("size", 0)),
        "dimensions": res.get("dimensions"),
    }


_MAKE_BRIDGE_HOST: Callable[[str], ExecutionHost] | None = None




# ---------------------------------------------------------------------------
# HostRouter
# ---------------------------------------------------------------------------
class HostRouter:
  """Selects the Windows `ExecutionHost` per request `(target, host)`."""

  def __init__(
      self,
      *,
      default_host: ExecutionHost | None = None,
      fake_mode: bool | None = None,
  ) -> None:
    env_fake = any(
        os.environ.get(k, "").strip().lower() in ("1", "true", "yes")
        for k in ("CST_MCP_FAKE_HOST", "MCP_FAKE_HOST")
    )
    self._fake_mode = env_fake if fake_mode is None else bool(fake_mode)
    self._default_host = default_host
    self._fake_win = FakeHost()

  @property
  def is_fake_mode(self) -> bool:
    return self._fake_mode or bool(
        self._default_host is not None and self._default_host.is_fake
    )

  def select(self, target: str = "auto", host: str = "") -> ExecutionHost:
    """Returns the Windows execution host matching `target`."""
    norm_target = (target or "auto").strip().lower()
    if norm_target == "auto":
      env_t = os.environ.get("CST_MCP_TARGET", "").strip().lower()
      if env_t in ("windows", "local", "remote"):
        norm_target = env_t

    if norm_target == "linux":
      raise HostError(
          "UNSUPPORTED_OS_TARGET",
          "CST Studio Suite MCP supports Windows execution only (`local`,"
          " `remote`, `windows`, or `auto`); `target='linux'` is not"
          " supported.",
      )

    if norm_target not in ("auto", "windows", "local", "remote"):
      raise HostError(
          "INVALID_TARGET",
          f"Unsupported target {target!r}; expected 'auto', 'windows',"
          " 'local', or 'remote'.",
      )

    if host and host.strip():
      host = validate_host_alias(host)

    if self._default_host is not None and not host.strip():
      return self._default_host

    if self._fake_mode:
      return self._fake_win

    if _MAKE_BRIDGE_HOST is None:
      if norm_target == "remote" or host.strip():
        raise HostError(
            "REMOTE_HOST_UNAVAILABLE",
            "Remote Windows execution is unavailable in local-only mode.",
            suggestion=(
                "Use target='auto' or target='local' on a local Windows host"
                " with CST Studio Suite installed."
            ),
        )
      return LocalWindowsHost()

    if norm_target == "remote":
      return _MAKE_BRIDGE_HOST(host)

    if sys.platform == "win32" and not host.strip():
      return LocalWindowsHost()
    return _MAKE_BRIDGE_HOST(host)
