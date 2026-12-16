"""Static security guard for Python, AEL, netlist, CLI, and vendor MCP payloads.

Enforces defense-in-depth before any script, netlist, CLI flag list, or vendor
MCP `execute_python` payload reaches Keysight ADS:
  1. Payload byte-size limit (`<= 64 KB` / `65,536` bytes).
  2. Blocks arbitrary process spawning (`subprocess`, `os.system`, `popen`,
     AEL `system`/`de_dos`/`execute`, netlist `!` shell escapes).
  3. Blocks ctypes/FFI, raw sockets/HTTP clients, dynamic code/import bypasses,
     process termination (`taskkill`, `Stop-Process`, `os.kill`), registry
     edits (`HKEY_`, `winreg`, `reg add/delete`), and license environment
     tampering (`ADS_LICENSE_FILE`, `AGILEESOFD_LICENSE_FILE`, `setx`).
  4. Blocks path traversal (`..`) and file deletion or writes outside the
     isolated job working directory, while preserving zero false positives on
     benign ADS Python (`keysight.ads.*`), AEL, netlist, and CLI workflows.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import dataclasses
import ntpath
import posixpath
import re
from typing import Any

MAX_SCRIPT_BYTES = 65_536

_COMMON_BLOCKED_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "PROCESS_KILL",
        re.compile(
            r"(?i)\b(?:taskkill(?:\.exe)?|stop-process|tskill|pskill"
            r"|killall|pkill)\b"
        ),
        (
            "Process-termination commands are prohibited; use `cancel_job` or"
            " `close_app` on server-owned PIDs."
        ),
    ),
    (
        "REGISTRY_EDIT",
        re.compile(
            r"(?i)(?:\breg(?:\.exe)?\s+(?:add|delete|import|restore|save|load"
            r"|copy)\b|\b(?:set|new|remove|clear)-itemproperty\b"
            r"|\bhkey_(?:local_machine|current_user|classes_root|users"
            r"|current_config)\b|\b(?:hklm|hkcu|hkcr):)"
        ),
        "Windows registry access or modification is prohibited.",
    ),
    (
        "LICENSE_ENV_MUTATION",
        re.compile(
            r"(?i)(?:\b(?:ADS|AGILEESOFD|KEYSIGHT|HPEESOF|LM|EMPRO)_LICENSE_FILE\b"
            r"|\blmutil(?:\.exe)?\s+(?:lmdown|lmremove|lmreread|lmswitchr)\b"
            r"|\bsetx(?:\.exe)?\b)"
        ),
        (
            "Mutating license environment variables or shutting down license"
            " daemons is prohibited."
        ),
    ),
    (
        "POWERSHELL_OR_SHELL_ESCAPE",
        re.compile(
            r"(?i)(?:\b(?:powershell|pwsh|cmd)(?:\.exe)?\s+(?:-[a-z]+|/c|/k)\b"
            r"|\b(?:invoke-expression|invoke-webrequest|invoke-restmethod"
            r"|start-bitstransfer|certutil\s+-urlcache|bitsadmin)\b)"
        ),
        "Shell or network-download escapes are prohibited.",
    ),
)

_SENSITIVE_SYSTEM_PATH_RE = re.compile(
    r"(?i)(?:^[a-z]:[\\/]+(?:windows|programdata|inetpub)(?:[\\/]|$)"
    r"|[\\/]+system32[\\/]+"
    r"|^/(?:etc|proc|sys|root|boot|dev|sbin|usr/sbin)(?:/|$)"
    r"|(?:^|[\\/])\.ssh(?:[\\/]|$)"
    r"|^\\\\[^\\/]+[\\/])"
)

_TRAVERSAL_SEGMENT_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")

_PY_BLOCKED_IMPORTS: frozenset[str] = frozenset({
    "aiohttp",
    "antigravity",
    "builtins",
    "__builtin__",
    "cffi",
    "code",
    "codeop",
    "compileall",
    "ctypes",
    "curl",
    "ensurepip",
    "fcntl",
    "ftplib",
    "grpc",
    "http",
    "httpx",
    "imaplib",
    "importlib",
    "marshal",
    "multiprocessing",
    "paramiko",
    "pickle",
    "pip",
    "poplib",
    "pty",
    "requests",
    "runpy",
    "shelve",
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
    "websocket",
    "websockets",
    "winreg",
    "_winreg",
    "xmlrpc",
})

_PY_BLOCKED_BUILTINS: frozenset[str] = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "getattr",
    "globals",
    "input",
    "locals",
    "setattr",
    "vars",
})

_PY_BLOCKED_DUNDERS: frozenset[str] = frozenset({
    "__bases__",
    "__builtins__",
    "__class__",
    "__closure__",
    "__code__",
    "__dict__",
    "__globals__",
    "__import__",
    "__loader__",
    "__mro__",
    "__spec__",
    "__subclasses__",
})

_PY_ALWAYS_BLOCKED_OS_ATTRS: frozenset[str] = frozenset({
    "chroot",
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
    "popen",
    "posix_spawn",
    "posix_spawnp",
    "putenv",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "startfile",
    "system",
    "unsetenv",
})

_PY_DELETE_OS_ATTRS: frozenset[str] = frozenset({
    "remove",
    "removedirs",
    "rename",
    "renames",
    "replace",
    "rmdir",
    "unlink",
})

_PY_BLOCKED_SHUTIL_ATTRS: frozenset[str] = frozenset({
    "chown",
    "move",
    "rmtree",
})

_AEL_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_AEL_BLOCKED_CALL_RE = re.compile(
    r"\b(system|ael_system|execute|shell|popen|de_dos|start_process|spawn"
    r"|fork|exec|eval|evaluate|putenv|setenv|kill_process|terminate_process"
    r"|win_exec|dos_command)\s*\(",
    re.IGNORECASE,
)
_AEL_DELETE_CALL_RE = re.compile(
    r"\b(remove|unlink|fdel|delete_file|rmdir|rename_file|move_file)\s*\("
    r"\s*(?:([\"'])(.*?)\2|([^)]*))",
    re.IGNORECASE,
)
_AEL_STRING_LITERAL_RE = re.compile(
    r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\''
)
_AEL_FOPEN_WRITE_RE = re.compile(
    r'\bfopen\s*\(\s*"((?:\\.|[^"\\])*)"\s*,\s*"([wax+][^"]*)"',
    re.IGNORECASE,
)

_NETLIST_DIRECTIVE_PATH_RE = re.compile(
    r"^\s*(?:#\s*(?:include|uselib|load|import)|\.include|\.lib)\s+"
    r'(?:"([^"]+)"|\'([^\']+)\'|(\S+))',
    re.IGNORECASE,
)
_NETLIST_SHELL_ESCAPE_RE = re.compile(
    r"(?:^\s*!\s*\S|`[^`]+`|\$\([^)]+\)|\b(?:system|popen|shell)\s*\()",
    re.IGNORECASE,
)
_NETLIST_FILE_PARAM_RE = re.compile(
    r'\b(?:File|OutFile|DataFile|ModelFile)\s*=\s*"([^"]+)"',
    re.IGNORECASE,
)

_CLI_SHELL_META_RE = re.compile(
    r"[;|&`><\r\n]|\$\(|\$\{|%comspec%", re.IGNORECASE
)
_CLI_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?i)(?:^\s*(?:rm|del|erase|rmdir|rd|format|mkfs|dd|shred)\b"
    r"|\bremove-item\b|\brm\s+-[a-z]*r[a-z]*\b|\bdel\s+/[fqs]\b"
    r"|\b(?:rmdir|rd)\s+/s\b|\bcurl\b|\bwget\b|\bnc\b|\bncat\b)"
)


@dataclasses.dataclass(frozen=True)
class GuardViolation:
  """Single security policy violation discovered in a script or CLI payload."""

  rule_id: str
  message: str
  line: int | None = None

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {"rule_id": self.rule_id, "message": self.message}
    if self.line is not None:
      out["line"] = self.line
    return out


@dataclasses.dataclass(frozen=True)
class GuardResult:
  """Aggregate result of static script/CLI inspection."""

  ok: bool
  language: str
  size_bytes: int
  violations: tuple[GuardViolation, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    return {
        "ok": self.ok,
        "allowed": self.ok,
        "blocked": not self.ok,
        "language": self.language,
        "size_bytes": self.size_bytes,
        "max_script_bytes": MAX_SCRIPT_BYTES,
        "violations": [v.to_dict() for v in self.violations],
    }


def _normalize_compare_path(raw_path: str) -> str:
  cleaned = raw_path.strip().replace("\\", "/")
  if re.match(r"^[A-Za-z]:", cleaned):
    norm = ntpath.normpath(cleaned.replace("/", "\\")).replace("\\", "/")
    return norm.lower()
  return posixpath.normpath(cleaned)


def _is_absolute_or_home(raw_path: str) -> bool:
  s = raw_path.strip()
  if not s:
    return False
  if s.startswith(("/", "\\", "~")):
    return True
  if re.match(r"^[A-Za-z]:", s):
    return True
  if s.startswith("%") and "%" in s[1:]:
    return True
  return False


def _has_path_traversal(raw_path: str) -> bool:
  s = raw_path.strip()
  if not s:
    return False
  return bool(_TRAVERSAL_SEGMENT_RE.search(s))


def _is_strictly_within_workdir(
    candidate_path: str, work_dir: str | None
) -> bool:
  """Returns True when `candidate_path` resolves inside `work_dir`."""
  cand = candidate_path.strip()
  if (
      not cand
      or _has_path_traversal(cand)
      or _SENSITIVE_SYSTEM_PATH_RE.search(cand)
  ):
    return False
  if not _is_absolute_or_home(cand):
    return True
  if not work_dir or not work_dir.strip():
    return False
  norm_cand = _normalize_compare_path(cand).rstrip("/")
  norm_wd = _normalize_compare_path(work_dir).rstrip("/")
  if not norm_wd:
    return False
  return norm_cand == norm_wd or norm_cand.startswith(f"{norm_wd}/")


is_strictly_within_workdir = _is_strictly_within_workdir


def _literal_str(node: ast.AST) -> str | None:
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return node.value
  return None


class _PythonSecurityVisitor(ast.NodeVisitor):
  """AST visitor enforcing Python sandbox invariants for ADS scripts."""

  def __init__(self, work_dir: str | None) -> None:
    self.work_dir = work_dir
    self.violations: list[GuardViolation] = []
    self._os_aliases: set[str] = {"os", "posix", "nt"}
    self._shutil_aliases: set[str] = {"shutil"}
    self._sys_aliases: set[str] = {"sys"}
    self._path_classes: set[str] = {
        "Path",
        "PurePath",
        "WindowsPath",
        "PosixPath",
    }
    self._path_vars: dict[str, str | None] = {}

  def visit_Import(self, node: ast.Import) -> None:
    for alias in node.names:
      root = alias.name.split(".", 1)[0]
      bound = alias.asname or root
      if root in _PY_BLOCKED_IMPORTS:
        self.violations.append(
            GuardViolation(
                rule_id="PY_BLOCKED_IMPORT",
                message=f"Importing `{alias.name}` is prohibited.",
                line=node.lineno,
            )
        )
      elif root in ("os", "posix", "nt"):
        self._os_aliases.add(bound)
      elif root == "shutil":
        self._shutil_aliases.add(bound)
      elif root == "sys":
        self._sys_aliases.add(bound)
    self.generic_visit(node)

  def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
    mod = node.module or ""
    root = mod.split(".", 1)[0]
    if root in _PY_BLOCKED_IMPORTS:
      self.violations.append(
          GuardViolation(
              rule_id="PY_BLOCKED_IMPORT",
              message=f"Importing from `{mod}` is prohibited.",
              line=node.lineno,
          )
      )
    elif root in ("os", "posix", "nt"):
      for alias in node.names:
        imported = alias.name
        if (
            imported in _PY_ALWAYS_BLOCKED_OS_ATTRS
            or imported in _PY_DELETE_OS_ATTRS
            or imported == "environ"
        ):
          self.violations.append(
              GuardViolation(
                  rule_id="PY_BLOCKED_OS_IMPORT",
                  message=f"`from {mod} import {imported}` is prohibited.",
                  line=node.lineno,
              )
          )
    elif root == "shutil":
      for alias in node.names:
        if alias.name in _PY_BLOCKED_SHUTIL_ATTRS:
          self.violations.append(
              GuardViolation(
                  rule_id="PY_BLOCKED_SHUTIL_IMPORT",
                  message=f"`from shutil import {alias.name}` is prohibited.",
                  line=node.lineno,
              )
          )
    elif root == "pathlib":
      for alias in node.names:
        if alias.name in (
            "Path",
            "PurePath",
            "WindowsPath",
            "PosixPath",
            "PureWindowsPath",
            "PurePosixPath",
        ):
          self._path_classes.add(alias.asname or alias.name)
    self.generic_visit(node)

  def visit_Assign(self, node: ast.Assign) -> None:
    for target in node.targets:
      self._check_mutation_target(target, node.lineno)
      if isinstance(target, ast.Name):
        path_lit = self._extract_path_constructor_literal(node.value)
        if path_lit is not None or self._is_path_constructor(node.value):
          self._path_vars[target.id] = path_lit
    self.generic_visit(node)

  def visit_AugAssign(self, node: ast.AugAssign) -> None:
    self._check_mutation_target(node.target, node.lineno)
    self.generic_visit(node)

  def visit_Delete(self, node: ast.Delete) -> None:
    for target in node.targets:
      self._check_mutation_target(target, node.lineno)
    self.generic_visit(node)

  def _check_mutation_target(self, target: ast.AST, lineno: int) -> None:
    if isinstance(target, ast.Subscript) and isinstance(
        target.value, ast.Attribute
    ):
      owner = target.value.value
      if (
          isinstance(owner, ast.Name)
          and owner.id in self._os_aliases
          and target.value.attr == "environ"
      ):
        self.violations.append(
            GuardViolation(
                rule_id="PY_ENV_MUTATION",
                message="Mutating `os.environ` is prohibited.",
                line=lineno,
            )
        )
      if (
          isinstance(owner, ast.Name)
          and owner.id in self._sys_aliases
          and target.value.attr == "modules"
      ):
        self.violations.append(
            GuardViolation(
                rule_id="PY_SYS_MODULES",
                message="Mutating `sys.modules` is prohibited.",
                line=lineno,
            )
        )

  def _is_path_constructor(self, expr: ast.AST) -> bool:
    if not isinstance(expr, ast.Call):
      return False
    fn = expr.func
    if isinstance(fn, ast.Name) and fn.id in self._path_classes:
      return True
    if (
        isinstance(fn, ast.Attribute)
        and isinstance(fn.value, ast.Name)
        and fn.value.id == "pathlib"
        and fn.attr in self._path_classes
    ):
      return True
    return False

  def _extract_path_constructor_literal(self, expr: ast.AST) -> str | None:
    if not self._is_path_constructor(expr):
      return None
    assert isinstance(expr, ast.Call)
    if len(expr.args) == 1 and not expr.keywords:
      return _literal_str(expr.args[0])
    return None

  def visit_Attribute(self, node: ast.Attribute) -> None:
    if node.attr in _PY_BLOCKED_DUNDERS:
      self.violations.append(
          GuardViolation(
              rule_id="PY_BLOCKED_DUNDER",
              message=f"Accessing `{node.attr}` is prohibited.",
              line=node.lineno,
          )
      )
    if (
        isinstance(node.value, ast.Name)
        and node.value.id in self._sys_aliases
        and node.attr == "modules"
    ):
      self.violations.append(
          GuardViolation(
              rule_id="PY_SYS_MODULES",
              message="Accessing `sys.modules` is prohibited.",
              line=node.lineno,
          )
      )
    self.generic_visit(node)

  def visit_Constant(self, node: ast.Constant) -> None:
    if isinstance(node.value, str):
      if _has_path_traversal(node.value):
        self.violations.append(
            GuardViolation(
                rule_id="PATH_TRAVERSAL",
                message="Parent-directory traversal (`..`) is prohibited.",
                line=node.lineno,
            )
        )
      elif _SENSITIVE_SYSTEM_PATH_RE.search(node.value):
        self.violations.append(
            GuardViolation(
                rule_id="SENSITIVE_SYSTEM_PATH",
                message=(
                    f"Accessing protected system path {node.value!r} is"
                    " prohibited."
                ),
                line=node.lineno,
            )
        )
    self.generic_visit(node)

  def visit_Call(self, node: ast.Call) -> None:
    func = node.func
    if isinstance(func, ast.Name):
      if func.id in _PY_BLOCKED_BUILTINS:
        self.violations.append(
            GuardViolation(
                rule_id="PY_BLOCKED_BUILTIN",
                message=f"Calling `{func.id}()` is prohibited.",
                line=node.lineno,
            )
        )
      elif func.id == "open":
        self._check_open_call(node)
    elif isinstance(func, ast.Attribute):
      if func.attr in ("create_subprocess_exec", "create_subprocess_shell"):
        self.violations.append(
            GuardViolation(
                rule_id="PY_BLOCKED_SUBPROCESS",
                message=f"Calling `{func.attr}()` is prohibited.",
                line=node.lineno,
            )
        )
      elif isinstance(func.value, ast.Name):
        owner = func.value.id
        if owner in self._os_aliases:
          if func.attr in _PY_ALWAYS_BLOCKED_OS_ATTRS:
            self.violations.append(
                GuardViolation(
                    rule_id="PY_BLOCKED_OS_CALL",
                    message=f"Calling `os.{func.attr}()` is prohibited.",
                    line=node.lineno,
                )
            )
          elif func.attr in _PY_DELETE_OS_ATTRS:
            self._check_delete_or_move_call(
                f"os.{func.attr}", node.args, node.lineno
            )
          elif func.attr == "chdir":
            self._check_chdir_call(node)
        elif owner in self._shutil_aliases:
          if func.attr in _PY_BLOCKED_SHUTIL_ATTRS:
            self.violations.append(
                GuardViolation(
                    rule_id="PY_BLOCKED_SHUTIL_CALL",
                    message=f"Calling `shutil.{func.attr}()` is prohibited.",
                    line=node.lineno,
                )
            )
      elif (
          isinstance(func.value, ast.Attribute)
          and isinstance(func.value.value, ast.Name)
          and func.value.value.id in self._os_aliases
          and func.value.attr == "environ"
          and func.attr in ("update", "pop", "popitem", "clear", "setdefault")
      ):
        self.violations.append(
            GuardViolation(
                rule_id="PY_ENV_MUTATION",
                message=f"Calling `os.environ.{func.attr}()` is prohibited.",
                line=node.lineno,
            )
        )

      # Check pathlib.Path(...).unlink() / .rmdir() / .rename() / .replace() / .write_*()
      if func.attr in ("unlink", "rmdir", "rename", "replace"):
        target_lit = self._resolve_path_receiver_literal(func.value)
        if target_lit is None or not _is_strictly_within_workdir(
            target_lit, self.work_dir
        ):
          self.violations.append(
              GuardViolation(
                  rule_id="OUTSIDE_WORKDIR_DELETE",
                  message=(
                      f"Path `{func.attr}()` outside the isolated job workdir"
                      " is prohibited."
                  ),
                  line=node.lineno,
              )
          )
      elif func.attr in ("write_text", "write_bytes"):
        target_lit = self._resolve_path_receiver_literal(func.value)
        if target_lit is not None and not _is_strictly_within_workdir(
            target_lit, self.work_dir
        ):
          self.violations.append(
              GuardViolation(
                  rule_id="OUTSIDE_WORKDIR_WRITE",
                  message=(
                      f"Writing to path {target_lit!r} outside the job workdir"
                      " is prohibited."
                  ),
                  line=node.lineno,
              )
          )
      elif func.attr == "open":
        target_lit = self._resolve_path_receiver_literal(func.value)
        mode = self._extract_open_mode(node, mode_arg_index=0)
        if (
            target_lit is not None
            and any(ch in mode for ch in ("w", "a", "x", "+"))
            and not _is_strictly_within_workdir(target_lit, self.work_dir)
        ):
          self.violations.append(
              GuardViolation(
                  rule_id="OUTSIDE_WORKDIR_WRITE",
                  message=(
                      f"Opening path {target_lit!r} for write outside the job"
                      " workdir is prohibited."
                  ),
                  line=node.lineno,
              )
          )

    self.generic_visit(node)

  def _resolve_path_receiver_literal(self, receiver: ast.AST) -> str | None:
    lit = self._extract_path_constructor_literal(receiver)
    if lit is not None:
      return lit
    if isinstance(receiver, ast.Name) and receiver.id in self._path_vars:
      return self._path_vars[receiver.id]
    return None

  def _extract_open_mode(
      self, node: ast.Call, *, mode_arg_index: int = 1
  ) -> str:
    if len(node.args) > mode_arg_index:
      lit = _literal_str(node.args[mode_arg_index])
      if lit is not None:
        return lit
    for kw in node.keywords:
      if kw.arg == "mode":
        lit = _literal_str(kw.value)
        if lit is not None:
          return lit
    return "r"

  def _check_open_call(self, node: ast.Call) -> None:
    if not node.args:
      return
    path_lit = _literal_str(node.args[0])
    if path_lit is None:
      path_lit = self._resolve_path_receiver_literal(node.args[0])
    if path_lit is None:
      return
    mode = self._extract_open_mode(node, mode_arg_index=1)
    if any(ch in mode for ch in ("w", "a", "x", "+")):
      if not _is_strictly_within_workdir(path_lit, self.work_dir):
        self.violations.append(
            GuardViolation(
                rule_id="OUTSIDE_WORKDIR_WRITE",
                message=(
                    f"Writing to {path_lit!r} outside the job workdir is"
                    " prohibited."
                ),
                line=node.lineno,
            )
        )

  def _check_delete_or_move_call(
      self, call_name: str, args: Sequence[ast.AST], lineno: int
  ) -> None:
    if not args:
      self.violations.append(
          GuardViolation(
              rule_id="OUTSIDE_WORKDIR_DELETE",
              message=f"`{call_name}()` requires a literal path in workdir.",
              line=lineno,
          )
      )
      return
    for arg in args[:2]:
      lit = _literal_str(arg)
      if lit is None:
        lit = self._resolve_path_receiver_literal(arg)
      if lit is None or not _is_strictly_within_workdir(lit, self.work_dir):
        self.violations.append(
            GuardViolation(
                rule_id="OUTSIDE_WORKDIR_DELETE",
                message=(
                    f"`{call_name}()` outside the isolated job workdir is"
                    " prohibited."
                ),
                line=lineno,
            )
        )
        return

  def _check_chdir_call(self, node: ast.Call) -> None:
    if not node.args:
      return
    lit = _literal_str(node.args[0])
    if lit is None or not _is_strictly_within_workdir(lit, self.work_dir):
      self.violations.append(
          GuardViolation(
              rule_id="OUTSIDE_WORKDIR_CHDIR",
              message=(
                  "`os.chdir()` outside the isolated job workdir is prohibited."
              ),
              line=node.lineno,
          )
      )


def _inspect_ael(
    script_text: str, work_dir: str | None
) -> list[GuardViolation]:
  """Inspects AEL script text for shell, delete, and path-traversal hazards."""
  violations: list[GuardViolation] = []
  stripped = _AEL_COMMENT_RE.sub(" ", script_text)

  for match in _AEL_BLOCKED_CALL_RE.finditer(stripped):
    fn_name = match.group(1)
    violations.append(
        GuardViolation(
            rule_id="AEL_BLOCKED_CALL",
            message=f"AEL function `{fn_name}()` is prohibited.",
        )
    )

  for match in _AEL_DELETE_CALL_RE.finditer(stripped):
    fn_name = match.group(1)
    lit_arg = match.group(3)
    if lit_arg is None or not _is_strictly_within_workdir(lit_arg, work_dir):
      violations.append(
          GuardViolation(
              rule_id="AEL_OUTSIDE_WORKDIR_DELETE",
              message=(
                  f"AEL `{fn_name}()` outside the isolated job workdir is"
                  " prohibited."
              ),
          )
      )

  for match in _AEL_FOPEN_WRITE_RE.finditer(stripped):
    target_path = match.group(1)
    if not _is_strictly_within_workdir(target_path, work_dir):
      violations.append(
          GuardViolation(
              rule_id="AEL_OUTSIDE_WORKDIR_WRITE",
              message=(
                  f"AEL `fopen({target_path!r}, ...)` write outside the job"
                  " workdir is prohibited."
              ),
          )
      )

  for match in _AEL_STRING_LITERAL_RE.finditer(stripped):
    val = (
        match.group(1) if match.group(1) is not None else (match.group(2) or "")
    )
    if _has_path_traversal(val):
      violations.append(
          GuardViolation(
              rule_id="PATH_TRAVERSAL",
              message="Parent-directory traversal (`..`) in AEL is prohibited.",
          )
      )
    elif _SENSITIVE_SYSTEM_PATH_RE.search(val):
      violations.append(
          GuardViolation(
              rule_id="SENSITIVE_SYSTEM_PATH",
              message=(
                  f"Accessing protected system path {val!r} in AEL is"
                  " prohibited."
              ),
          )
      )

  return violations


def _inspect_netlist(
    script_text: str, work_dir: str | None
) -> list[GuardViolation]:
  """Inspects ADS/SPICE netlists for unsafe `#include` paths or shell escapes."""
  violations: list[GuardViolation] = []
  for lineno, raw_line in enumerate(script_text.splitlines(), start=1):
    # ADS netlists use ';' for comments; preserve '#include' preprocessor lines.
    code_line = raw_line.split(";", 1)[0]
    if not code_line.strip():
      continue

    if _NETLIST_SHELL_ESCAPE_RE.search(code_line):
      violations.append(
          GuardViolation(
              rule_id="NETLIST_SHELL_ESCAPE",
              message="Shell escapes in netlists are prohibited.",
              line=lineno,
          )
      )

    inc_match = _NETLIST_DIRECTIVE_PATH_RE.match(code_line)
    if inc_match:
      inc_path = (
          inc_match.group(1) or inc_match.group(2) or inc_match.group(3) or ""
      )
      if not _is_strictly_within_workdir(inc_path, work_dir):
        violations.append(
            GuardViolation(
                rule_id="NETLIST_UNSAFE_INCLUDE",
                message=(
                    f"Netlist include path {inc_path!r} outside the job workdir"
                    " is prohibited."
                ),
                line=lineno,
            )
        )

    for fp_match in _NETLIST_FILE_PARAM_RE.finditer(code_line):
      fval = fp_match.group(1)
      if _has_path_traversal(fval) or _SENSITIVE_SYSTEM_PATH_RE.search(fval):
        violations.append(
            GuardViolation(
                rule_id="NETLIST_UNSAFE_FILE_PATH",
                message=f"Unsafe netlist file parameter {fval!r}.",
                line=lineno,
            )
        )

    if _TRAVERSAL_SEGMENT_RE.search(code_line):
      violations.append(
          GuardViolation(
              rule_id="PATH_TRAVERSAL",
              message=(
                  "Parent-directory traversal (`..`) in netlist is prohibited."
              ),
              line=lineno,
          )
      )

  return violations


def _inspect_cli_string(
    cli_text: str, work_dir: str | None
) -> list[GuardViolation]:
  """Inspects a raw CLI argument string for metacharacters and unsafe paths."""
  violations: list[GuardViolation] = []
  stripped_cli = cli_text.strip()
  if _CLI_SHELL_META_RE.search(stripped_cli):
    violations.append(
        GuardViolation(
            rule_id="CLI_SHELL_METACHAR",
            message=(
                "Shell chaining, redirection, or command substitution"
                " metacharacters in CLI arguments are prohibited."
            ),
        )
    )
  if _CLI_DESTRUCTIVE_CMD_RE.search(stripped_cli):
    violations.append(
        GuardViolation(
            rule_id="CLI_DESTRUCTIVE_COMMAND",
            message=(
                "Destructive file or network commands in CLI are prohibited."
            ),
        )
    )
  if _TRAVERSAL_SEGMENT_RE.search(stripped_cli):
    violations.append(
        GuardViolation(
            rule_id="PATH_TRAVERSAL",
            message="Parent-directory traversal (`..`) in CLI is prohibited.",
        )
    )
  for token in re.split(r"\s+", stripped_cli):
    clean = token.strip("\"'")
    if "=" in clean:
      clean = clean.split("=", 1)[1].strip("\"'")
    if _SENSITIVE_SYSTEM_PATH_RE.search(clean):
      violations.append(
          GuardViolation(
              rule_id="SENSITIVE_SYSTEM_PATH",
              message=(
                  f"CLI reference to protected path {clean!r} is prohibited."
              ),
          )
      )
    elif work_dir and _is_absolute_or_home(clean):
      pass
  return violations


def inspect_script(
    script_text: str,
    *,
    language: str = "python",
    work_dir: str | None = None,
) -> GuardResult:
  """Statically validates `script_text` before execution on an ADS host."""
  lang = language.strip().lower()
  if lang == "py":
    lang = "python"
  elif lang in ("ckt", "spice"):
    lang = "netlist"

  encoded = script_text.encode("utf-8", errors="replace")
  size_bytes = len(encoded)
  violations: list[GuardViolation] = []

  if size_bytes > MAX_SCRIPT_BYTES:
    violations.append(
        GuardViolation(
            rule_id="SCRIPT_TOO_LARGE",
            message=(
                f"Payload size ({size_bytes} bytes) exceeds the"
                f" {MAX_SCRIPT_BYTES}-byte (64 KB) limit."
            ),
        )
    )
    return GuardResult(
        ok=False,
        language=lang,
        size_bytes=size_bytes,
        violations=tuple(violations),
    )

  if lang not in ("python", "ael", "netlist", "cli", "json"):
    violations.append(
        GuardViolation(
            rule_id="UNSUPPORTED_LANGUAGE",
            message=f"Unsupported script language {language!r}.",
        )
    )
    return GuardResult(
        ok=False,
        language=lang,
        size_bytes=size_bytes,
        violations=tuple(violations),
    )

  if not script_text.strip() and lang != "cli":
    violations.append(
        GuardViolation(
            rule_id="EMPTY_SCRIPT",
            message="Script body must be non-empty.",
        )
    )
    return GuardResult(
        ok=False,
        language=lang,
        size_bytes=size_bytes,
        violations=tuple(violations),
    )

  for rule_id, pattern, message in _COMMON_BLOCKED_PATTERNS:
    match = pattern.search(script_text)
    if match:
      lineno = script_text.count("\n", 0, match.start()) + 1
      violations.append(
          GuardViolation(rule_id=rule_id, message=message, line=lineno)
      )

  if lang == "python":
    try:
      tree = ast.parse(script_text)
    except SyntaxError as exc:
      violations.append(
          GuardViolation(
              rule_id="PYTHON_SYNTAX_ERROR",
              message=f"Python syntax error: {exc.msg}",
              line=exc.lineno,
          )
      )
    else:
      visitor = _PythonSecurityVisitor(work_dir)
      visitor.visit(tree)
      violations.extend(visitor.violations)
  elif lang == "ael":
    violations.extend(_inspect_ael(script_text, work_dir))
  elif lang == "netlist":
    violations.extend(_inspect_netlist(script_text, work_dir))
  elif lang == "cli":
    violations.extend(_inspect_cli_string(script_text, work_dir))
  elif lang == "json":
    if _TRAVERSAL_SEGMENT_RE.search(script_text):
      violations.append(
          GuardViolation(
              rule_id="PATH_TRAVERSAL",
              message=(
                  "Parent-directory traversal (`..`) in JSON is prohibited."
              ),
          )
      )

  return GuardResult(
      ok=not violations,
      language=lang,
      size_bytes=size_bytes,
      violations=tuple(violations),
  )


def validate_script(
    code: str,
    *,
    language: str = "python",
    workdir: str | None = None,
) -> dict[str, Any]:
  """Validates `code` and returns a structured dict with `ok` and `blocked`."""
  return inspect_script(code, language=language, work_dir=workdir).to_dict()


def inspect_cli_args(
    args: Sequence[str],
    *,
    work_dir: str | None = None,
) -> GuardResult:
  """Validates an array of CLI flags/arguments for `launch_app` / `cli` jobs."""
  joined = " ".join(args)
  size_bytes = len(joined.encode("utf-8", errors="replace"))
  violations: list[GuardViolation] = []
  if size_bytes > MAX_SCRIPT_BYTES:
    violations.append(
        GuardViolation(
            rule_id="ARGS_TOO_LARGE",
            message=f"CLI arguments ({size_bytes} bytes) exceed 64 KB limit.",
        )
    )
    return GuardResult(
        ok=False,
        language="cli",
        size_bytes=size_bytes,
        violations=tuple(violations),
    )

  for arg in args:
    if "uninstall" in arg.lower():
      violations.append(
          GuardViolation(
              rule_id="BLOCKED_UNINSTALL_ARG",
              message="Uninstall arguments are prohibited.",
          )
      )
    violations.extend(_inspect_cli_string(arg, work_dir))
    for rule_id, pattern, message in _COMMON_BLOCKED_PATTERNS:
      if pattern.search(arg):
        violations.append(GuardViolation(rule_id=rule_id, message=message))

  return GuardResult(
      ok=not violations,
      language="cli",
      size_bytes=size_bytes,
      violations=tuple(violations),
  )


def inspect_vendor_arguments(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    work_dir: str | None = None,
) -> GuardResult:
  """Validates vendor MCP tool arguments, guarding Python code payloads."""
  raw_json = str(dict(arguments))
  encoded_len = len(raw_json.encode("utf-8", errors="replace"))
  if encoded_len > MAX_SCRIPT_BYTES:
    return GuardResult(
        ok=False,
        language="json",
        size_bytes=encoded_len,
        violations=(
            GuardViolation(
                rule_id="ARGUMENTS_TOO_LARGE",
                message=(
                    f"Vendor MCP arguments ({encoded_len} bytes) exceed the"
                    f" {MAX_SCRIPT_BYTES}-byte (64 KB) limit."
                ),
            ),
        ),
    )

  if tool_name == "execute_python":
    code = arguments.get("code")
    if not isinstance(code, str):
      return GuardResult(
          ok=False,
          language="python",
          size_bytes=encoded_len,
          violations=(
              GuardViolation(
                  rule_id="MISSING_PYTHON_CODE",
                  message="`execute_python` requires a string `code` argument.",
              ),
          ),
      )
    return inspect_script(code, language="python", work_dir=work_dir)

  violations: list[GuardViolation] = []

  def _walk_value(val: Any) -> None:
    if isinstance(val, str):
      if len(val.encode("utf-8", errors="replace")) > MAX_SCRIPT_BYTES:
        violations.append(
            GuardViolation(
                rule_id="SCRIPT_TOO_LARGE",
                message="Argument string exceeds 64 KB limit.",
            )
        )
        return
      for rule_id, pattern, message in _COMMON_BLOCKED_PATTERNS:
        if pattern.search(val):
          violations.append(GuardViolation(rule_id=rule_id, message=message))
      if _has_path_traversal(val):
        violations.append(
            GuardViolation(
                rule_id="PATH_TRAVERSAL",
                message="Parent-directory traversal (`..`) is prohibited.",
            )
        )
      elif _SENSITIVE_SYSTEM_PATH_RE.search(val):
        violations.append(
            GuardViolation(
                rule_id="SENSITIVE_SYSTEM_PATH",
                message=(
                    f"Accessing protected system path {val!r} is prohibited."
                ),
            )
        )
    elif isinstance(val, Mapping):
      for v in val.values():
        _walk_value(v)
    elif isinstance(val, (list, tuple)):
      for item in val:
        _walk_value(item)

  _walk_value(arguments)
  return GuardResult(
      ok=not violations,
      language="json",
      size_bytes=encoded_len,
      violations=tuple(violations),
  )
