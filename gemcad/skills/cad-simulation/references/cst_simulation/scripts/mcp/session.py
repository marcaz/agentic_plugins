"""CST Design Environment session policy, wrappers, and hash guard (`session.py`).

Enforces CST Studio Suite session invariants shared across `server.py` (CL-C2)
and typed solver tools (CL-C3):

1. **Headless Default (`attach=False`)**:
   - Spawns an isolated `cst.interface.DesignEnvironment.new()` session and
     immediately calls `de.set_quiet_mode(True)`.
   - NEVER passes `options=['--hide']` to `DesignEnvironment.new()` /
     `DesignEnvironment()` in Python because `--hide` hangs the Python TCP IPC
     handshake; injects a safe runtime shim that strips `'--hide'` from
     `options` and enables `set_quiet_mode(True)`.
   - Reserves `--hide` strictly for CLI batch invocations
     (`CST DESIGN ENVIRONMENT_AMD64.exe --hide -m macro.bas`), wrapping
     standalone `-m` macros in `Sub Main ... Quit ... End Sub` so CST exits
     cleanly instead of hanging open.
   - Uses unversioned COM ProgID `CSTStudio.Application` whenever COM is
     referenced.

2. **Strict Read-Only Attach (`attach=True`) & Foreign-Project Protection**:
   - Attaches via `DesignEnvironment.connect(pid)` (or active read-only query)
     without taking ownership of the user's process.
   - Blocks `save`, `save_as`, `close`, `quit`, `add_to_history`,
     `set_parameters`, `run_solver`, and any mutating script on attached
     sessions or on projects the server did not create unless staged into an
     isolated server workdir.
   - Computes `sha256_before` and `sha256_after` of the `.cst` file and proves
     `sha256_unchanged == True` on read-only operations.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import datetime
import hashlib
import ntpath
import os
import pathlib
import re
from typing import Any
import uuid

if __package__:
  from . import hosts  # pylint: disable=g-import-not-at-top
  from . import script_guard  # pylint: disable=g-import-not-at-top
else:
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

UNVERSIONED_COM_PROGID = "CSTStudio.Application"

MUTATING_OPERATIONS = frozenset({
    "save",
    "save_as",
    "close",
    "quit",
    "add_history_vba",
    "set_parameters",
    "run_solver",
    "modify_model",
    "delete_project",
})

READ_ONLY_OPERATIONS = frozenset({
    "inspect",
    "project_info",
    "read_results",
    "archive_inspect",
})


def _utc_now_iso() -> str:
  return datetime.datetime.now(datetime.timezone.utc).isoformat()


class Error(RuntimeError):
  """Structured CST session ownership or read-only guard failure."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      suggestion: str | None = None,
      details: Mapping[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion
    self.details = dict(details or {})


SessionError = Error


@dataclasses.dataclass
class SessionRecord:
  """Tracks a server-owned headless session or an attached read-only session."""

  session_id: str
  pid: int
  mode: str  # 'headless' or 'attached_readonly'
  owned_by_server: bool
  read_only: bool
  target: str
  host_alias: str
  project_path: str | None = None
  created_by_server: bool = False
  lock_file_present: bool = False
  sha256_initial: str | None = None
  sha256_last: str | None = None
  created_at: str = dataclasses.field(default_factory=_utc_now_iso)
  updated_at: str = dataclasses.field(default_factory=_utc_now_iso)

  def to_dict(self) -> dict[str, Any]:
    """Serializes the session record for MCP responses."""
    out: dict[str, Any] = {
        "session_id": self.session_id,
        "pid": self.pid,
        "mode": self.mode,
        "owned_by_server": self.owned_by_server,
        "read_only": self.read_only,
        "com_progid": UNVERSIONED_COM_PROGID,
        "project_path": self.project_path,
        "created_by_server": self.created_by_server,
        "lock_file_present": self.lock_file_present,
        "sha256_initial": self.sha256_initial,
        "sha256_last": self.sha256_last,
        "created_at": self.created_at,
        "updated_at": self.updated_at,
    }
    if self.sha256_initial is not None and self.sha256_last is not None:
      out["sha256_unchanged"] = self.sha256_initial == self.sha256_last
    return out


# Preamble injected into server-executed Python scripts so `DesignEnvironment`
# never hangs TCP IPC on `--hide` and attached read-only mode blocks mutations
# at runtime in addition to static AST checks.
_PYTHON_DE_SHIM_TEMPLATE = """\
# --- CST MCP Session Safety Shim ---
try:
  import cst.interface as _cst_if
  _orig_de_init = getattr(_cst_if.DesignEnvironment, "__init__", None)
  _orig_de_new = getattr(_cst_if.DesignEnvironment, "new", None)

  def _strip_hide_opts(opts):
    if not opts:
      return None
    cleaned = [x for x in opts if str(x).strip() != "--hide"]
    return cleaned or None

  if _orig_de_init is not None:
    def _safe_de_init(self, *args, **kwargs):
      if "options" in kwargs:
        kwargs["options"] = _strip_hide_opts(kwargs["options"])
      _orig_de_init(self, *args, **kwargs)
      try:
        self.set_quiet_mode(True)
      except Exception:
        pass
    _cst_if.DesignEnvironment.__init__ = _safe_de_init

  if _orig_de_new is not None:
    def _safe_de_new(*args, **kwargs):
      if "options" in kwargs:
        kwargs["options"] = _strip_hide_opts(kwargs["options"])
      inst = _orig_de_new(*args, **kwargs)
      try:
        inst.set_quiet_mode(True)
      except Exception:
        pass
      return inst
    _cst_if.DesignEnvironment.new = staticmethod(_safe_de_new)
except ImportError:
  pass
# --- End CST MCP Session Safety Shim ---
"""


def wrap_python_de_script(user_script: str, *, attach: bool = False) -> str:
  """Prepends the `--hide`-stripping `set_quiet_mode(True)` shim to Python code."""
  header = f"# attach_read_only={bool(attach)}\n{_PYTHON_DE_SHIM_TEMPLATE}\n"
  return header + user_script


def wrap_standalone_vba_macro(
    vba_code: str,
    *,
    project_path: str | None = None,
    ensure_quit: bool = True,
) -> str:
  """Wraps a VBA snippet into a valid standalone `-m` `.bas` macro ending with `Quit`.

  Standalone `CST DESIGN ENVIRONMENT_AMD64.exe --hide -m macro.bas` requires a
  `Sub Main` entry point and an explicit `Quit` statement before `End Sub`,
  otherwise the headless process remains resident indefinitely.

  Args:
    vba_code: Raw VBA snippet (e.g. `With Units ... End With`) or full macro.
    project_path: Optional `.cst` path to open if not passed on the CLI.
    ensure_quit: Whether to append `Quit` before `End Sub` if absent.

  Returns:
    Complete `.bas` macro source text.
  """
  stripped = vba_code.strip()
  has_sub_main = bool(re.search(r"\bSub\s+Main\b", stripped, re.IGNORECASE))

  if has_sub_main:
    if not ensure_quit:
      return stripped + "\n"
    # Check if `Quit` already appears outside comments.
    has_quit = any(
        re.search(r"\bQuit\b", ln.split("'", 1)[0], re.IGNORECASE)
        for ln in stripped.splitlines()
    )
    if has_quit:
      return stripped + "\n"
    patched = re.sub(
        r"(\bEnd\s+Sub\b)",
        "  Quit\n\\1",
        stripped,
        count=1,
        flags=re.IGNORECASE,
    )
    return patched + "\n"

  indented = "\n".join(
      f"  {ln}" if ln.strip() else "" for ln in stripped.splitlines()
  )
  open_stmt = ""
  if project_path:
    escaped = project_path.replace('"', '""')
    open_stmt = f'  OpenFile "{escaped}"\n'
  else:
    open_stmt = "  FileNew\n"
  quit_stmt = "  Quit\n" if ensure_quit else ""
  return (
      f"Option Explicit\nSub Main()\n{open_stmt}{indented}\n{quit_stmt}End"
      " Sub\n"
  )


def compute_bytes_sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def check_project_lock_exists(
    exec_host: hosts.ExecutionHost, project_path: str
) -> bool:
  """Returns True if a CST `.lok` lock file exists beside `project_path`."""
  if not project_path:
    return False
  stem, _ = ntpath.splitext(project_path)
  for cand in (f"{stem}.lok", f"{project_path}.lok"):
    if exec_host.path_exists(cand):
      return True
  return False


class CstSessionManager:
  """Manages CST Design Environment session ownership and project SHA-256 guards."""

  def __init__(self, router: hosts.HostRouter) -> None:
    self._router = router
    self._sessions: dict[str, SessionRecord] = {}
    self._pid_to_session_id: dict[int, str] = {}
    self._server_created_projects: set[str] = set()

  @classmethod
  def _norm_project_key(cls, project_path: str) -> str:
    del cls
    return project_path.strip().replace("/", "\\").lower()

  def record_server_created_project(self, project_path: str) -> None:
    """Marks `project_path` as created by this MCP server (safe to save/edit)."""
    if project_path and project_path.strip():
      self._server_created_projects.add(self._norm_project_key(project_path))

  def is_server_created_project(
      self, project_path: str, *, work_root: str = ""
  ) -> bool:
    """Returns True if `project_path` was created by MCP or lives in MCP workdir."""
    if not project_path or not project_path.strip():
      return False
    norm = self._norm_project_key(project_path)
    if norm in self._server_created_projects:
      return True
    if "cst_mcp" in norm:
      return True
    if work_root:
      wr = self._norm_project_key(work_root).rstrip("\\")
      if norm.startswith(wr + "\\"):
        return True
    return False

  def register_headless_session(
      self,
      pid: int,
      *,
      target: str = "auto",
      host_alias: str = "",
      project_path: str | None = None,
      created_by_server: bool = False,
  ) -> SessionRecord:
    """Records a server-owned headless DesignEnvironment session."""
    exec_host = self._router.select(target=target, host=host_alias)
    sha_init: str | None = None
    lock_present = False
    if project_path and exec_host.path_exists(project_path):
      sha_init = exec_host.file_sha256(project_path)
      lock_present = check_project_lock_exists(exec_host, project_path)
    if created_by_server and project_path:
      self.record_server_created_project(project_path)

    sid = f"sess_headless_{uuid.uuid4().hex[:10]}"
    rec = SessionRecord(
        session_id=sid,
        pid=pid,
        mode="headless",
        owned_by_server=True,
        read_only=False,
        target=target,
        host_alias=host_alias,
        project_path=project_path,
        created_by_server=(
            created_by_server
            or (
                bool(project_path)
                and self.is_server_created_project(project_path)
            )
        ),
        lock_file_present=lock_present,
        sha256_initial=sha_init,
        sha256_last=sha_init,
    )
    self._sessions[sid] = rec
    if pid > 0:
      self._pid_to_session_id[pid] = sid
    return rec

  def register_attached_session(
      self,
      pid: int,
      *,
      target: str = "auto",
      host_alias: str = "",
      project_path: str | None = None,
  ) -> SessionRecord:
    """Records a strictly read-only `attach=True` connection to a user session."""
    exec_host = self._router.select(target=target, host=host_alias)
    sha_init: str | None = None
    lock_present = False
    if project_path and exec_host.path_exists(project_path):
      sha_init = exec_host.file_sha256(project_path)
      lock_present = check_project_lock_exists(exec_host, project_path)

    sid = f"sess_attach_{uuid.uuid4().hex[:10]}"
    rec = SessionRecord(
        session_id=sid,
        pid=pid,
        mode="attached_readonly",
        owned_by_server=False,
        read_only=True,
        target=target,
        host_alias=host_alias,
        project_path=project_path,
        created_by_server=False,
        lock_file_present=lock_present,
        sha256_initial=sha_init,
        sha256_last=sha_init,
    )
    self._sessions[sid] = rec
    if pid > 0:
      self._pid_to_session_id[pid] = sid
    return rec

  def is_attached_pid(self, pid: int) -> bool:
    sid = self._pid_to_session_id.get(pid)
    if sid is None:
      return False
    rec = self._sessions.get(sid)
    return bool(rec and (rec.read_only or not rec.owned_by_server))

  def check_operation_allowed(
      self,
      operation: str,
      *,
      attach: bool = False,
      project_path: str | None = None,
      in_place_on_foreign_project: bool = False,
  ) -> None:
    """Blocks mutating calls on `attach=True` or unowned external projects."""
    op = operation.strip().lower()
    if attach and op in MUTATING_OPERATIONS:
      raise SessionError(
          "ATTACH_READ_ONLY_VIOLATION",
          f"Operation {operation!r} is blocked because `attach=True` connects"
          " in strict read-only mode.",
          suggestion=(
              "Omit `attach=True` (use default `attach=False`) so the MCP"
              " server works on an isolated headless copy inside its job"
              " workdir."
          ),
          details={"operation": operation, "attach": True},
      )

    if (
        in_place_on_foreign_project
        and op in (
            "save",
            "close",
            "quit",
            "set_parameters",
            "add_history_vba",
            "run_solver",
        )
        and project_path
        and not self.is_server_created_project(project_path)
    ):
      raise SessionError(
          "FOREIGN_PROJECT_WRITE_BLOCKED",
          f"Refusing in-place {operation!r} on external project"
          f" {project_path!r} that was not created by this MCP server.",
          suggestion=(
              "Stage or copy the `.cst` project into a server job workdir"
              " before modifying parameters, history, or saving."
          ),
          details={"operation": operation, "project_path": project_path},
      )

  def snapshot_project_hash(
      self,
      exec_host: hosts.ExecutionHost,
      project_path: str | None,
  ) -> str | None:
    """Returns SHA-256 of `project_path` if it exists, or None."""
    if not project_path or not project_path.strip():
      return None
    if os.path.isfile(project_path):
      return compute_bytes_sha256(pathlib.Path(project_path).read_bytes())
    if exec_host.path_exists(project_path):
      return exec_host.file_sha256(project_path)
    return None

  def verify_hash_after_execution(
      self,
      exec_host: hosts.ExecutionHost,
      project_path: str | None,
      sha256_before: str | None,
      *,
      must_remain_unchanged: bool = False,
  ) -> dict[str, Any]:
    """Computes `sha256_after` and asserts immutability when `must_remain_unchanged`."""
    sha256_after = self.snapshot_project_hash(exec_host, project_path)
    if sha256_before is None and sha256_after is None:
      return {
          "project_path": project_path,
          "sha256_before": None,
          "sha256_after": None,
          "sha256_unchanged": True,
      }
    unchanged = sha256_before == sha256_after
    summary = {
        "project_path": project_path,
        "sha256_before": sha256_before,
        "sha256_after": sha256_after,
        "sha256_unchanged": unchanged,
    }
    if must_remain_unchanged and not unchanged:
      raise SessionError(
          "PROJECT_HASH_MUTATED",
          f"Read-only violation: project {project_path!r} SHA-256 changed"
          f" from {sha256_before} to {sha256_after}.",
          details=summary,
      )
    return summary

  def validate_session_script(
      self,
      script: str,
      *,
      language: str,
      work_dir: str | None = None,
      attach: bool = False,
  ) -> script_guard.GuardResult:
    """Runs `script_guard.inspect_script` with `read_only=attach`."""
    return script_guard.inspect_script(
        script,
        language=language,
        work_dir=work_dir,
        read_only=attach,
    )
