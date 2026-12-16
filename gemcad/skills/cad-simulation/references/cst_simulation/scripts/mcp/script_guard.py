"""Static AST and lexical safety guard for CST Studio Suite scripts (`script_guard.py`).

Every script or command submitted through `run_app_script`, `add_history_vba`,
or `session.py` passes through `inspect_script` / `inspect_cli_args` before
execution:

- Enforces a 64 KB (`65,536` bytes) payload cap.
- Blocks shell execution, COM/ActiveX escape hatches (`CreateObject`,
  `GetObject`, `win32com`), Win32 `Declare Function/Sub`, `SendKeys`,
  registry mutations, network/UNC sockets, process termination (`taskkill`,
  `Stop-Process`), and license tampering (`CSTD_LICENSE_FILE`,
  `CST_LICENSE_FILE`, `LM_LICENSE_FILE`, `lmdown`, `lmremove`).
- Blocks destructive file operations (`Kill`, `RmDir`, `shutil.rmtree`,
  `os.remove`, `Open ... For Output`) outside the tokenized job workdir, path
  traversal (`..`), and sensitive system paths.
- Enforces CST-specific invariants:
  * Balanced `With ... End With` blocks in VBA (ignoring comments and strings).
  * Blocks persistent 3D/model edits that bypass `add_to_history` (e.g.
    `execute_vba_code` mutating geometry/ports/solvers in Python, or standalone
    `Sub Main` saving geometry mutations without `AddToHistory`).
  * Blocks versioned COM ProgIDs (`CSTStudio.Application.<digits>`), requiring
    unversioned `CSTStudio.Application`.
  * Enforces strict read-only inspection when `read_only=True` (`attach=True`),
    blocking `save`, `close`, `quit`, `add_to_history`, parameter updates, and
    solver launches.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import dataclasses
import ntpath
import posixpath
import re
import shlex
from typing import Any

MAX_SCRIPT_BYTES = 65_536

SUPPORTED_LANGUAGES = frozenset({
    "python",
    "vba",
    "bas",
    "mcs",
    "saxbasic",
    "spice",
    "netlist",
    "cir",
    "cli",
})

_PY_BLOCKED_IMPORTS = frozenset({
    "antigravity",
    "asyncio.subprocess",
    "cffi",
    "ctypes",
    "ensurepip",
    "ftplib",
    "http",
    "importlib",
    "msvcrt",
    "multiprocessing",
    "pip",
    "poplib",
    "pty",
    "requests",
    "smtplib",
    "socket",
    "socketserver",
    "ssl",
    "subprocess",
    "telnetlib",
    "urllib",
    "urllib3",
    "venv",
    "webbrowser",
    "win32api",
    "win32com",
    "win32con",
    "win32gui",
    "win32process",
    "winreg",
    "winsound",
    "xmlrpc",
})

_PY_BLOCKED_BUILTINS = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "eval",
    "exec",
    "input",
})

_PY_BLOCKED_DUNDERS = frozenset({
    "__bases__",
    "__builtins__",
    "__closure__",
    "__code__",
    "__dict__",
    "__globals__",
    "__loader__",
    "__mro__",
    "__spec__",
    "__subclasses__",
})

_OS_BLOCKED_ATTRS = frozenset({
    "chmod",
    "chown",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "fork",
    "forkpty",
    "kill",
    "killpg",
    "link",
    "popen",
    "putenv",
    "setgid",
    "setuid",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "startfile",
    "symlink",
    "system",
    "unsetenv",
})

_OS_FS_MUTATING_ATTRS = frozenset({
    "mkdir",
    "makedirs",
    "remove",
    "removedirs",
    "rename",
    "renames",
    "replace",
    "rmdir",
    "unlink",
})

_SHUTIL_MUTATING_ATTRS = frozenset({
    "copy",
    "copy2",
    "copyfile",
    "copytree",
    "move",
    "rmtree",
})

_PATH_MUTATING_METHODS = frozenset({
    "mkdir",
    "open",
    "rename",
    "replace",
    "rmdir",
    "touch",
    "unlink",
    "write_bytes",
    "write_text",
})

_PY_READONLY_BLOCKED_METHODS = frozenset({
    "add_to_history",
    "execute_vba_code",
    "save",
    "save_as",
    "close",
    "quit",
    "new_mws",
    "new_ds",
    "start_solver",
    "abort_solver",
})

_LICENSE_ENV_NAMES = frozenset({
    "CSTD_LICENSE_FILE",
    "CST_LICENSE_FILE",
    "LM_LICENSE_FILE",
    "VENDOR_LICENSE_FILE",
})

_SENSITIVE_SYSTEM_PREFIXES = (
    "/bin/",
    "/boot/",
    "/dev/",
    "/etc/",
    "/proc/",
    "/root/",
    "/sbin/",
    "/sys/",
    "/usr/sbin/",
    "/var/run/",
    "c:/programdata/microsoft",
    "c:/users/default",
    "c:/windows",
)

_SENSITIVE_SUBSTRINGS = (
    "/.gnupg",
    "/.ssh",
    "\\appdata\\roaming\\microsoft\\credentials",
    "\\system32\\",
    "\\system32\\config\\sam",
    "\\syswow64\\",
    "id_ed25519",
    "id_rsa",
    "ntuser.dat",
)

_VERSIONED_COM_PROGID_RE = re.compile(
    r"\bCSTStudio\.Application\.\d+\b", re.IGNORECASE
)

_VBA_GEOMETRY_CREATE_RE = re.compile(
    r"\bWith\s+(?:Brick|Cylinder|Sphere|Cone|Torus|ECylinder|Extrude|Rotate|"
    r"Loft|Solid|Boolean|Transform|Material|Layer|Port|DiscretePort|"
    r"DiscreteFacePort|WaveguidePort|LumpedElement|Boundary|Background|Mesh|"
    r"MeshSettings|Solver|FDSolver|EigenmodeSolver|IESolver|AsymptoticSolver|"
    r"Monitor|FieldMonitor)\b"
    r"|\b(?:Brick|Cylinder|Sphere|Cone|Torus|ECylinder|Extrude|Rotate|Loft|"
    r"Solid|Boolean|Transform|Material|Layer|Port|DiscretePort|"
    r"DiscreteFacePort|WaveguidePort)\s*\.\s*(?:Reset|Create|Modify|Delete|"
    r"Name)\b"
    r"|\b(?:StoreParameter|StoreDoubleParameter|MakeSureParameterExists|"
    r"DeleteParameter|ChangeSolverType)\b",
    re.IGNORECASE,
)

_VBA_DANGEROUS_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "VBA_SHELL_EXEC",
        re.compile(
            r"\b(?:Shell|ShellExecute)\b|WScript\.Shell",
            re.IGNORECASE,
        ),
        "VBA shell process execution (`Shell` / `WScript.Shell`) is forbidden.",
    ),
    (
        "VBA_COM_OBJECT",
        re.compile(r"\b(?:CreateObject|GetObject)\s*\(", re.IGNORECASE),
        "Arbitrary COM automation (`CreateObject` / `GetObject`) is forbidden.",
    ),
    (
        "VBA_WIN32_DECLARE",
        re.compile(
            r"\bDeclare\s+(?:PtrSafe\s+)?(?:Function|Sub)\b", re.IGNORECASE
        ),
        "Win32 DLL `Declare Function/Sub` imports are forbidden in VBA.",
    ),
    (
        "VBA_SENDKEYS",
        re.compile(r"\bSendKeys\b", re.IGNORECASE),
        "Synthetic UI keystroke injection (`SendKeys`) is forbidden.",
    ),
    (
        "VBA_DESTRUCTIVE_FILE_OP",
        re.compile(
            r"(?:^|[:\s])\b(?:Kill|RmDir)\b|\b(?:DeleteFile|DeleteFolder|"
            r"FileSystemObject)\b|\bName\s+\S+\s+As\s+\S+",
            re.IGNORECASE,
        ),
        (
            "Destructive VBA file/directory deletion or rename (`Kill`,"
            " `RmDir`, `Name ... As`) is forbidden."
        ),
    ),
    (
        "VBA_REGISTRY_ACCESS",
        re.compile(
            r"\b(?:SaveSetting|GetSetting|DeleteSetting|GetAllSettings|"
            r"RegWrite|RegRead|RegDelete)\b"
            r"|\b(?:HKEY_LOCAL_MACHINE|HKEY_CURRENT_USER|HKEY_CLASSES_ROOT|"
            r"HKEY_USERS|HKLM\\|HKCU\\)",
            re.IGNORECASE,
        ),
        "Windows Registry reads or writes from VBA are forbidden.",
    ),
    (
        "VBA_PROCESS_OR_LICENSE_TAMPER",
        re.compile(
            r"\b(?:taskkill|Stop-Process|lmdown|lmremove|setx)\b"
            r"|\b(?:CSTD_LICENSE_FILE|CST_LICENSE_FILE|LM_LICENSE_FILE)\b"
            r"|\bEnviron\s*\(",
            re.IGNORECASE,
        ),
        (
            "Process termination, environment inspection, and license tampering"
            " are forbidden."
        ),
    ),
    (
        "VBA_HISTORY_DESTRUCTION",
        re.compile(
            r"\b(?:ClearHistory|DeleteHistory|HistoryList\.Clear)\b",
            re.IGNORECASE,
        ),
        "Destructive CST history list clearing is forbidden.",
    ),
    (
        "VBA_BYPASS_ADD_TO_HISTORY",
        re.compile(r"\b(?:ExecuteVBACode|execute_vba_code)\b", re.IGNORECASE),
        (
            "Direct `ExecuteVBACode` / `execute_vba_code` bypasses the CST"
            " parametric history list; use `AddToHistory`."
        ),
    ),
)

_VBA_FILE_STATEMENT_RE = re.compile(
    r"\b(?:Open|FileCopy|ChDir|ChDrive|MkDir|SaveAs|Save|MacroRun|RunScript)\b"
    r"|\.(?:FileName|SaveAs|Save|Import|Export|ExportImage|Write|Read)\b",
    re.IGNORECASE,
)

_VBA_READONLY_MUTATION_RE = re.compile(
    r"\bWith\s+[A-Za-z_][A-Za-z0-9_]*\b"
    r"|\.(?:Create|Modify|Delete|Reset|Save|SaveAs|Start)\b"
    r"|\b(?:StoreParameter|StoreDoubleParameter|Rebuild|RebuildOnParametricChange|"
    r"AddToHistory|ChangeSolverType|Save|SaveAs|Close|Quit|FileNew)\b",
    re.IGNORECASE,
)

_CLI_METACHAR_RE = re.compile(r"[;&|`$><\r\n]")
_CLI_BLOCKED_BINARIES = frozenset({
    "bash",
    "bitsadmin",
    "certutil",
    "cmd",
    "cmd.exe",
    "cscript",
    "cscript.exe",
    "curl",
    "curl.exe",
    "del",
    "erase",
    "format",
    "invoke-webrequest",
    "iwr",
    "mshta",
    "mshta.exe",
    "net",
    "net.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
    "rd",
    "reg",
    "reg.exe",
    "regedit",
    "regedit.exe",
    "remove-item",
    "rm",
    "rmdir",
    "sc",
    "sc.exe",
    "schtasks",
    "setx",
    "setx.exe",
    "sh",
    "stop-process",
    "taskkill",
    "taskkill.exe",
    "wget",
    "wscript",
    "wscript.exe",
})


@dataclasses.dataclass(frozen=True)
class GuardViolation:
  """Single static safety rule violation."""

  rule_id: str
  message: str
  line: int | None = None
  snippet: str | None = None

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {
        "rule_id": self.rule_id,
        "message": self.message,
    }
    if self.line is not None:
      out["line"] = self.line
    if self.snippet:
      out["snippet"] = self.snippet
    return out


@dataclasses.dataclass(frozen=True)
class GuardResult:
  """Aggregated verdict returned by `inspect_script` and `inspect_cli_args`."""

  ok: bool
  language: str
  byte_length: int
  violations: tuple[GuardViolation, ...] = ()
  warnings: tuple[str, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    return {
        "ok": self.ok,
        "blocked": not self.ok,
        "language": self.language,
        "byte_length": self.byte_length,
        "violations": [v.to_dict() for v in self.violations],
        "warnings": list(self.warnings),
    }


def _normalize_compare_path(raw: str) -> str:
  s = raw.strip().replace("\\", "/")
  while "//" in s:
    s = s.replace("//", "/")
  return posixpath.normpath(s).rstrip("/")


def _has_traversal_segment(raw: str) -> bool:
  tokens = re.split(r"[\\/]+", raw.strip())
  return ".." in tokens


def _is_sensitive_path(raw: str) -> bool:
  norm = raw.strip().replace("\\", "/").lower()
  if any(norm.startswith(pref) for pref in _SENSITIVE_SYSTEM_PREFIXES):
    return True
  low_both = raw.strip().lower()
  return any(sub in low_both for sub in _SENSITIVE_SUBSTRINGS)


def _is_absolute_any_os(raw: str) -> bool:
  s = raw.strip()
  if not s:
    return False
  if s.startswith("/") or s.startswith("\\\\") or s.startswith("~"):
    return True
  return bool(re.search(r"^[A-Za-z]:[\\/]", s))


def _is_within_workdir(candidate: str, work_dir: str | None) -> bool:
  """Returns True when `candidate` resolves inside `work_dir` (or is relative without `..`)."""
  if _has_traversal_segment(candidate):
    return False
  if _is_sensitive_path(candidate):
    return False
  if not _is_absolute_any_os(candidate):
    return True
  if not work_dir:
    return False

  cand_norm = _normalize_compare_path(candidate)
  wd_norm = _normalize_compare_path(work_dir)
  if re.search(r"^[A-Za-z]:", cand_norm) or re.search(r"^[A-Za-z]:", wd_norm):
    cand_cmp = cand_norm.lower()
    wd_cmp = wd_norm.lower()
  else:
    cand_cmp = cand_norm
    wd_cmp = wd_norm
  return cand_cmp == wd_cmp or cand_cmp.startswith(wd_cmp + "/")


def _strip_vba_strings_and_comments(line: str) -> tuple[str, list[str]]:
  """Returns `(code_without_strings_or_comments, extracted_string_literals)`."""
  strings: list[str] = []
  code_chars: list[str] = []
  i = 0
  n = len(line)
  while i < n:
    ch = line[i]
    if ch == '"':
      j = i + 1
      buf: list[str] = []
      while j < n:
        if line[j] == '"':
          if j + 1 < n and line[j + 1] == '"':
            buf.append('"')
            j += 2
            continue
          j += 1
          break
        buf.append(line[j])
        j += 1
      strings.append("".join(buf))
      code_chars.append('""')
      i = j
      continue
    if ch == "'":
      break
    code_chars.append(ch)
    i += 1

  code_only = "".join(code_chars)
  # Strip `Rem ...` comments at start of statement or after `:`.
  code_only = re.sub(
      r"(^|:\s*)\bRem\b.*$", r"\1", code_only, flags=re.IGNORECASE
  )
  return code_only, strings


def _extract_const_str(
    node: ast.AST, const_vars: Mapping[str, str] | None = None
) -> str | None:
  """Extracts a compile-time string literal or simple string concatenation."""
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return node.value
  if isinstance(node, ast.Name) and const_vars and node.id in const_vars:
    return const_vars[node.id]
  if isinstance(node, ast.JoinedStr):
    parts: list[str] = []
    for v in node.values:
      if isinstance(v, ast.Constant) and isinstance(v.value, str):
        parts.append(v.value)
      else:
        parts.append("_expr_")
    return "".join(parts)
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
    left = _extract_const_str(node.left, const_vars)
    right = _extract_const_str(node.right, const_vars)
    if left is not None and right is not None:
      return left + right
  return None


class _PythonSafetyVisitor(ast.NodeVisitor):
  """AST visitor catching dangerous imports, calls, dunders, and CST bypasses."""

  def __init__(self, work_dir: str | None, *, read_only: bool = False) -> None:
    self.work_dir = work_dir
    self.read_only = read_only
    self.violations: list[GuardViolation] = []
    self.warnings: list[str] = []
    self._os_aliases: set[str] = {"os"}
    self._shutil_aliases: set[str] = {"shutil"}
    self._sys_aliases: set[str] = {"sys"}
    self._const_str_vars: dict[str, str] = {}

  def _add(self, rule_id: str, message: str, node: ast.AST) -> None:
    self.violations.append(
        GuardViolation(
            rule_id=rule_id,
            message=message,
            line=getattr(node, "lineno", None),
        )
    )

  def _check_path_arg(
      self,
      arg_node: ast.AST | None,
      *,
      rule_id: str,
      op_label: str,
      node: ast.AST,
  ) -> None:
    """Checks whether a constant path argument stays inside `self.work_dir`."""
    if arg_node is None:
      return
    s = _extract_const_str(arg_node, self._const_str_vars)
    if s is None:
      if isinstance(arg_node, ast.Call):
        for sub in arg_node.args:
          self._check_path_arg(
              sub, rule_id=rule_id, op_label=op_label, node=node
          )
      return
    if not _is_within_workdir(s, self.work_dir):
      self._add(
          rule_id,
          f"{op_label} target {s!r} escapes the job workdir or touches a"
          " restricted path.",
          node,
      )

  def visit_Constant(self, node: ast.Constant) -> None:  # pylint: disable=invalid-name
    if isinstance(node.value, str) and _VERSIONED_COM_PROGID_RE.search(
        node.value
    ):
      self._add(
          "VERSIONED_COM_PROGID",
          f"Versioned COM ProgID {node.value!r} is forbidden; use unversioned"
          " 'CSTStudio.Application' or `cst.interface.DesignEnvironment`.",
          node,
      )
    self.generic_visit(node)

  def visit_Import(self, node: ast.Import) -> None:  # pylint: disable=invalid-name
    """Inspects `import ...` statements against `_PY_BLOCKED_IMPORTS`."""
    for alias in node.names:
      mod_name = alias.name
      top = mod_name.split(".")[0]
      if mod_name in _PY_BLOCKED_IMPORTS or top in _PY_BLOCKED_IMPORTS:
        self._add(
            "PY_BLOCKED_IMPORT",
            f"Importing {mod_name!r} is forbidden inside CST MCP scripts.",
            node,
        )
      bound = alias.asname or top
      if top == "os":
        self._os_aliases.add(bound)
      elif top == "shutil":
        self._shutil_aliases.add(bound)
      elif top == "sys":
        self._sys_aliases.add(bound)
    self.generic_visit(node)

  def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # pylint: disable=invalid-name
    """Inspects `from ... import ...` statements and wildcard imports."""
    mod = node.module or ""
    top = mod.split(".")[0]
    if mod in _PY_BLOCKED_IMPORTS or top in _PY_BLOCKED_IMPORTS:
      self._add(
          "PY_BLOCKED_IMPORT",
          f"Importing from {mod!r} is forbidden inside CST MCP scripts.",
          node,
      )
    for alias in node.names:
      if alias.name == "*":
        self._add(
            "PY_WILDCARD_IMPORT",
            "Wildcard `from ... import *` is forbidden.",
            node,
        )
      if top == "os" and alias.name in _OS_BLOCKED_ATTRS:
        self._add(
            "PY_BLOCKED_OS_CALL",
            f"`os.{alias.name}` is forbidden inside CST MCP scripts.",
            node,
        )
      if top == "os" and alias.name == "environ":
        self._os_aliases.add(alias.asname or "environ")
    self.generic_visit(node)

  def visit_Attribute(self, node: ast.Attribute) -> None:  # pylint: disable=invalid-name
    """Inspects attribute access for blocked dunders and `os.*` members."""
    if node.attr in _PY_BLOCKED_DUNDERS:
      self._add(
          "PY_BLOCKED_DUNDER",
          f"Accessing dunder attribute {node.attr!r} is forbidden.",
          node,
      )
    if (
        isinstance(node.value, ast.Name)
        and node.value.id in self._os_aliases
        and node.attr in _OS_BLOCKED_ATTRS
    ):
      self._add(
          "PY_BLOCKED_OS_CALL",
          f"`{node.value.id}.{node.attr}` is forbidden inside CST MCP scripts.",
          node,
      )
    self.generic_visit(node)

  def _check_environ_target(self, target: ast.AST, node: ast.AST) -> None:
    """Blocks mutations to `os.environ` and `sys.modules`."""
    if isinstance(target, ast.Subscript):
      val = target.value
      is_environ = (
          isinstance(val, ast.Attribute)
          and isinstance(val.value, ast.Name)
          and val.value.id in self._os_aliases
          and val.attr == "environ"
      ) or (isinstance(val, ast.Name) and val.id == "environ")
      if is_environ:
        key_s = _extract_const_str(target.slice, self._const_str_vars)
        if key_s and key_s.upper() in _LICENSE_ENV_NAMES:
          self._add(
              "PY_LICENSE_ENV_TAMPER",
              f"Mutating license environment variable {key_s!r} is forbidden.",
              node,
          )
        else:
          self._add(
              "PY_ENVIRON_MUTATION",
              "Mutating `os.environ` inside MCP user scripts is forbidden.",
              node,
          )
      if (
          isinstance(val, ast.Attribute)
          and isinstance(val.value, ast.Name)
          and val.value.id in self._sys_aliases
          and val.attr == "modules"
      ):
        self._add(
            "PY_SYS_MODULES_MUTATION",
            "Mutating `sys.modules` is forbidden.",
            node,
        )

  def visit_Assign(self, node: ast.Assign) -> None:  # pylint: disable=invalid-name
    if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
      const_val = _extract_const_str(node.value, self._const_str_vars)
      if const_val is not None:
        self._const_str_vars[node.targets[0].id] = const_val
    for t in node.targets:
      self._check_environ_target(t, node)
    self.generic_visit(node)

  def visit_AnnAssign(self, node: ast.AnnAssign) -> None:  # pylint: disable=invalid-name
    if isinstance(node.target, ast.Name) and node.value is not None:
      const_val = _extract_const_str(node.value, self._const_str_vars)
      if const_val is not None:
        self._const_str_vars[node.target.id] = const_val
    self._check_environ_target(node.target, node)
    self.generic_visit(node)

  def visit_Delete(self, node: ast.Delete) -> None:  # pylint: disable=invalid-name
    for t in node.targets:
      self._check_environ_target(t, node)
    self.generic_visit(node)

  def visit_Call(self, node: ast.Call) -> None:  # pylint: disable=invalid-name
    """Inspects function and method calls for blocked builtins and CST bypasses."""
    func = node.func

    if isinstance(func, ast.Name):
      if func.id in _PY_BLOCKED_BUILTINS:
        self._add(
            "PY_BLOCKED_BUILTIN",
            f"Builtin `{func.id}()` is forbidden inside CST MCP scripts.",
            node,
        )
      elif func.id in ("getattr", "setattr", "delattr") and len(node.args) >= 2:
        attr_s = _extract_const_str(node.args[1], self._const_str_vars)
        if attr_s is None or attr_s.startswith("__"):
          self._add(
              "PY_DYNAMIC_REFLECTION",
              f"`{func.id}()` with dynamic or dunder attribute is forbidden.",
              node,
          )
      elif func.id == "open":
        mode_s = "r"
        if len(node.args) >= 2:
          mode_s = _extract_const_str(node.args[1], self._const_str_vars) or "w"
        for kw in node.keywords:
          if kw.arg == "mode":
            mode_s = _extract_const_str(kw.value, self._const_str_vars) or "w"
        path_arg = node.args[0] if node.args else None
        if path_arg is not None:
          s = _extract_const_str(path_arg, self._const_str_vars)
          if s is not None and (
              _has_traversal_segment(s) or _is_sensitive_path(s)
          ):
            self._add(
                "PY_RESTRICTED_FILE_ACCESS",
                f"`open({s!r})` references a traversal or sensitive system"
                " path.",
                node,
            )
          elif any(ch in mode_s for ch in ("w", "a", "x", "+")):
            if self.read_only:
              self._add(
                  "ATTACH_READ_ONLY_VIOLATION",
                  "Writing files via `open(..., mode='w')` is forbidden when"
                  " `attach=True` (read-only session).",
                  node,
              )
            else:
              self._check_path_arg(
                  path_arg,
                  rule_id="PY_OUTSIDE_WORKDIR_WRITE",
                  op_label="File write `open()`",
                  node=node,
              )

    elif isinstance(func, ast.Attribute):
      attr = func.attr
      # Warn (without blocking) if DesignEnvironment receives `--hide`.
      if attr in ("DesignEnvironment", "new"):
        for kw in node.keywords:
          if kw.arg == "options" and isinstance(
              kw.value, (ast.List, ast.Tuple)
          ):
            for elt in kw.value.elts:
              val_s = _extract_const_str(elt, self._const_str_vars)
              if val_s and val_s.strip() == "--hide":
                self.warnings.append(
                    "PY_DE_HIDE_IPC_HANG_WARNING: Passing '--hide' to Python"
                    " `DesignEnvironment` hangs the TCP IPC handshake; runtime"
                    " shim strips '--hide' and calls `set_quiet_mode(True)`."
                )

      # Block transient 3D/model edits via `execute_vba_code`.
      if attr == "execute_vba_code":
        self._add(
            "PY_BYPASS_ADD_TO_HISTORY",
            "Transient CST edits via `execute_vba_code` bypass the history list"
            " and are wiped on `Rebuild`; use"
            " `model3d.add_to_history(caption, vba_code)`.",
            node,
        )

      # Validate embedded VBA inside `add_to_history(caption, vba_code)`.
      if attr == "add_to_history":
        vba_arg = node.args[1] if len(node.args) >= 2 else None
        for kw in node.keywords:
          if kw.arg in ("vba_code", "code"):
            vba_arg = kw.value
        if vba_arg is not None:
          vba_str = _extract_const_str(vba_arg, self._const_str_vars)
          if vba_str is not None:
            sub_vba = inspect_vba_script(
                vba_str, work_dir=self.work_dir, read_only=self.read_only
            )
            for v in sub_vba.violations:
              self._add(v.rule_id, v.message, node)

      # Enforce read-only session rules when `attach=True`.
      if self.read_only and attr in _PY_READONLY_BLOCKED_METHODS:
        self._add(
            "ATTACH_READ_ONLY_VIOLATION",
            f"Mutating or lifecycle call `.{attr}()` is forbidden when"
            " `attach=True` (attached sessions are strictly read-only).",
            node,
        )

      if isinstance(func.value, ast.Name):
        base = func.value.id
        if base in self._os_aliases:
          if attr in _OS_FS_MUTATING_ATTRS:
            if self.read_only:
              self._add(
                  "ATTACH_READ_ONLY_VIOLATION",
                  f"`os.{attr}()` is forbidden in read-only attached mode.",
                  node,
              )
            for arg in node.args[:2]:
              self._check_path_arg(
                  arg,
                  rule_id="PY_OUTSIDE_WORKDIR_MUTATION",
                  op_label=f"`os.{attr}()`",
                  node=node,
              )
          elif attr == "environ" or (
              base == "environ"
              and attr in ("pop", "popitem", "clear", "update", "setdefault")
          ):
            self._add(
                "PY_ENVIRON_MUTATION",
                f"Mutating `os.environ` via `.{attr}()` is forbidden.",
                node,
            )
        elif base in self._shutil_aliases and attr in _SHUTIL_MUTATING_ATTRS:
          if self.read_only:
            self._add(
                "ATTACH_READ_ONLY_VIOLATION",
                f"`shutil.{attr}()` is forbidden in read-only attached mode.",
                node,
            )
          for arg in node.args[:2]:
            self._check_path_arg(
                arg,
                rule_id="PY_OUTSIDE_WORKDIR_MUTATION",
                op_label=f"`shutil.{attr}()`",
                node=node,
            )

      if (
          isinstance(func.value, ast.Attribute)
          and isinstance(func.value.value, ast.Name)
          and func.value.value.id in self._os_aliases
          and func.value.attr == "environ"
          and attr in ("pop", "popitem", "clear", "update", "setdefault")
      ):
        self._add(
            "PY_ENVIRON_MUTATION",
            f"Mutating `os.environ.{attr}()` is forbidden.",
            node,
        )

      if attr in _PATH_MUTATING_METHODS:
        if attr == "open":
          mode_s = (
              _extract_const_str(node.args[0], self._const_str_vars)
              if node.args
              else "r"
          ) or "r"
          if not any(ch in mode_s for ch in ("w", "a", "x", "+")):
            self.generic_visit(node)
            return
        if self.read_only:
          self._add(
              "ATTACH_READ_ONLY_VIOLATION",
              f"`Path.{attr}()` is forbidden in read-only attached mode.",
              node,
          )
        elif isinstance(func.value, ast.Call) and func.value.args:
          self._check_path_arg(
              func.value.args[0],
              rule_id="PY_OUTSIDE_WORKDIR_MUTATION",
              op_label=f"`Path(...).{attr}()`",
              node=node,
          )

    self.generic_visit(node)


def inspect_python_script(
    script: str,
    *,
    work_dir: str | None = None,
    read_only: bool = False,
) -> GuardResult:
  """Statically validates a CST Python script using `ast`."""
  byte_len = len(script.encode("utf-8"))
  try:
    tree = ast.parse(script, mode="exec")
  except SyntaxError as exc:
    return GuardResult(
        ok=False,
        language="python",
        byte_length=byte_len,
        violations=(
            GuardViolation(
                rule_id="PY_SYNTAX_ERROR",
                message=f"Python syntax error: {exc.msg}",
                line=exc.lineno,
            ),
        ),
    )

  visitor = _PythonSafetyVisitor(work_dir, read_only=read_only)
  visitor.visit(tree)
  return GuardResult(
      ok=not visitor.violations,
      language="python",
      byte_length=byte_len,
      violations=tuple(visitor.violations),
      warnings=tuple(dict.fromkeys(visitor.warnings)),
  )


def inspect_vba_script(
    script: str,
    *,
    work_dir: str | None = None,
    read_only: bool = False,
) -> GuardResult:
  """Statically validates a CST VBA / SaxBasic macro or history snippet."""
  byte_len = len(script.encode("utf-8"))
  violations: list[GuardViolation] = []
  warnings: list[str] = []

  with_stack: list[tuple[int, str]] = []
  has_sub_main = False
  has_add_to_history = False
  has_geometry_create = False

  raw_lines = script.splitlines()
  # Handle VBA line continuations (` _`).
  logical_lines: list[tuple[int, str]] = []
  acc = ""
  acc_start = 1
  for idx, raw_line in enumerate(raw_lines, start=1):
    rstripped = raw_line.rstrip()
    if not acc:
      acc_start = idx
    if rstripped.endswith(" _") or rstripped == "_":
      acc += rstripped[:-1] + " "
      continue
    acc += raw_line
    logical_lines.append((acc_start, acc))
    acc = ""
  if acc:
    logical_lines.append((acc_start, acc))

  for lineno, full_line in logical_lines:
    code_only, literals = _strip_vba_strings_and_comments(full_line)
    stripped_code = code_only.strip()
    if not stripped_code and not literals:
      continue

    for lit in literals:
      if _VERSIONED_COM_PROGID_RE.search(lit):
        violations.append(
            GuardViolation(
                rule_id="VERSIONED_COM_PROGID",
                message=(
                    f"Versioned COM ProgID {lit!r} is forbidden; use"
                    " 'CSTStudio.Application'."
                ),
                line=lineno,
                snippet=full_line.strip()[:120],
            )
        )
      if re.search(r"^(?:https?|ftp)://", lit.strip(), re.IGNORECASE) or (
          lit.strip().startswith("\\\\") and len(lit.strip()) > 3
      ):
        violations.append(
            GuardViolation(
                rule_id="VBA_NETWORK_OR_UNC",
                message=f"Network URL or UNC path {lit!r} is forbidden in VBA.",
                line=lineno,
                snippet=full_line.strip()[:120],
            )
        )

    for rule_id, pat, msg in _VBA_DANGEROUS_RULES:
      if pat.search(code_only):
        violations.append(
            GuardViolation(
                rule_id=rule_id,
                message=msg,
                line=lineno,
                snippet=full_line.strip()[:120],
            )
        )

    # Check string literals for dangerous shell or registry payloads.
    for lit in literals:
      if re.search(
          r"\b(?:WScript\.Shell|Scripting\.FileSystemObject|"
          r"HKEY_LOCAL_MACHINE|HKEY_CURRENT_USER|CSTD_LICENSE_FILE|"
          r"CST_LICENSE_FILE|LM_LICENSE_FILE)\b",
          lit,
          re.IGNORECASE,
      ):
        violations.append(
            GuardViolation(
                rule_id="VBA_RESTRICTED_LITERAL",
                message=(
                    f"Restricted COM/Registry/License target {lit!r} in VBA."
                ),
                line=lineno,
                snippet=full_line.strip()[:120],
            )
        )

    if _VBA_FILE_STATEMENT_RE.search(code_only):
      for lit in literals:
        if not lit.strip():
          continue
        if _has_traversal_segment(lit):
          violations.append(
              GuardViolation(
                  rule_id="VBA_PATH_TRAVERSAL",
                  message=f"VBA file path {lit!r} contains '..' traversal.",
                  line=lineno,
                  snippet=full_line.strip()[:120],
              )
          )
        elif _is_sensitive_path(lit):
          violations.append(
              GuardViolation(
                  rule_id="VBA_SENSITIVE_PATH",
                  message=(
                      f"VBA file path {lit!r} targets a sensitive system"
                      " location."
                  ),
                  line=lineno,
                  snippet=full_line.strip()[:120],
              )
          )
        elif _is_absolute_any_os(lit) and not _is_within_workdir(lit, work_dir):
          violations.append(
              GuardViolation(
                  rule_id="VBA_OUTSIDE_WORKDIR",
                  message=f"VBA file path {lit!r} escapes the job workdir.",
                  line=lineno,
                  snippet=full_line.strip()[:120],
              )
          )

    if read_only and _VBA_READONLY_MUTATION_RE.search(code_only):
      violations.append(
          GuardViolation(
              rule_id="ATTACH_READ_ONLY_VIOLATION",
              message=(
                  "VBA model, parameter, or project lifecycle mutations are"
                  " forbidden when `attach=True` (read-only session)."
              ),
              line=lineno,
              snippet=full_line.strip()[:120],
          )
      )

    if re.search(r"\bSub\s+Main\b", code_only, re.IGNORECASE):
      has_sub_main = True
    if re.search(r"\bAddToHistory\b", code_only, re.IGNORECASE):
      has_add_to_history = True
    if _VBA_GEOMETRY_CREATE_RE.search(code_only):
      has_geometry_create = True

    # Track balanced `With <Object>` / `End With` per colon-separated statement.
    for stmt in code_only.split(":"):
      s_stmt = stmt.strip()
      if not s_stmt:
        continue
      if re.search(r"^End\s+With\b", s_stmt, re.IGNORECASE):
        if not with_stack:
          violations.append(
              GuardViolation(
                  rule_id="VBA_UNBALANCED_WITH",
                  message="Encountered `End With` without a matching `With`.",
                  line=lineno,
                  snippet=full_line.strip()[:120],
              )
          )
        else:
          with_stack.pop()
      elif re.search(r"^With\s+\S+", s_stmt, re.IGNORECASE):
        with_stack.append((lineno, s_stmt[:80]))

  for open_line, open_stmt in with_stack:
    violations.append(
        GuardViolation(
            rule_id="VBA_UNBALANCED_WITH",
            message=(
                f"Unclosed `With` block opened at line {open_line}"
                f" ({open_stmt!r}); missing `End With`."
            ),
            line=open_line,
            snippet=open_stmt,
        )
    )

  if has_sub_main and has_geometry_create and not has_add_to_history:
    violations.append(
        GuardViolation(
            rule_id="VBA_BYPASS_ADD_TO_HISTORY",
            message=(
                "Standalone `Sub Main` macro mutates 3D model objects without"
                " `AddToHistory`; persistent 3D edits must be recorded via"
                " `AddToHistory` so parametric `Rebuild` preserves them."
            ),
        )
    )

  return GuardResult(
      ok=not violations,
      language="vba",
      byte_length=byte_len,
      violations=tuple(violations),
      warnings=tuple(warnings),
  )


def inspect_spice_script(
    script: str,
    *,
    work_dir: str | None = None,
    read_only: bool = False,
) -> GuardResult:
  """Statically validates a SPICE / IdEM `.cir` subcircuit netlist."""
  byte_len = len(script.encode("utf-8"))
  violations: list[GuardViolation] = []
  warnings: list[str] = []

  if read_only:
    violations.append(
        GuardViolation(
            rule_id="ATTACH_READ_ONLY_VIOLATION",
            message="Netlist mutation is forbidden when `attach=True`.",
        )
    )

  include_re = re.compile(
      r'^\s*\.(?:include|inc|lib)\s+["\']?([^"\'\r\n]+)["\']?',
      re.IGNORECASE,
  )
  shell_re = re.compile(r"^\s*!(?!\s*$)\S+|`[^`]+`|\$\([^)]+\)")

  for idx, line in enumerate(script.splitlines(), start=1):
    stripped = line.strip()
    if not stripped or stripped.startswith("*"):
      continue
    if shell_re.search(line):
      violations.append(
          GuardViolation(
              rule_id="SPICE_SHELL_ESCAPE",
              message="Shell escape syntax inside SPICE netlist is forbidden.",
              line=idx,
              snippet=stripped[:120],
          )
      )
    inc_match = include_re.match(line)
    if inc_match:
      inc_path = inc_match.group(1).strip().split()[0]
      if not _is_within_workdir(inc_path, work_dir):
        violations.append(
            GuardViolation(
                rule_id="SPICE_INCLUDE_ESCAPE",
                message=(
                    f"`.include`/`.lib` path {inc_path!r} escapes the job"
                    " workdir or touches a restricted path."
                ),
                line=idx,
                snippet=stripped[:120],
            )
        )
    if re.fullmatch(r"\.ends[ \t]*", stripped, re.IGNORECASE):
      warnings.append(
          "SPICE_BARE_ENDS_NOTE: Bare `.ends` line detected; sanitize with"
          " `[ \\t]+` (never `\\s+`) if appending subcircuit name."
      )

  return GuardResult(
      ok=not violations,
      language="spice",
      byte_length=byte_len,
      violations=tuple(violations),
      warnings=tuple(dict.fromkeys(warnings)),
  )


def inspect_cli_args(
    args: Sequence[str],
    *,
    work_dir: str | None = None,
    read_only: bool = False,
) -> GuardResult:
  """Validates CLI argument vectors passed to CST or IdEM batch binaries."""
  del work_dir
  joined = " ".join(args)
  byte_len = len(joined.encode("utf-8"))
  violations: list[GuardViolation] = []

  if byte_len > MAX_SCRIPT_BYTES:
    return GuardResult(
        ok=False,
        language="cli",
        byte_length=byte_len,
        violations=(
            GuardViolation(
                rule_id="CLI_ARGS_TOO_LARGE",
                message=(
                    f"CLI arguments exceed {MAX_SCRIPT_BYTES} bytes"
                    f" ({byte_len})."
                ),
            ),
        ),
    )

  if read_only and args:
    violations.append(
        GuardViolation(
            rule_id="ATTACH_READ_ONLY_VIOLATION",
            message="CLI batch execution is forbidden when `attach=True`.",
        )
    )

  if re.search(
      r"(?i)(?:\breg(?:\.exe)?\s+(?:add|delete|import|restore|save|load|copy"
      r"|export)\b|\b(?:set|new|remove|clear|get)-itemproperty\b"
      r"|\bhkey_(?:local_machine|current_user|classes_root|users"
      r"|current_config)\b|\b(?:hklm|hkcu|hkcr|hku)(?::|\\))",
      joined,
  ):
    violations.append(
        GuardViolation(
            rule_id="CLI_REGISTRY_EDIT",
            message=(
                "Windows Registry access or modification in CLI is forbidden."
            ),
            snippet=joined[:120],
        )
    )

  if re.search(
      r"(?i)(?:\b(?:powershell|pwsh|cmd|wscript|cscript|mshta)(?:\.exe)?\b"
      r"|\b(?:invoke-expression|invoke-webrequest|invoke-restmethod"
      r"|start-bitstransfer|certutil\s+-urlcache|bitsadmin)\b"
      r"|\b(?:taskkill|stop-process|tskill|pskill|killall|pkill)(?:\.exe)?\b"
      r"|\buninstall\b)",
      joined,
  ):
    violations.append(
        GuardViolation(
            rule_id="CLI_SHELL_OR_ADMIN_ESCAPE",
            message=(
                "Shell, process-kill, network-download, or uninstaller commands"
                " in CLI args are forbidden."
            ),
            snippet=joined[:120],
        )
    )

  for idx, tok in enumerate(args):
    s = str(tok).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
      s = s[1:-1]
    base = ntpath.basename(s).lower()
    if idx == 0 and base in _CLI_BLOCKED_BINARIES:
      violations.append(
          GuardViolation(
              rule_id="CLI_BLOCKED_BINARY",
              message=f"Direct invocation of {s!r} is forbidden.",
              snippet=s[:120],
          )
      )
    elif base in _CLI_BLOCKED_BINARIES and s.lower() == base:
      violations.append(
          GuardViolation(
              rule_id="CLI_BLOCKED_TOKEN",
              message=(
                  f"Shell or destructive command token {s!r} is forbidden in"
                  " CLI args."
              ),
              snippet=s[:120],
          )
      )
    if _CLI_METACHAR_RE.search(s):
      violations.append(
          GuardViolation(
              rule_id="CLI_SHELL_METACHAR",
              message=(
                  f"CLI argument {s!r} contains shell metacharacters; pass"
                  " clean argv tokens only."
              ),
              snippet=s[:120],
          )
      )
    if _has_traversal_segment(s):
      violations.append(
          GuardViolation(
              rule_id="CLI_PATH_TRAVERSAL",
              message=f"CLI argument {s!r} contains '..' path traversal.",
              snippet=s[:120],
          )
      )
    if _is_sensitive_path(s):
      violations.append(
          GuardViolation(
              rule_id="CLI_SENSITIVE_PATH",
              message=(
                  f"CLI argument {s!r} references a restricted system path."
              ),
              snippet=s[:120],
          )
      )
    if any(lic_env in s.upper() for lic_env in _LICENSE_ENV_NAMES):
      violations.append(
          GuardViolation(
              rule_id="CLI_LICENSE_TAMPER",
              message=f"CLI argument {s!r} attempts to alter license settings.",
              snippet=s[:120],
          )
      )
    if s.lower() in ("lmdown", "lmremove"):
      violations.append(
          GuardViolation(
              rule_id="CLI_LICENSE_ADMIN_FORBIDDEN",
              message=f"FlexNet admin subcommand {s!r} is forbidden.",
              snippet=s[:120],
          )
      )

  return GuardResult(
      ok=not violations,
      language="cli",
      byte_length=byte_len,
      violations=tuple(violations),
  )


def inspect_script(
    script: str,
    *,
    language: str,
    work_dir: str | None = None,
    read_only: bool = False,
) -> GuardResult:
  """Top-level script safety gate for Python, VBA, SPICE, and CLI payloads."""
  lang = language.strip().lower()
  if lang not in SUPPORTED_LANGUAGES:
    return GuardResult(
        ok=False,
        language=lang,
        byte_length=len(script.encode("utf-8")),
        violations=(
            GuardViolation(
                rule_id="UNSUPPORTED_LANGUAGE",
                message=(
                    f"Unsupported script language {language!r}; expected one"
                    f" of {sorted(SUPPORTED_LANGUAGES)}."
                ),
            ),
        ),
    )

  byte_len = len(script.encode("utf-8"))
  if byte_len > MAX_SCRIPT_BYTES:
    return GuardResult(
        ok=False,
        language=lang,
        byte_length=byte_len,
        violations=(
            GuardViolation(
                rule_id="SCRIPT_TOO_LARGE",
                message=(
                    f"Script payload is {byte_len} bytes, exceeding the"
                    f" {MAX_SCRIPT_BYTES}-byte (64 KB) safety limit."
                ),
            ),
        ),
    )

  if not script.strip():
    return GuardResult(
        ok=False,
        language=lang,
        byte_length=byte_len,
        violations=(
            GuardViolation(
                rule_id="EMPTY_SCRIPT",
                message="Script payload must not be empty.",
            ),
        ),
    )

  if lang == "python":
    return inspect_python_script(script, work_dir=work_dir, read_only=read_only)
  if lang in ("vba", "bas", "mcs", "saxbasic"):
    return inspect_vba_script(script, work_dir=work_dir, read_only=read_only)
  if lang in ("spice", "netlist", "cir"):
    return inspect_spice_script(script, work_dir=work_dir, read_only=read_only)

  stripped_cli = script.strip()
  if _CLI_METACHAR_RE.search(stripped_cli):
    return GuardResult(
        ok=False,
        language="cli",
        byte_length=byte_len,
        violations=(
            GuardViolation(
                rule_id="CLI_SHELL_METACHAR",
                message=(
                    "CLI payload contains shell chaining, redirection, or"
                    " command substitution metacharacters."
                ),
                snippet=stripped_cli[:120],
            ),
        ),
    )

  try:
    tokens = [t for t in shlex.split(stripped_cli, posix=False) if t]
  except ValueError:
    tokens = [t for t in stripped_cli.split() if t]
  return inspect_cli_args(tokens, work_dir=work_dir, read_only=read_only)


def validate_script(
    script: str,
    language: str = "python",
    workdir: str | None = None,
    *,
    read_only: bool = False,
) -> dict[str, Any]:
  """Convenience wrapper returning `GuardResult.to_dict()`."""
  return inspect_script(
      script, language=language, work_dir=workdir, read_only=read_only
  ).to_dict()
