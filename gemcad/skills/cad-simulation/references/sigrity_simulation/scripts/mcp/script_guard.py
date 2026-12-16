"""Static AST, Tcl-token, and regex safety guard for Sigrity MCP scripts.

Enforces the Q9 / G8 security contract across Tcl, Python, JSON, and CLI batch
payloads:
  1. Maximum payload size <= 64 KB (65,536 bytes).
  2. Tcl: blocks `exec` (including `::exec`, `[exec ...]`, hex/octal/backslash
     obfuscation, `auto_execok`, `bgexec`, `eval`, `uplevel`, `interp`,
     `rename`,
     `load`, dynamic `$var` command dispatch), command-pipeline `open "|..."`,
     `socket` / `http`, and file deletes/renames outside the job workdir or
     using `..` traversal.
  3. Python: AST + regex dual inspection blocking `subprocess`, `os.system`,
     `os.popen`, `os.spawn*`, `os.exec*`, `os.kill`, `ctypes`, `socket`,
     `winreg`, `urllib`, `http`, `shutil.rmtree`, outside-workdir or `..` file
     deletes (`os.remove`, `os.unlink`, `Path.unlink`), `eval`, `exec`,
     `compile`, `__import__`, `getattr` escapes, and dunder sandbox escapes.
  4. Cross-language / CLI: blocks process termination (`taskkill`,
     `Stop-Process`, `tskill`, `wmic`), registry edits (`reg add/delete/import`,
     `HKEY_`, `HKLM:`, `HKCU:`), and license environment edits (`CDS_LIC_FILE`,
     `LM_LICENSE_FILE`, `*_LICENSE_FILE`, `setx`).
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
import dataclasses
import json
import re
import shlex
from typing import Any

MAX_SCRIPT_BYTES = 64 * 1024  # 65,536 bytes

_BLOCKED_PY_IMPORTS: frozenset[str] = frozenset({
    "_posixsubprocess",
    "builtins",
    "ctypes",
    "ftplib",
    "http",
    "importlib",
    "multiprocessing",
    "nt",
    "paramiko",
    "posix",
    "pty",
    "resource",
    "signal",
    "socket",
    "socketserver",
    "ssl",
    "subprocess",
    "telnetlib",
    "urllib",
    "webbrowser",
    "winreg",
})

_BLOCKED_PY_BUILTINS: frozenset[str] = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "eval",
    "exec",
    "globals",
    "input",
    "locals",
    "vars",
})

_BLOCKED_DUNDER_ATTRS: frozenset[str] = frozenset({
    "__bases__",
    "__builtins__",
    "__class__",
    "__closure__",
    "__code__",
    "__globals__",
    "__import__",
    "__loader__",
    "__mro__",
    "__spec__",
    "__subclasses__",
})

_BLOCKED_OS_ATTRS: frozenset[str] = frozenset({
    "_exit",
    "abort",
    "chdir",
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
    "removedirs",
    "rmdir",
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

_DELETE_OS_ATTRS: frozenset[str] = frozenset({
    "remove",
    "rename",
    "replace",
    "unlink",
})

_BLOCKED_SHUTIL_ATTRS: frozenset[str] = frozenset({
    "move",
    "rmtree",
})

_BLOCKED_SYS_ATTRS: frozenset[str] = frozenset({
    "modules",
})

# Cross-language process-kill, registry, and license-tampering patterns.
_PROCESS_KILL_RE = re.compile(
    r"(?:\btaskkill(?:\.exe)?\b|\bstop-process\b|\btskill(?:\.exe)?\b|"
    r"\bwmic\b[^\n;]*\bprocess\b[^\n;]*\b(?:delete|call\s+terminate)\b)",
    re.IGNORECASE,
)

_REGISTRY_EDIT_RE = re.compile(
    r"(?:\breg(?:\.exe)?\s+(?:add|delete|import|restore|load|save|copy)\b|"
    r"\bhkey_(?:local_machine|current_user|classes_root|users|current_config)\b|"
    r"\b(?:hklm|hkcu|hkcr|hku):[\\/]?|\bnew-itemproperty\b|\bset-itemproperty\b|"
    r"\bremove-itemproperty\b)",
    re.IGNORECASE,
)

_LICENSE_EDIT_RE = re.compile(
    r"(?:\b(?:cds_lic_file|lm_license_file|cdslmd_license_file|"
    r"sigrity_license_file|[a-z0-9_]+_license_file)\b|\bsetx(?:\.exe)?\b)",
    re.IGNORECASE,
)

_POWERSHELL_DELETE_OUTSIDE_RE = re.compile(
    r"(?:\bremove-item\b|"
    r"\b(?:del|erase|rmdir|rd|rm|ri)\b[^\n;]*(?:\.\.|[a-z]:[\\/]?|\\\\|"
    r"\$env:|\$home\b|~[\\/]|(?:^|[\s\"'])/(?:etc|usr|var|tmp|home|root|opt)\b))",
    re.IGNORECASE,
)

# Tcl escape sequences (`\xHH`, `\uHHHH`, `\ooo`, backslash-newline, `\c`).
_TCL_LINE_CONT_RE = re.compile(r"\\\r?\n[ \t]*")
_TCL_HEX_RE = re.compile(r"\\x([0-9A-Fa-f]{1,2})")
_TCL_UNI_RE = re.compile(r"\\u([0-9A-Fa-f]{1,4})")
_TCL_OCT_RE = re.compile(r"\\([0-7]{1,3})")
_TCL_SIMPLE_ESC_RE = re.compile(r"\\([A-Za-z_:|./-])")

# Command boundary in Tcl: start of line, `;`, `[`, or `{` plus whitespace.
_TCL_CMD_BOUNDARY = r"(?:^|[;\[\{\n\r])\s*(?:::)?"

_TCL_BLOCKED_CMDS_RE = re.compile(
    _TCL_CMD_BOUNDARY
    + r"(exec|auto_execok|bgexec|socket|eval|uplevel|interp|rename|load|"
    r"source)\b",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_DYNAMIC_CMD_RE = re.compile(
    r"(?:^|[;\[\n\r])\s*(?:\$[A-Za-z_:{]|\[(?:set|string|format|concat|"
    r"join|lindex|subst)\b)",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_PKG_BLOCKED_RE = re.compile(
    _TCL_CMD_BOUNDARY + r"package\s+require\s+(?:http|tls|expect|twapi|dde)\b",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_HTTP_NS_RE = re.compile(r"\bhttp::[A-Za-z_]+", re.IGNORECASE)

# Bare Tcl `open` (NOT `sigrity::open`) with pipe `|...` or dynamic pipe.
_TCL_OPEN_PIPE_RE = re.compile(
    r"(?:^|[;\[\{\n\r])\s*(?:::)?open\s+"
    r"(?:[\"\{]+\s*\||\|\S|\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}]+\})|"
    r"\[\s*(?:list|concat|format|join|string)\b[^\]]*\|)",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_PIPE_LITERAL_RE = re.compile(r"[\"\{]\s*\|[A-Za-z0-9_./\\-]+")
_TCL_BARE_OPEN_RE = re.compile(
    r"(?:^|[;\[\{\n\r])\s*(?:::)?open\b",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_FILE_MUTATE_RE = re.compile(
    _TCL_CMD_BOUNDARY + r"file\s+(delete|rename|copy)\b([^\n;\]]*)",
    re.IGNORECASE | re.MULTILINE,
)

_TCL_CD_OUTSIDE_RE = re.compile(
    _TCL_CMD_BOUNDARY + r"cd\s+([^\n;\]]+)",
    re.IGNORECASE | re.MULTILINE,
)

_CLI_SHELL_META_RE = re.compile(r"[;&|`$><\r\n]")


@dataclasses.dataclass(frozen=True)
class GuardResult:
  """Structured outcome of static script safety inspection."""

  ok: bool
  blocked: bool
  language: str
  size_bytes: int
  violations: list[dict[str, Any]]
  warnings: list[dict[str, Any]]

  @property
  def allowed(self) -> bool:
    return self.ok

  def to_dict(self) -> dict[str, Any]:
    return {
        "ok": self.ok,
        "blocked": self.blocked,
        "language": self.language,
        "size_bytes": self.size_bytes,
        "max_bytes": MAX_SCRIPT_BYTES,
        "violations": list(self.violations),
        "warnings": list(self.warnings),
    }


def _unescape_tcl_for_scan(script: str, *, join_cont: str = " ") -> str:
  """Resolves Tcl continuations and character escapes to expose obfuscated verbs."""
  text = _TCL_LINE_CONT_RE.sub(join_cont, script)
  text = _TCL_HEX_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
  text = _TCL_UNI_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
  text = _TCL_OCT_RE.sub(lambda m: chr(int(m.group(1), 8)), text)
  text = _TCL_SIMPLE_ESC_RE.sub(r"\1", text)
  return text


def _strip_tcl_comment_lines(script: str) -> str:
  """Replaces full-line Tcl `#` comments with blank lines, preserving line numbers."""
  out: list[str] = []
  for line in script.splitlines():
    if line.lstrip().startswith("#"):
      out.append("")
    else:
      out.append(line)
  return "\n".join(out)


def _is_safe_relative_workdir_path(raw_target: str, work_dir: str = "") -> bool:
  """Returns True only when `raw_target` stays strictly inside `work_dir`."""
  cleaned = raw_target.strip().strip("\"'{} ")
  if not cleaned:
    return False
  if any(ch in cleaned for ch in ("$", "[", "]", "`", "~")):
    return False
  norm = cleaned.replace("\\", "/")
  segments = [seg for seg in norm.split("/") if seg and seg != "."]
  if ".." in segments:
    return False

  # Check absolute Windows drive/UNC or POSIX root paths.
  is_win_abs = bool(re.match(r"^[A-Za-z]:", cleaned)) or cleaned.startswith(
      "\\\\"
  )
  is_posix_abs = cleaned.startswith("/")
  if is_win_abs or is_posix_abs:
    if not work_dir.strip():
      return False
    wd_norm = work_dir.strip().replace("\\", "/").rstrip("/").lower()
    cand_norm = norm.rstrip("/").lower()
    return cand_norm.startswith(wd_norm + "/")
  return True


def _eval_const_str(node: ast.AST | None) -> str | None:
  """Evaluates compile-time string constants, `+` concatenations, and f-strings."""
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return node.value
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
    left = _eval_const_str(node.left)
    right = _eval_const_str(node.right)
    if left is not None and right is not None:
      return left + right
  if isinstance(node, ast.JoinedStr):
    parts: list[str] = []
    for val in node.values:
      if isinstance(val, ast.FormattedValue):
        inner = _eval_const_str(val.value)
        if inner is None:
          return None
        parts.append(inner)
      else:
        part = _eval_const_str(val)
        if part is None:
          return None
        parts.append(part)
    return "".join(parts)
  return None


def _root_identifier(node: ast.AST) -> str:
  cur: ast.AST | None = node
  while isinstance(cur, (ast.Attribute, ast.Subscript)):
    cur = cur.value
  if isinstance(cur, ast.Call):
    return _root_identifier(cur.func)
  if isinstance(cur, ast.Name):
    return cur.id
  return ""


def _scan_common_patterns(text: str, violations: list[dict[str, Any]]) -> None:
  """Scans cross-language forbidden patterns (process kill, registry, license)."""
  m_kill = _PROCESS_KILL_RE.search(text)
  if m_kill:
    line = text.count("\n", 0, m_kill.start()) + 1
    violations.append({
        "code": "BLOCKED_PROCESS_KILL",
        "message": (
            f"Process termination command {m_kill.group(0)!r} is forbidden;"
            " use cancel_job or close_app to stop server-owned PIDs safely."
        ),
        "line": line,
    })

  m_reg = _REGISTRY_EDIT_RE.search(text)
  if m_reg:
    line = text.count("\n", 0, m_reg.start()) + 1
    violations.append({
        "code": "BLOCKED_REGISTRY_EDIT",
        "message": (
            f"Windows registry access/modification {m_reg.group(0)!r} is"
            " forbidden in MCP scripts."
        ),
        "line": line,
    })

  m_lic = _LICENSE_EDIT_RE.search(text)
  if m_lic:
    line = text.count("\n", 0, m_lic.start()) + 1
    violations.append({
        "code": "BLOCKED_LICENSE_EDIT",
        "message": (
            f"License environment modification ({m_lic.group(0)!r}) is"
            " forbidden; use check_license to inspect FlexLM seats read-only."
        ),
        "line": line,
    })

  m_ps_del = _POWERSHELL_DELETE_OUTSIDE_RE.search(text)
  if m_ps_del:
    line = text.count("\n", 0, m_ps_del.start()) + 1
    violations.append({
        "code": "BLOCKED_OUTSIDE_DELETE",
        "message": (
            "Deleting files outside the job workdir or via '..' traversal"
            f" ({m_ps_del.group(0)!r}) is forbidden."
        ),
        "line": line,
    })


def _inspect_tcl(
    script: str, *, work_dir: str, violations: list[dict[str, Any]]
) -> None:
  """Scans Tcl batch scripts after stripping full-line comments and unescaping."""
  stripped = _strip_tcl_comment_lines(script)
  unescaped = _unescape_tcl_for_scan(stripped, join_cont=" ")
  collapsed_cont = _unescape_tcl_for_scan(stripped, join_cont="")
  _scan_common_patterns(stripped, violations)
  if unescaped != stripped:
    _scan_common_patterns(unescaped, violations)

  scan_variants = (
      [unescaped]
      if collapsed_cont == unescaped
      else [unescaped, collapsed_cont]
  )
  for candidate in scan_variants:
    for m in _TCL_BLOCKED_CMDS_RE.finditer(candidate):
      verb = m.group(1).lower()
      line = candidate.count("\n", 0, m.start()) + 1
      code = "BLOCKED_TCL_SOCKET" if verb == "socket" else "BLOCKED_TCL_EXEC"
      violations.append({
          "code": code,
          "message": f"Tcl command '{verb}' is blocked by script_guard.",
          "line": line,
      })

  for m in _TCL_DYNAMIC_CMD_RE.finditer(unescaped):
    line = unescaped.count("\n", 0, m.start()) + 1
    violations.append({
        "code": "BLOCKED_TCL_DYNAMIC_DISPATCH",
        "message": (
            "Dynamic Tcl command invocation ($var or [set/string/concat ...]"
            " in command position) is blocked by script_guard."
        ),
        "line": line,
    })

  for m in _TCL_PKG_BLOCKED_RE.finditer(unescaped):
    line = unescaped.count("\n", 0, m.start()) + 1
    violations.append({
        "code": "BLOCKED_TCL_PACKAGE",
        "message": f"Tcl '{m.group(0).strip()}' is blocked by script_guard.",
        "line": line,
    })

  m_http = _TCL_HTTP_NS_RE.search(unescaped)
  if m_http:
    line = unescaped.count("\n", 0, m_http.start()) + 1
    violations.append({
        "code": "BLOCKED_TCL_SOCKET",
        "message": f"Network call '{m_http.group(0)}' is blocked.",
        "line": line,
    })

  m_pipe = _TCL_OPEN_PIPE_RE.search(unescaped)
  if m_pipe:
    line = unescaped.count("\n", 0, m_pipe.start()) + 1
    violations.append({
        "code": "BLOCKED_TCL_OPEN_PIPE",
        "message": (
            "Tcl command pipeline 'open \"|...\"' (or dynamic open target) is"
            " blocked by script_guard."
        ),
        "line": line,
    })
  elif _TCL_BARE_OPEN_RE.search(unescaped) and _TCL_PIPE_LITERAL_RE.search(
      unescaped
  ):
    m_lit = _TCL_PIPE_LITERAL_RE.search(unescaped)
    line = unescaped.count("\n", 0, m_lit.start() if m_lit else 0) + 1
    violations.append({
        "code": "BLOCKED_TCL_OPEN_PIPE",
        "message": (
            "Tcl command pipeline literal '|...' with 'open' is blocked."
        ),
        "line": line,
    })

  for m in _TCL_FILE_MUTATE_RE.finditer(unescaped):
    subcmd = m.group(1).lower()
    rest = m.group(2).strip()
    line = unescaped.count("\n", 0, m.start()) + 1
    raw_tokens = re.findall(r"\{[^}]*\}|\"[^\"]*\"|\S+", rest)
    path_tokens = [t for t in raw_tokens if not t.startswith("-") or t == "--"]
    path_tokens = [t for t in path_tokens if t != "--"]
    if not path_tokens:
      violations.append({
          "code": "BLOCKED_OUTSIDE_DELETE",
          "message": (
              f"Tcl 'file {subcmd}' without explicit safe path is blocked."
          ),
          "line": line,
      })
      continue
    for tok in path_tokens:
      if not _is_safe_relative_workdir_path(tok, work_dir):
        violations.append({
            "code": "BLOCKED_OUTSIDE_DELETE",
            "message": (
                f"Tcl 'file {subcmd}' target {tok!r} escapes the job workdir or"
                " uses '..' traversal."
            ),
            "line": line,
        })

  for m in _TCL_CD_OUTSIDE_RE.finditer(unescaped):
    target = m.group(1).strip()
    if not _is_safe_relative_workdir_path(target, work_dir):
      line = unescaped.count("\n", 0, m.start()) + 1
      violations.append({
          "code": "BLOCKED_OUTSIDE_WORKDIR",
          "message": (
              f"Tcl 'cd {target}' outside the job workdir is blocked by"
              " script_guard."
          ),
          "line": line,
      })


class _PythonGuardVisitor(ast.NodeVisitor):
  """Walks Python AST to detect forbidden imports, calls, deletes, and escapes."""

  def __init__(self, *, work_dir: str) -> None:
    self.work_dir = work_dir
    self.violations: list[dict[str, Any]] = []
    self._module_aliases: dict[str, str] = {}
    self._blocked_aliases: dict[str, str] = {}
    self._delete_aliases: dict[str, str] = {}
    self._path_vars: set[str] = set()

  def _add(self, code: str, message: str, lineno: int) -> None:
    entry = {"code": code, "message": message, "line": lineno}
    if entry not in self.violations:
      self.violations.append(entry)

  def visit_Import(self, node: ast.Import) -> None:  # pylint: disable=invalid-name
    for alias in node.names:
      root = alias.name.split(".", 1)[0]
      bound = alias.asname or root
      self._module_aliases[bound] = alias.name
      if root in _BLOCKED_PY_IMPORTS:
        self._add(
            "BLOCKED_PY_IMPORT",
            f"Importing module '{alias.name}' is blocked by script_guard.",
            node.lineno,
        )
    self.generic_visit(node)

  def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # pylint: disable=invalid-name
    """Inspects `from ... import ...` bindings and aliases."""
    mod = node.module or ""
    root = mod.split(".", 1)[0]
    if root in _BLOCKED_PY_IMPORTS:
      self._add(
          "BLOCKED_PY_IMPORT",
          f"Importing from '{mod}' is blocked by script_guard.",
          node.lineno,
      )
    for alias in node.names:
      imp = alias.name
      bound = alias.asname or imp
      if root == "os" and imp in _BLOCKED_OS_ATTRS:
        self._blocked_aliases[bound] = f"os.{imp}"
        self._add(
            "BLOCKED_PY_OS_CALL",
            f"Importing 'os.{imp}' is blocked by script_guard.",
            node.lineno,
        )
      elif root == "os" and imp in _DELETE_OS_ATTRS:
        self._delete_aliases[bound] = f"os.{imp}"
      elif root == "shutil" and imp in _BLOCKED_SHUTIL_ATTRS:
        self._blocked_aliases[bound] = f"shutil.{imp}"
        self._add(
            "BLOCKED_OUTSIDE_DELETE",
            f"Importing 'shutil.{imp}' is blocked by script_guard.",
            node.lineno,
        )
      elif root == "sys" and imp in _BLOCKED_SYS_ATTRS:
        self._blocked_aliases[bound] = f"sys.{imp}"
        self._add(
            "BLOCKED_PY_SYS_ATTR",
            f"Importing 'sys.{imp}' is blocked by script_guard.",
            node.lineno,
        )
      elif root == "pathlib":
        self._module_aliases[bound] = f"pathlib.{imp}"
    self.generic_visit(node)

  def visit_Name(self, node: ast.Name) -> None:  # pylint: disable=invalid-name
    if node.id in ("__builtins__", "__import__"):
      self._add(
          "BLOCKED_PY_BUILTIN",
          f"Identifier '{node.id}' is blocked by script_guard.",
          node.lineno,
      )
    self.generic_visit(node)

  def visit_Attribute(self, node: ast.Attribute) -> None:  # pylint: disable=invalid-name
    """Blocks dunder introspection and forbidden `os`/`shutil`/`sys` attrs."""
    if node.attr in _BLOCKED_DUNDER_ATTRS:
      self._add(
          "BLOCKED_PY_DUNDER",
          f"Attribute '{node.attr}' introspection is blocked by script_guard.",
          node.lineno,
      )
    owner_root = _root_identifier(node.value)
    resolved_root = self._module_aliases.get(owner_root, owner_root).split(
        ".", 1
    )[0]
    if resolved_root == "os" and node.attr in _BLOCKED_OS_ATTRS:
      self._add(
          "BLOCKED_PY_OS_CALL",
          f"Access to 'os.{node.attr}' is blocked by script_guard.",
          node.lineno,
      )
    elif resolved_root == "shutil" and node.attr in _BLOCKED_SHUTIL_ATTRS:
      self._add(
          "BLOCKED_OUTSIDE_DELETE",
          f"Access to 'shutil.{node.attr}' is blocked by script_guard.",
          node.lineno,
      )
    elif resolved_root == "sys" and node.attr in _BLOCKED_SYS_ATTRS:
      self._add(
          "BLOCKED_PY_SYS_ATTR",
          f"Access to 'sys.{node.attr}' is blocked by script_guard.",
          node.lineno,
      )
    self.generic_visit(node)

  def visit_Assign(self, node: ast.Assign) -> None:  # pylint: disable=invalid-name
    """Tracks local aliases to blocked modules/builtins and env mutations."""
    if isinstance(node.value, ast.Name):
      src = node.value.id
      for tgt in node.targets:
        if isinstance(tgt, ast.Name):
          if src in self._module_aliases:
            self._module_aliases[tgt.id] = self._module_aliases[src]
          if src in self._blocked_aliases:
            self._blocked_aliases[tgt.id] = self._blocked_aliases[src]
          elif src in _BLOCKED_PY_BUILTINS:
            self._blocked_aliases[tgt.id] = src
          if src in self._delete_aliases:
            self._delete_aliases[tgt.id] = self._delete_aliases[src]
    for tgt in node.targets:
      if isinstance(tgt, ast.Subscript):
        root = _root_identifier(tgt.value)
        if self._module_aliases.get(root, root).startswith("os"):
          self._add(
              "BLOCKED_ENV_MUTATION",
              "Mutating os.environ is blocked by script_guard.",
              node.lineno,
          )
    self.generic_visit(node)

  def _check_delete_arg(
      self, arg_node: ast.AST | None, label: str, lineno: int
  ) -> None:
    const_val = _eval_const_str(arg_node)
    if const_val is None or not _is_safe_relative_workdir_path(
        const_val, self.work_dir
    ):
      self._add(
          "BLOCKED_OUTSIDE_DELETE",
          f"'{label}' target must be a constant relative path inside the job"
          " workdir without '..' traversal.",
          lineno,
      )

  def visit_Call(self, node: ast.Call) -> None:  # pylint: disable=invalid-name
    """Checks function/method invocations against blocked APIs and paths."""
    if isinstance(node.func, ast.Name):
      fn = node.func.id
      if fn in _BLOCKED_PY_BUILTINS:
        self._add(
            "BLOCKED_PY_BUILTIN",
            f"Builtin '{fn}()' is blocked by script_guard.",
            node.lineno,
        )
      elif fn in self._blocked_aliases:
        self._add(
            "BLOCKED_PY_CALL",
            f"Call to '{self._blocked_aliases[fn]}' via '{fn}()' is blocked.",
            node.lineno,
        )
      elif fn in self._delete_aliases:
        arg0 = node.args[0] if node.args else None
        self._check_delete_arg(arg0, self._delete_aliases[fn], node.lineno)
      elif fn == "getattr":
        self._add(
            "BLOCKED_PY_DYNAMIC_ATTR",
            "Builtin 'getattr()' is blocked in MCP batch Python scripts.",
            node.lineno,
        )
      elif fn == "open" and node.args:
        path_val = _eval_const_str(node.args[0])
        mode_val = _eval_const_str(node.args[1]) if len(node.args) >= 2 else "r"
        for kw in node.keywords:
          if kw.arg == "mode":
            mode_val = _eval_const_str(kw.value)
        if path_val is not None and ".." in path_val.replace("\\", "/").split(
            "/"
        ):
          self._add(
              "BLOCKED_PATH_TRAVERSAL",
              f"open({path_val!r}) with '..' path traversal is blocked.",
              node.lineno,
          )
        elif mode_val is None or any(
            c in mode_val for c in ("w", "a", "x", "+")
        ):
          if path_val is None or not _is_safe_relative_workdir_path(
              path_val, self.work_dir
          ):
            self._add(
                "BLOCKED_OUTSIDE_WRITE",
                "Writable open() must target a constant relative path inside"
                " the job workdir.",
                node.lineno,
            )

    elif isinstance(node.func, ast.Attribute):
      attr = node.func.attr
      owner_root = _root_identifier(node.func.value)
      resolved_root = self._module_aliases.get(owner_root, owner_root).split(
          ".", 1
      )[0]
      if resolved_root == "os" and attr in _DELETE_OS_ATTRS:
        arg0 = node.args[0] if node.args else None
        self._check_delete_arg(arg0, f"os.{attr}", node.lineno)
      elif attr in ("unlink", "rmdir"):
        receiver_path: str | None = None
        if isinstance(node.func.value, ast.Call) and node.func.value.args:
          receiver_path = _eval_const_str(node.func.value.args[0])
        if receiver_path is None or not _is_safe_relative_workdir_path(
            receiver_path, self.work_dir
        ):
          self._add(
              "BLOCKED_OUTSIDE_DELETE",
              f"Path.{attr}() outside the job workdir or on a dynamic/traversal"
              " path is blocked.",
              node.lineno,
          )
      elif attr in ("write_text", "write_bytes"):
        if isinstance(node.func.value, ast.Call) and node.func.value.args:
          receiver_path = _eval_const_str(node.func.value.args[0])
          if receiver_path is not None and not _is_safe_relative_workdir_path(
              receiver_path, self.work_dir
          ):
            self._add(
                "BLOCKED_OUTSIDE_WRITE",
                f"Path.{attr}() outside the job workdir is blocked.",
                node.lineno,
            )
    self.generic_visit(node)


def _inspect_python(
    script: str, *, work_dir: str, violations: list[dict[str, Any]]
) -> None:
  """Performs AST + regex inspection on Python batch scripts."""
  _scan_common_patterns(script, violations)
  try:
    tree = ast.parse(script, mode="exec")
  except SyntaxError as exc:
    violations.append({
        "code": "PYTHON_SYNTAX_ERROR",
        "message": f"Python syntax error at line {exc.lineno}: {exc.msg}",
        "line": exc.lineno or 1,
    })
    return

  visitor = _PythonGuardVisitor(work_dir=work_dir)
  visitor.visit(tree)
  violations.extend(visitor.violations)


def _inspect_json(
    script: str, *, work_dir: str, violations: list[dict[str, Any]]
) -> None:
  """Validates Commander JSON command payloads."""
  _scan_common_patterns(script, violations)
  try:
    parsed = json.loads(script)
  except json.JSONDecodeError as exc:
    violations.append({
        "code": "JSON_SYNTAX_ERROR",
        "message": f"Invalid JSON payload at line {exc.lineno}: {exc.msg}",
        "line": exc.lineno,
    })
    return

  def _walk(val: Any) -> None:
    if isinstance(val, str):
      if ".." in val.replace("\\", "/").split("/"):
        violations.append({
            "code": "BLOCKED_PATH_TRAVERSAL",
            "message": f"JSON value {val!r} contains '..' path traversal.",
            "line": 1,
        })
      if _CLI_SHELL_META_RE.search(val):
        violations.append({
            "code": "BLOCKED_SHELL_METACHAR",
            "message": f"JSON value {val!r} contains shell metacharacters.",
            "line": 1,
        })
    elif isinstance(val, dict):
      for k, v in val.items():
        _walk(k)
        _walk(v)
    elif isinstance(val, list):
      for item in val:
        _walk(item)

  _walk(parsed)
  del work_dir


def inspect_cli_args(
    cli_args: Sequence[str],
    *,
    work_dir: str = "",
    workdir: str = "",
) -> GuardResult:
  """Validates CLI argument vectors passed to `launch_app` or `run_app_script`."""
  joined = " ".join(str(a) for a in cli_args)
  encoded_len = len(joined.encode("utf-8", errors="replace"))
  violations: list[dict[str, Any]] = []
  if encoded_len > MAX_SCRIPT_BYTES:
    violations.append({
        "code": "SCRIPT_TOO_LARGE",
        "message": (
            f"CLI arguments size ({encoded_len} bytes) exceeds 64 KB"
            f" ({MAX_SCRIPT_BYTES} bytes) limit."
        ),
        "line": 1,
    })

  _scan_common_patterns(joined, violations)
  for idx, raw_arg in enumerate(cli_args):
    arg = str(raw_arg)
    if _CLI_SHELL_META_RE.search(arg):
      violations.append({
          "code": "BLOCKED_SHELL_METACHAR",
          "message": (
              f"CLI argument #{idx + 1} ({arg!r}) contains forbidden shell"
              " metacharacters."
          ),
          "line": 1,
      })
    norm_segs = arg.replace("\\", "/").split("/")
    if ".." in norm_segs:
      violations.append({
          "code": "BLOCKED_PATH_TRAVERSAL",
          "message": (
              f"CLI argument #{idx + 1} ({arg!r}) contains '..' path traversal."
          ),
          "line": 1,
      })
  del work_dir, workdir
  ok = not violations
  return GuardResult(
      ok=ok,
      blocked=not ok,
      language="cli",
      size_bytes=encoded_len,
      violations=violations,
      warnings=[],
  )


def inspect_script(
    script: str,
    *,
    language: str = "tcl",
    cli_args: Sequence[str] | None = None,
    work_dir: str = "",
    workdir: str = "",
) -> GuardResult:
  """Validates a Tcl, Python, JSON, or CLI batch payload against Q9 / G8 rules."""
  effective_work_dir = work_dir or workdir
  lang_raw = (language or "tcl").strip().lower()
  lang = "python" if lang_raw == "py" else lang_raw
  if not isinstance(script, str):
    return GuardResult(
        ok=False,
        blocked=True,
        language=lang,
        size_bytes=0,
        violations=[{
            "code": "INVALID_ARGUMENT",
            "message": "script must be a string.",
            "line": 1,
        }],
        warnings=[],
    )

  size_bytes = len(script.encode("utf-8", errors="replace"))
  violations: list[dict[str, Any]] = []
  warnings: list[dict[str, Any]] = []

  if size_bytes > MAX_SCRIPT_BYTES:
    violations.append({
        "code": "SCRIPT_TOO_LARGE",
        "message": (
            f"Script size ({size_bytes} bytes) exceeds the 64 KB"
            f" ({MAX_SCRIPT_BYTES} bytes) safety limit."
        ),
        "line": 1,
    })
    return GuardResult(
        ok=False,
        blocked=True,
        language=lang,
        size_bytes=size_bytes,
        violations=violations,
        warnings=warnings,
    )

  if lang not in ("tcl", "python", "cli", "json"):
    violations.append({
        "code": "INVALID_ARGUMENT",
        "message": (
            f"Unsupported script language {language!r}; choose from: tcl,"
            " python, py, cli, json."
        ),
        "line": 1,
    })
    return GuardResult(
        ok=False,
        blocked=True,
        language=lang,
        size_bytes=size_bytes,
        violations=violations,
        warnings=warnings,
    )

  if lang != "cli" and not script.strip():
    violations.append({
        "code": "EMPTY_SCRIPT",
        "message": f"{lang} script must not be empty.",
        "line": 1,
    })
    return GuardResult(
        ok=False,
        blocked=True,
        language=lang,
        size_bytes=size_bytes,
        violations=violations,
        warnings=warnings,
    )

  if cli_args:
    cli_res = inspect_cli_args(cli_args, work_dir=effective_work_dir)
    violations.extend(cli_res.violations)

  if lang == "tcl":
    _inspect_tcl(script, work_dir=effective_work_dir, violations=violations)
  elif lang == "python":
    _inspect_python(script, work_dir=effective_work_dir, violations=violations)
  elif lang == "json":
    _inspect_json(script, work_dir=effective_work_dir, violations=violations)
  elif lang == "cli":
    tokens: list[str] = []
    for raw_line in script.splitlines():
      cleaned = raw_line.split("#", 1)[0].strip()
      if not cleaned:
        continue
      try:
        split_toks = shlex.split(cleaned, posix=False)
      except ValueError:
        split_toks = cleaned.split()
      for tok in split_toks:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
          tok = tok[1:-1]
        if tok:
          tokens.append(tok)
    cli_script_res = inspect_cli_args(tokens, work_dir=effective_work_dir)
    violations.extend(cli_script_res.violations)
    _scan_common_patterns(script, violations)

  ok = not violations
  return GuardResult(
      ok=ok,
      blocked=not ok,
      language=lang,
      size_bytes=size_bytes,
      violations=violations,
      warnings=warnings,
  )


def validate_script(
    script: str,
    language: str = "tcl",
    workdir: str = "",
    *,
    work_dir: str = "",
    cli_args: Sequence[str] | None = None,
) -> dict[str, Any]:
  """Dict-returning script validation entry point (`{ok, allowed, blocked, ...}`)."""
  res = inspect_script(
      script,
      language=language,
      cli_args=cli_args,
      work_dir=work_dir or workdir,
  )
  out = res.to_dict()
  out["allowed"] = res.ok
  return out
