"""Local Win32 window state watcher for graceful AEDT close detection.

Runs strictly for verified local AEDT sessions on Windows; skipped on POSIX
hosts and on remote or tunneled gRPC targets so remote PIDs are never polled
against local windows.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import dataclasses
import importlib
import os
import subprocess
import threading

BUSY_DIALOG_TEXT = (
    "being used by another application, script or extension wizard"
)


@dataclasses.dataclass(frozen=True)
class WindowState:
  """Snapshot of an AEDT process's Win32 main window and busy modal state."""

  main_visible: bool
  busy_dialog: bool


def is_local_aedt_pid(pid: int) -> bool:
  """Verifies on Windows that `pid` belongs to a local `ansysedt.exe` process."""
  if os.name != "nt" or pid <= 0:
    return False
  try:
    psutil_mod = importlib.import_module("psutil")
    proc = psutil_mod.Process(pid)
    return str(proc.name()).lower() in {"ansysedt.exe", "ansysedt"}
  except ImportError:
    pass
  except Exception:  # pylint: disable=broad-exception-caught
    return False

  try:
    proc = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=3.0,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return "ansysedt" in (proc.stdout or "").lower()
  except (OSError, subprocess.SubprocessError):
    return False


def get_aedt_window_state(pid: int) -> WindowState:
  """Queries Win32 top-level and child windows for local process `pid`."""
  if os.name != "nt":
    return WindowState(False, False)

  wintypes = importlib.import_module("ctypes.wintypes")
  windll = getattr(ctypes, "windll")
  winfunctype = getattr(ctypes, "WINFUNCTYPE")
  user32 = windll.user32
  main_visible = False
  busy_dialog = False
  callback_type = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

  def _window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value

  @callback_type
  def _child_cb(hwnd: int, unused_lparam: int) -> bool:
    nonlocal busy_dialog
    del unused_lparam
    if BUSY_DIALOG_TEXT in _window_text(hwnd):
      busy_dialog = True
    return True

  @callback_type
  def _top_cb(hwnd: int, unused_lparam: int) -> bool:
    nonlocal main_visible, busy_dialog
    del unused_lparam
    owner = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    if owner.value != pid:
      return True
    text = _window_text(hwnd)
    if BUSY_DIALOG_TEXT in text:
      busy_dialog = True
    if user32.IsWindowVisible(hwnd) and "Electronics Desktop" in text:
      main_visible = True
    user32.EnumChildWindows(hwnd, _child_cb, 0)
    return True

  user32.EnumWindows(_top_cb, 0)
  return WindowState(main_visible, busy_dialog)


class AedtCloseWatcher:
  """Polls a verified local Windows AEDT PID for user close intent."""

  def __init__(
      self,
      *,
      session_pid: Callable[[], int | None],
      on_close_intent: Callable[[str], None],
      is_local_target: Callable[[], bool] = lambda: True,
      pid_validator: Callable[[int], bool] | None = None,
      window_state: Callable[[int], WindowState] = get_aedt_window_state,
      poll_interval: float = 0.2,
  ) -> None:
    """Initializes the close watcher."""
    self._session_pid = session_pid
    self._on_close_intent = on_close_intent
    self._is_local_target = is_local_target
    self._pid_validator = pid_validator
    self._window_state = window_state
    self._poll_interval = poll_interval
    self._seen_pid: int | None = None
    self._verified_local = False
    self._seen_main_window = False
    self._triggered = False
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None

  def poll_once(self) -> None:
    """Executes one poll iteration when bound to a local target."""
    if self._triggered:
      return
    if not self._is_local_target():
      self._seen_pid = None
      self._seen_main_window = False
      return
    pid = self._session_pid()
    if pid is None:
      self._seen_pid = None
      self._seen_main_window = False
      return
    if pid != self._seen_pid:
      self._seen_pid = pid
      self._seen_main_window = False
      if self._pid_validator is not None:
        self._verified_local = self._pid_validator(pid)
      elif self._window_state is get_aedt_window_state:
        self._verified_local = is_local_aedt_pid(pid)
      else:
        self._verified_local = True

    if not self._verified_local:
      return

    state = self._window_state(pid)
    if state.busy_dialog:
      self._trigger("busy_dialog")
    elif state.main_visible:
      self._seen_main_window = True
    elif self._seen_main_window:
      self._trigger("main_window_closed")

  def start(self) -> None:
    """Starts the background watcher thread when running on Windows."""
    if os.name != "nt" or self._thread is not None:
      return
    self._thread = threading.Thread(
        target=self._run,
        name="aedt-close-watcher",
        daemon=True,
    )
    self._thread.start()

  def stop(self) -> None:
    """Stops the background watcher thread."""
    self._stop.set()
    if (
        self._thread is not None
        and self._thread is not threading.current_thread()
    ):
      self._thread.join(timeout=1.0)

  def _run(self) -> None:
    while not self._stop.wait(self._poll_interval):
      try:
        self.poll_once()
      except Exception:  # pylint: disable=broad-exception-caught
        continue

  def _trigger(self, reason: str) -> None:
    self._triggered = True
    self._on_close_intent(reason)


CloseWatcher = AedtCloseWatcher
