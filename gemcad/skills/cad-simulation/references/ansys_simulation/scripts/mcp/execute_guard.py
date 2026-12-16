"""AST and API-catalog safety guard for `execute_pyaedt` code snippets.

Blocks session-destroying calls (`close_desktop`, `QuitApplication`, unsafe
`release_desktop`), OS command / process / network / filesystem-wipe escapes
(`os.system`, `subprocess`, `socket`, `shutil.rmtree`, `eval`, `exec`,
`__import__`), and solver-specific port mix-ups (`Hfss.wave_port` /
`lumped_port` on `Hfss3dLayout`, or `Hfss3dLayout.create_edge_port` on 3D
`Hfss`). Also cross-checks PyAEDT method calls against the API catalog to
surface unknown method warnings during dry runs and enforces a 32 KB output cap.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib.util
import pathlib
import re
import sys
from typing import Any

MAX_OUTPUT_BYTES = 32 * 1024
DEFAULT_TIMEOUT_SECONDS = 60.0

_BLOCKED_IMPORT_ROOTS = frozenset({
    "_posixsubprocess",
    "bdb",
    "builtins",
    "code",
    "codeop",
    "ctypes",
    "ftplib",
    "functools",
    "gc",
    "http",
    "importlib",
    "inspect",
    "multiprocessing",
    "nt",
    "operator",
    "paramiko",
    "pdb",
    "posix",
    "pty",
    "resource",
    "runpy",
    "signal",
    "site",
    "socket",
    "socketserver",
    "ssl",
    "subprocess",
    "sysconfig",
    "telnetlib",
    "traceback",
    "types",
    "urllib",
    "webbrowser",
    "winreg",
})

_BLOCKED_BUILTINS = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "exit",
    "globals",
    "input",
    "locals",
    "quit",
    "setattr",
    "vars",
})

_BLOCKED_NAME_LOADS = frozenset({
    "__builtins__",
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "globals",
    "locals",
    "setattr",
    "vars",
})

_BLOCKED_DUNDER_ATTRS = frozenset({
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

_BLOCKED_OS_ATTRS = frozenset({
    "_exit",
    "abort",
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
    "remove",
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
    "unlink",
})

_BLOCKED_SHUTIL_ATTRS = frozenset({
    "rmtree",
})

_BLOCKED_SYS_ATTRS = frozenset({
    "_current_exceptions",
    "_current_frames",
    "_getframe",
    "addaudithook",
    "audit",
    "breakpointhook",
    "excepthook",
    "exit",
    "meta_path",
    "modules",
    "path_hooks",
    "path_importer_cache",
    "setprofile",
    "settrace",
    "unraisablehook",
})

_BLOCKED_INTROSPECTION_ATTRS = frozenset({
    "ag_code",
    "ag_frame",
    "cr_code",
    "cr_frame",
    "f_back",
    "f_builtins",
    "f_code",
    "f_globals",
    "f_locals",
    "gi_code",
    "gi_frame",
    "tb_frame",
    "tb_next",
})

_BLOCKED_PATHLIB_METHODS = frozenset({
    "rmdir",
    "unlink",
})

_BLOCKED_SESSION_METHODS = frozenset({
    "QuitApplication",
    "close_desktop",
    "force_close_desktop",
})

_ALWAYS_BLOCKED_GETATTR_NAMES = (
    frozenset({
        "attrgetter",
        "methodcaller",
        "release_desktop",
    })
    | _BLOCKED_BUILTINS
    | _BLOCKED_DUNDER_ATTRS
    | _BLOCKED_INTROSPECTION_ATTRS
    | _BLOCKED_OS_ATTRS
    | _BLOCKED_SESSION_METHODS
    | _BLOCKED_SHUTIL_ATTRS
    | _BLOCKED_SYS_ATTRS
)

BLOCKED_BUILTINS = _BLOCKED_BUILTINS
BLOCKED_IMPORT_ROOTS = _BLOCKED_IMPORT_ROOTS
ALWAYS_BLOCKED_GETATTR_NAMES = _ALWAYS_BLOCKED_GETATTR_NAMES

_HFSS_3D_ONLY_PORT_METHODS = frozenset({
    "circuit_port",
    "create_floquet_port",
    "create_spiral_lumped_port",
    "lumped_port",
    "thicken_port_sheets",
    "wave_port",
})

_HFSS_3DLAYOUT_ONLY_PORT_METHODS = frozenset({
    "create_coax_port",
    "create_differential_port",
    "create_edge_port",
    "create_pin_port",
    "create_ports_by_nets",
    "create_ports_on_component_by_nets",
    "create_wave_port_from_two_conductors",
})

_SOLVER_CONSTRUCTORS: dict[str, str] = {
    "Circuit": "Circuit",
    "Emit": "Emit",
    "Hfss": "Hfss",
    "Hfss3dLayout": "Hfss3dLayout",
    "Icepak": "Icepak",
    "Maxwell2d": "Maxwell2d",
    "Maxwell3d": "Maxwell3d",
    "Mechanical": "Mechanical",
    "Q2d": "Q2d",
    "Q3d": "Q3d",
    "Rmxprt": "Rmxprt",
    "TwinBuilder": "TwinBuilder",
}

_APP_AND_DESKTOP_CONSTRUCTORS: dict[str, str] = {
    "Desktop": "Desktop",
    "Q2dExtractor": "Q2d",
    "Q3dExtractor": "Q3d",
    "Simplorer": "TwinBuilder",
    **_SOLVER_CONSTRUCTORS,
}

_PYAEDT_HANDLE_NAMES = frozenset({
    "aedt",
    "app",
    "circuit",
    "desktop",
    "design",
    "edb",
    "emit",
    "h3d",
    "hfss",
    "hfss3d",
    "hfss_3d_layout",
    "icepak",
    "layout",
    "m2d",
    "m3d",
    "maxwell",
    "mechanical",
    "mesh",
    "modeler",
    "odesign",
    "odesktop",
    "oeditor",
    "oproject",
    "post",
    "q2d",
    "q3d",
    "setup",
    "twinbuilder",
})

_PYTHON_STD_METHODS = frozenset({
    "add",
    "append",
    "clear",
    "copy",
    "count",
    "encode",
    "endswith",
    "exists",
    "extend",
    "find",
    "format",
    "get",
    "index",
    "insert",
    "is_dir",
    "is_file",
    "items",
    "join",
    "keys",
    "lower",
    "lstrip",
    "mkdir",
    "parent",
    "pop",
    "read_text",
    "replace",
    "resolve",
    "rstrip",
    "sort",
    "split",
    "splitlines",
    "startswith",
    "strip",
    "title",
    "update",
    "upper",
    "values",
    "with_name",
    "with_suffix",
    "write_text",
})

_CATALOG_METHODS_CACHE: frozenset[str] | None = None
_CATALOG_UNAVAILABLE_REASON: str = ""
_CALLABLE_LEAF_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(|$)")


def normalize_app_type(raw: str) -> str:
  """Normalizes user or AEDT design-type strings to canonical class names."""
  cleaned = re.sub(r"[\s_\-]+", "", raw.strip()).lower()
  mapping = {
      "hfss": "Hfss",
      "hfss3d": "Hfss",
      "hfssdesign": "Hfss",
      "hfss3dlayout": "Hfss3dLayout",
      "hfss3dlayoutdesign": "Hfss3dLayout",
      "emdesign": "Hfss3dLayout",
      "3dlayout": "Hfss3dLayout",
      "q3d": "Q3d",
      "q3dextractor": "Q3d",
      "2dextractor": "Q2d",
      "q2d": "Q2d",
      "maxwell3d": "Maxwell3d",
      "maxwell2d": "Maxwell2d",
      "icepak": "Icepak",
      "circuit": "Circuit",
      "circuitdesign": "Circuit",
      "nexxim": "Circuit",
      "twinbuilder": "TwinBuilder",
      "simplorer": "TwinBuilder",
      "mechanical": "Mechanical",
      "emit": "Emit",
      "rmxprt": "Rmxprt",
  }
  return mapping.get(cleaned, raw.strip())


def _load_query_ansys_api_module() -> Any:
  """Loads `scripts/query_ansys_api.py` without polluting `sys.path`."""

  mod_name = "_ansys_sim_query_ansys_api"
  cached = sys.modules.get(mod_name)
  if cached is not None:
    return cached

  candidate = pathlib.Path(__file__).resolve().parents[1] / "query_ansys_api.py"
  if not candidate.is_file():
    return None
  spec = importlib.util.spec_from_file_location(mod_name, candidate)
  if spec is None or spec.loader is None:
    return None
  module = importlib.util.module_from_spec(spec)
  sys.modules[mod_name] = module
  spec.loader.exec_module(module)
  return module


def load_catalog_method_names() -> frozenset[str]:
  """Extracts known callable and property leaf names from the API catalog."""
  global _CATALOG_METHODS_CACHE, _CATALOG_UNAVAILABLE_REASON
  if _CATALOG_METHODS_CACHE is not None:
    return _CATALOG_METHODS_CACHE

  try:
    query_mod = _load_query_ansys_api_module()
  except Exception as exc:  # pylint: disable=broad-exception-caught
    reason = f"{type(exc).__name__}: {exc}"
    _CATALOG_UNAVAILABLE_REASON = reason
    _CATALOG_METHODS_CACHE = frozenset()
    sys.stderr.write(
        "[ansys-simulation] execute_guard catalog module load failed:"
        f" {reason}\n"
    )
    sys.stderr.flush()
    return _CATALOG_METHODS_CACHE

  if query_mod is None:
    reason = "query_ansys_api.py module not found"
    _CATALOG_UNAVAILABLE_REASON = reason
    _CATALOG_METHODS_CACHE = frozenset()
    sys.stderr.write(
        "[ansys-simulation] execute_guard catalog check unavailable:"
        f" {reason}\n"
    )
    sys.stderr.flush()
    return _CATALOG_METHODS_CACHE

  try:
    data = query_mod.load_catalog()
  except Exception as exc:  # pylint: disable=broad-exception-caught
    reason = f"{type(exc).__name__}: {exc}"
    _CATALOG_UNAVAILABLE_REASON = reason
    _CATALOG_METHODS_CACHE = frozenset()
    sys.stderr.write(
        f"[ansys-simulation] execute_guard catalog load failed: {reason}\n"
    )
    sys.stderr.flush()
    return _CATALOG_METHODS_CACHE

  names: set[str] = set()
  for row in data.get("entries", ()):
    if len(row) < 3:
      continue
    sig = str(row[2]).strip()
    head = sig.split("(", 1)[0].strip()
    tokens = head.split()
    target_tok = tokens[-1] if tokens else ""
    if "." in target_tok:
      leaf = target_tok.rsplit(".", 1)[-1]
    elif "::" in target_tok:
      leaf = target_tok.rsplit("::", 1)[-1]
    else:
      leaf = target_tok
    if leaf and leaf.isidentifier():
      names.add(leaf)
    match = _CALLABLE_LEAF_RE.search(head)
    if match:
      names.add(match.group(1))

  _CATALOG_UNAVAILABLE_REASON = ""
  _CATALOG_METHODS_CACHE = frozenset(names)
  return _CATALOG_METHODS_CACHE


def truncate_output(
    text: str,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> tuple[str, bool]:
  """Truncates UTF-8 string output to `max_bytes` cleanly on char boundaries."""
  encoded = text.encode("utf-8", errors="replace")
  if len(encoded) <= max_bytes:
    return text, False
  suffix = "\n...[truncated to 32 KB output cap]..."
  suffix_bytes = suffix.encode("utf-8")
  budget = max(0, max_bytes - len(suffix_bytes))
  clipped = encoded[:budget].decode("utf-8", errors="ignore")
  return clipped + suffix, True


@dataclasses.dataclass(frozen=True)
class GuardResult:
  """Structured outcome of static AST + API catalog validation."""

  ok: bool
  blocked: bool
  violations: list[dict[str, Any]]
  warnings: list[dict[str, Any]]
  unknown_methods: list[str]
  checked_methods: list[str]
  catalog_check: str = "ok"

  @property
  def allowed(self) -> bool:
    """Alias for `ok` indicating whether execution is permitted."""
    return self.ok

  def to_dict(self) -> dict[str, Any]:
    """Serializes the guard outcome to a JSON-compatible dictionary."""
    return {
        "ok": self.ok,
        "blocked": self.blocked,
        "violations": list(self.violations),
        "warnings": list(self.warnings),
        "unknown_methods": list(self.unknown_methods),
        "checked_methods": list(self.checked_methods),
        "catalog_check": self.catalog_check,
    }


def _dotted_name(node: ast.AST) -> str:
  parts: list[str] = []
  cur: ast.AST | None = node
  while isinstance(cur, ast.Attribute):
    parts.append(cur.attr)
    cur = cur.value
  if isinstance(cur, ast.Name):
    parts.append(cur.id)
    return ".".join(reversed(parts))
  if isinstance(cur, ast.Call):
    callee = _dotted_name(cur.func)
    if callee:
      parts.append(f"{callee}()")
      return ".".join(reversed(parts))
  return ""


def _root_identifier(node: ast.AST) -> str:
  cur: ast.AST | None = node
  while isinstance(cur, (ast.Attribute, ast.Subscript)):
    cur = cur.value
  if isinstance(cur, ast.Call):
    return _root_identifier(cur.func)
  if isinstance(cur, ast.Name):
    return cur.id
  return ""


def _is_literal_false(node: ast.AST | None) -> bool:
  return isinstance(node, ast.Constant) and node.value is False


def _eval_const_str(node: ast.AST | None) -> str | None:
  """Evaluates compile-time string literals, concatenations, and f-strings."""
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


def _classify_release_desktop_call(call_node: ast.Call) -> str:
  """Classifies `release_desktop(...)` as 'safe', 'implicit_defaults', or 'explicit_close'."""
  if len(call_node.args) > 2:
    return "explicit_close"
  bound: dict[str, ast.AST] = {}
  param_names = ("close_projects", "close_on_exit")
  for idx, arg in enumerate(call_node.args):
    bound[param_names[idx]] = arg
  for kw in call_node.keywords:
    if kw.arg is None or kw.arg not in param_names or kw.arg in bound:
      return "explicit_close"
    bound[kw.arg] = kw.value
  for val in bound.values():
    if not _is_literal_false(val):
      return "explicit_close"
  if "close_projects" in bound and "close_on_exit" in bound:
    return "safe"
  return "implicit_defaults"


def _has_explicit_close_on_exit_false(
    call_node: ast.Call, ctor_name: str
) -> bool:
  """Returns True when a PyAEDT Desktop/app constructor passes `close_on_exit=False`."""
  for kw in call_node.keywords:
    if kw.arg is None:
      return False
    if kw.arg == "close_on_exit":
      return _is_literal_false(kw.value)
  if ctor_name == "Desktop" and len(call_node.args) >= 4:
    return _is_literal_false(call_node.args[3])
  return False


class _GuardVisitor(ast.NodeVisitor):
  """Walks a snippet AST to detect blocked operations and solver mismatches."""

  def __init__(
      self,
      *,
      app_type: str,
      catalog_methods: frozenset[str],
      dry_run: bool = False,
  ) -> None:
    self.default_app_type = normalize_app_type(app_type) if app_type else ""
    self.catalog_methods = catalog_methods
    self.dry_run = dry_run
    self.violations: list[dict[str, Any]] = []
    self.warnings: list[dict[str, Any]] = []
    self.checked_methods: list[str] = []
    self.unknown_methods: list[str] = []
    self._module_aliases: dict[str, str] = {}
    self._blocked_symbol_aliases: dict[str, str] = {}
    self._var_solver_types: dict[str, str] = {}
    self._pyaedt_vars: set[str] = set(_PYAEDT_HANDLE_NAMES)
    self._path_vars: set[str] = set()
    self._direct_getattr_func_nodes: set[int] = set()
    self._safe_release_attr_ids: set[int] = set()

    if self.default_app_type:
      self._var_solver_types["app"] = self.default_app_type
      self._var_solver_types["design"] = self.default_app_type
      if self.default_app_type == "Hfss3dLayout":
        self._var_solver_types["h3d"] = "Hfss3dLayout"
      elif self.default_app_type == "Hfss":
        self._var_solver_types["hfss"] = "Hfss"

  def _add_violation(self, code: str, message: str, lineno: int) -> None:
    entry = {"code": code, "message": message, "line": lineno}
    if entry not in self.violations:
      self.violations.append(entry)

  def _add_warning(self, code: str, message: str, lineno: int) -> None:
    entry = {"code": code, "message": message, "line": lineno}
    if entry not in self.warnings:
      self.warnings.append(entry)

  def visit_Import(self, node: ast.Import) -> None:  # pylint: disable=invalid-name
    for alias in node.names:
      root_mod = alias.name.split(".", 1)[0]
      bound_name = alias.asname or root_mod
      self._module_aliases[bound_name] = alias.name
      if root_mod in _BLOCKED_IMPORT_ROOTS:
        self._add_violation(
            "BLOCKED_IMPORT",
            f"Importing module '{alias.name}' is blocked in execute_pyaedt.",
            node.lineno,
        )
    self.generic_visit(node)

  def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # pylint: disable=invalid-name
    mod = node.module or ""
    root_mod = mod.split(".", 1)[0]
    if root_mod in _BLOCKED_IMPORT_ROOTS:
      self._add_violation(
          "BLOCKED_IMPORT",
          f"Importing from '{mod}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    for alias in node.names:
      imported = alias.name
      bound = alias.asname or imported
      if root_mod == "os" and imported in _BLOCKED_OS_ATTRS:
        self._blocked_symbol_aliases[bound] = f"os.{imported}"
        self._add_violation(
            "BLOCKED_OS_CALL",
            f"Importing 'os.{imported}' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif root_mod == "shutil" and imported in _BLOCKED_SHUTIL_ATTRS:
        self._blocked_symbol_aliases[bound] = f"shutil.{imported}"
        self._add_violation(
            "BLOCKED_FS_CALL",
            f"Importing 'shutil.{imported}' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif root_mod == "sys" and (
          imported in _BLOCKED_SYS_ATTRS or imported.startswith("_")
      ):
        self._blocked_symbol_aliases[bound] = f"sys.{imported}"
        self._add_violation(
            "BLOCKED_SYS_CALL",
            f"Importing 'sys.{imported}' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif imported in _APP_AND_DESKTOP_CONSTRUCTORS:
        self._module_aliases[bound] = imported
      elif root_mod in {"ansys", "pyaedt"}:
        self._module_aliases[bound] = f"{mod}.{imported}"
      elif root_mod == "pathlib" and "Path" in imported:
        self._module_aliases[bound] = f"pathlib.{imported}"
    self.generic_visit(node)

  def _is_path_constructor(self, expr: ast.AST) -> bool:
    if not isinstance(expr, ast.Call):
      return False
    callee = _dotted_name(expr.func)
    leaf = callee.rsplit(".", 1)[-1]
    resolved = self._module_aliases.get(leaf, leaf)
    return resolved.rsplit(".", 1)[-1] in {
        "Path",
        "PosixPath",
        "PurePath",
        "WindowsPath",
    }

  def visit_Assign(self, node: ast.Assign) -> None:  # pylint: disable=invalid-name
    inferred_solver = self._infer_solver_from_expr(node.value)
    is_path_ctor = self._is_path_constructor(node.value)
    rhs_root = _root_identifier(node.value)
    rhs_name = node.value.id if isinstance(node.value, ast.Name) else ""
    for target in node.targets:
      if isinstance(target, ast.Name):
        if rhs_name:
          if rhs_name in self._module_aliases:
            self._module_aliases[target.id] = self._module_aliases[rhs_name]
          elif rhs_name in _APP_AND_DESKTOP_CONSTRUCTORS:
            self._module_aliases[target.id] = rhs_name
          if rhs_name in self._blocked_symbol_aliases:
            self._blocked_symbol_aliases[target.id] = (
                self._blocked_symbol_aliases[rhs_name]
            )
          elif rhs_name in _BLOCKED_BUILTINS:
            self._blocked_symbol_aliases[target.id] = rhs_name
          if rhs_name in self._var_solver_types:
            self._var_solver_types[target.id] = self._var_solver_types[rhs_name]
          if rhs_name in self._path_vars:
            self._path_vars.add(target.id)
        if inferred_solver:
          self._var_solver_types[target.id] = inferred_solver
          self._pyaedt_vars.add(target.id)
        elif rhs_root in self._pyaedt_vars:
          self._pyaedt_vars.add(target.id)
        if is_path_ctor:
          self._path_vars.add(target.id)
    self.generic_visit(node)

  def visit_AnnAssign(self, node: ast.AnnAssign) -> None:  # pylint: disable=invalid-name
    if isinstance(node.target, ast.Name):
      ann_leaf = _dotted_name(node.annotation).rsplit(".", 1)[-1]
      ann_name = self._module_aliases.get(ann_leaf, ann_leaf)
      if ann_name in _SOLVER_CONSTRUCTORS:
        self._var_solver_types[node.target.id] = _SOLVER_CONSTRUCTORS[ann_name]
        self._pyaedt_vars.add(node.target.id)
      if node.value is not None:
        inferred = self._infer_solver_from_expr(node.value)
        if inferred:
          self._var_solver_types[node.target.id] = inferred
          self._pyaedt_vars.add(node.target.id)
        if self._is_path_constructor(node.value):
          self._path_vars.add(node.target.id)
    self.generic_visit(node)

  def _infer_solver_from_expr(self, expr: ast.AST) -> str:
    if not isinstance(expr, ast.Call):
      return ""
    callee = _dotted_name(expr.func)
    leaf = callee.rsplit(".", 1)[-1]
    resolved = self._module_aliases.get(leaf, leaf).rsplit(".", 1)[-1]
    if resolved in _SOLVER_CONSTRUCTORS:
      return _SOLVER_CONSTRUCTORS[resolved]
    return ""

  def _resolve_var_solver(self, var_name: str) -> str:
    if var_name in self._var_solver_types:
      return self._var_solver_types[var_name]
    aliased = self._module_aliases.get(var_name, "").rsplit(".", 1)[-1]
    if aliased in _SOLVER_CONSTRUCTORS:
      return _SOLVER_CONSTRUCTORS[aliased]
    low = var_name.lower()
    if low in {"h3d", "hfss3dlayout", "hfss_3d_layout", "layout"}:
      return "Hfss3dLayout"
    if self.default_app_type and var_name in {"app", "design"}:
      return self.default_app_type
    if low == "hfss":
      return self.default_app_type or "Hfss"
    return ""

  def visit_Call(self, node: ast.Call) -> None:  # pylint: disable=invalid-name
    if isinstance(node.func, ast.Name):
      fn_name = node.func.id
      if fn_name in _BLOCKED_BUILTINS:
        self._add_violation(
            "BLOCKED_BUILTIN",
            f"Builtin '{fn_name}()' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif fn_name in self._blocked_symbol_aliases:
        origin = self._blocked_symbol_aliases[fn_name]
        self._add_violation(
            "BLOCKED_CALL",
            f"Call to '{origin}' via '{fn_name}()' is blocked.",
            node.lineno,
        )
      elif fn_name == "getattr":
        self._direct_getattr_func_nodes.add(id(node.func))
        if len(node.args) < 2:
          self._add_violation(
              "BLOCKED_DYNAMIC_ATTR",
              "Dynamic getattr() call is blocked in execute_pyaedt.",
              node.lineno,
          )
        else:
          target_root = _root_identifier(node.args[0])
          target_mod = self._module_aliases.get(target_root, target_root).split(
              ".", 1
          )[0]
          attr_val = _eval_const_str(node.args[1])
          if not target_root:
            self._add_violation(
                "BLOCKED_DYNAMIC_ATTR",
                "Dynamic getattr() on non-identifier expressions is blocked in"
                " execute_pyaedt.",
                node.lineno,
            )
          elif attr_val is None:
            self._add_violation(
                "BLOCKED_DYNAMIC_ATTR",
                "Dynamic getattr() with non-constant attribute name is blocked"
                " in execute_pyaedt.",
                node.lineno,
            )
          elif (
              attr_val.startswith("__")
              or (target_mod == "sys" and attr_val.startswith("_"))
              or attr_val in _BLOCKED_DUNDER_ATTRS
              or attr_val in _ALWAYS_BLOCKED_GETATTR_NAMES
              or (target_mod == "os" and attr_val in _BLOCKED_OS_ATTRS)
              or (target_mod == "shutil" and attr_val in _BLOCKED_SHUTIL_ATTRS)
              or (target_mod == "sys" and attr_val in _BLOCKED_SYS_ATTRS)
              or (target_mod == "builtins" and attr_val in _BLOCKED_BUILTINS)
          ):
            self._add_violation(
                "BLOCKED_DYNAMIC_ATTR",
                f"Dynamic getattr access to '{attr_val}' is blocked.",
                node.lineno,
            )
      elif fn_name == "release_desktop":
        rel_kind = _classify_release_desktop_call(node)
        if rel_kind != "safe":
          msg = (
              "release_desktop() must pass close_projects=False and"
              " close_on_exit=False; use release_connection instead."
          )
          if self.dry_run and rel_kind == "implicit_defaults":
            self._add_warning("BLOCKED_RELEASE_DESKTOP", msg, node.lineno)
          else:
            self._add_violation("BLOCKED_RELEASE_DESKTOP", msg, node.lineno)
      else:
        resolved_ctor = self._module_aliases.get(fn_name, fn_name).rsplit(
            ".", 1
        )[-1]
        if resolved_ctor in _APP_AND_DESKTOP_CONSTRUCTORS:
          if not _has_explicit_close_on_exit_false(node, resolved_ctor):
            msg = (
                f"Constructing '{resolved_ctor}(...)' without"
                " close_on_exit=False registers a PyAEDT atexit hook that can"
                " close the user's AEDT session when the worker exits; reuse"
                " 'app'/'desktop' or pass close_on_exit=False."
            )
            if self.dry_run:
              self._add_warning("MISSING_CLOSE_ON_EXIT", msg, node.lineno)
            else:
              self._add_violation("MISSING_CLOSE_ON_EXIT", msg, node.lineno)

    elif isinstance(node.func, ast.Attribute):
      attr = node.func.attr
      owner_dotted = _dotted_name(node.func.value)
      owner_root = _root_identifier(node.func.value)
      resolved_mod = self._module_aliases.get(owner_root, owner_root)
      resolved_mod_root = resolved_mod.split(".", 1)[0]

      if attr in _BLOCKED_SESSION_METHODS:
        self._add_violation(
            "BLOCKED_SESSION_CLOSE",
            f"'{attr}()' closes the AEDT session and is blocked in"
            " execute_pyaedt.",
            node.lineno,
        )
      elif attr == "release_desktop":
        self._safe_release_attr_ids.add(id(node.func))
        rel_kind = _classify_release_desktop_call(node)
        if rel_kind != "safe":
          msg = (
              "release_desktop() without explicit close_projects=False and"
              " close_on_exit=False is blocked; use release_connection"
              " instead."
          )
          if self.dry_run and rel_kind == "implicit_defaults":
            self._add_warning("BLOCKED_RELEASE_DESKTOP", msg, node.lineno)
          else:
            self._add_violation("BLOCKED_RELEASE_DESKTOP", msg, node.lineno)
      elif attr in _APP_AND_DESKTOP_CONSTRUCTORS and (
          resolved_mod_root in {"ansys", "pyaedt"}
          or owner_dotted.startswith(("ansys.", "pyaedt."))
      ):
        if not _has_explicit_close_on_exit_false(node, attr):
          msg = (
              f"Constructing '{attr}(...)' without close_on_exit=False"
              " registers a PyAEDT atexit hook that can close the user's AEDT"
              " session when the worker exits; reuse 'app'/'desktop' or pass"
              " close_on_exit=False."
          )
          if self.dry_run:
            self._add_warning("MISSING_CLOSE_ON_EXIT", msg, node.lineno)
          else:
            self._add_violation("MISSING_CLOSE_ON_EXIT", msg, node.lineno)
      elif resolved_mod_root == "os" and attr in _BLOCKED_OS_ATTRS:
        self._add_violation(
            "BLOCKED_OS_CALL",
            f"'os.{attr}()' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif resolved_mod_root == "shutil" and attr in _BLOCKED_SHUTIL_ATTRS:
        self._add_violation(
            "BLOCKED_FS_CALL",
            f"'shutil.{attr}()' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif resolved_mod_root == "sys" and attr in _BLOCKED_SYS_ATTRS:
        self._add_violation(
            "BLOCKED_SYS_CALL",
            f"'sys.{attr}()' is blocked in execute_pyaedt.",
            node.lineno,
        )
      elif resolved_mod_root in _BLOCKED_IMPORT_ROOTS:
        self._add_violation(
            "BLOCKED_MODULE_CALL",
            f"Call on blocked module '{resolved_mod_root}.{attr}()' is"
            " forbidden.",
            node.lineno,
        )
      elif attr in _BLOCKED_PATHLIB_METHODS and (
          owner_root in self._path_vars
          or "path" in owner_root.lower()
          or "Path" in owner_dotted
          or self._is_path_constructor(node.func.value)
      ):
        self._add_violation(
            "BLOCKED_FS_CALL",
            f"Deleting filesystem paths via '.{attr}()' is blocked in"
            " execute_pyaedt.",
            node.lineno,
        )

      self._check_solver_port_mixup(node, owner_dotted, owner_root, attr)
      self._check_catalog_method(node, owner_root, attr)

    self.generic_visit(node)

  def visit_Attribute(self, node: ast.Attribute) -> None:  # pylint: disable=invalid-name
    attr = node.attr
    owner_root = _root_identifier(node.value)
    resolved_mod = self._module_aliases.get(owner_root, owner_root)
    resolved_mod_root = resolved_mod.split(".", 1)[0]

    if attr in _BLOCKED_SESSION_METHODS:
      self._add_violation(
          "BLOCKED_SESSION_CLOSE",
          f"Referencing '{attr}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif (
        attr == "release_desktop"
        and id(node) not in self._safe_release_attr_ids
    ):
      self._add_violation(
          "BLOCKED_RELEASE_DESKTOP",
          "Unbound reference to 'release_desktop' is blocked; call"
          " release_connection instead.",
          node.lineno,
      )
    elif resolved_mod_root == "os" and attr in _BLOCKED_OS_ATTRS:
      self._add_violation(
          "BLOCKED_OS_CALL",
          f"Referencing 'os.{attr}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif resolved_mod_root == "shutil" and attr in _BLOCKED_SHUTIL_ATTRS:
      self._add_violation(
          "BLOCKED_FS_CALL",
          f"Referencing 'shutil.{attr}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif resolved_mod_root == "sys" and (
        attr in _BLOCKED_SYS_ATTRS or attr.startswith("_")
    ):
      self._add_violation(
          "BLOCKED_SYS_CALL",
          f"Referencing 'sys.{attr}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif attr in _BLOCKED_DUNDER_ATTRS or attr in _BLOCKED_INTROSPECTION_ATTRS:
      self._add_violation(
          "BLOCKED_DUNDER",
          f"Accessing '{attr}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    self.generic_visit(node)

  def visit_Name(self, node: ast.Name) -> None:  # pylint: disable=invalid-name
    if isinstance(node.ctx, ast.Load) and node.id in _BLOCKED_NAME_LOADS:
      self._add_violation(
          "BLOCKED_BUILTIN",
          f"Referencing '{node.id}' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif (
        isinstance(node.ctx, ast.Load)
        and node.id == "getattr"
        and id(node) not in self._direct_getattr_func_nodes
    ):
      self._add_violation(
          "BLOCKED_DYNAMIC_ATTR",
          "Referencing or aliasing 'getattr' is blocked in execute_pyaedt.",
          node.lineno,
      )
    elif node.id == "__builtins__":
      self._add_violation(
          "BLOCKED_DUNDER",
          "Accessing '__builtins__' is blocked in execute_pyaedt.",
          node.lineno,
      )
    self.generic_visit(node)

  def _check_solver_port_mixup(
      self,
      call_node: ast.Call,
      owner_dotted: str,
      owner_root: str,
      attr: str,
  ) -> None:
    owner_leaf = owner_dotted.rsplit(".", 1)[-1]
    resolved_class = self._module_aliases.get(owner_leaf, owner_leaf).rsplit(
        ".", 1
    )[-1]

    if resolved_class == "Hfss" and attr in _HFSS_3D_ONLY_PORT_METHODS:
      first_arg_solver = ""
      if call_node.args:
        arg0 = call_node.args[0]
        if isinstance(arg0, ast.Name):
          first_arg_solver = self._resolve_var_solver(arg0.id)
        else:
          first_arg_solver = self._infer_solver_from_expr(arg0)
      effective_solver = first_arg_solver or self.default_app_type
      if effective_solver == "Hfss3dLayout":
        self._add_violation(
            "SOLVER_PORT_MIXUP",
            f"'Hfss.{attr}' cannot be used on an Hfss3dLayout design; use"
            " 'create_edge_port', 'create_wave_port', 'create_pin_port', or"
            " 'create_ports_by_nets' on Hfss3dLayout.",
            call_node.lineno,
        )
        return

    if resolved_class == "Hfss3dLayout" and attr in _HFSS_3D_ONLY_PORT_METHODS:
      self._add_violation(
          "SOLVER_PORT_MIXUP",
          f"'{attr}' belongs to 3D Hfss, not Hfss3dLayout; use"
          " 'create_edge_port', 'create_wave_port', 'create_pin_port', or"
          " 'create_ports_by_nets' on Hfss3dLayout.",
          call_node.lineno,
      )
      return

    chained_solver = (
        self._infer_solver_from_expr(call_node.func.value)
        if isinstance(call_node.func, ast.Attribute)
        else ""
    )
    var_solver = chained_solver or self._resolve_var_solver(owner_root)
    if var_solver == "Hfss3dLayout" and attr in _HFSS_3D_ONLY_PORT_METHODS:
      self._add_violation(
          "SOLVER_PORT_MIXUP",
          f"'{attr}()' belongs to 3D Hfss and fails on Hfss3dLayout handle"
          f" '{owner_root}'; use 'create_edge_port', 'create_wave_port',"
          " 'create_pin_port', or 'create_ports_by_nets'.",
          call_node.lineno,
      )
    elif var_solver == "Hfss" and attr in _HFSS_3DLAYOUT_ONLY_PORT_METHODS:
      self._add_violation(
          "SOLVER_PORT_MIXUP",
          f"'{attr}()' belongs to Hfss3dLayout and fails on 3D Hfss handle"
          f" '{owner_root}'; use 'wave_port' or 'lumped_port'.",
          call_node.lineno,
      )

  def _check_catalog_method(
      self,
      call_node: ast.Call,
      owner_root: str,
      attr: str,
  ) -> None:
    if attr.startswith("_") or attr in _PYTHON_STD_METHODS:
      return
    if owner_root not in self._pyaedt_vars:
      return
    if attr not in self.checked_methods:
      self.checked_methods.append(attr)
    if self.catalog_methods and attr not in self.catalog_methods:
      if attr not in self.unknown_methods:
        self.unknown_methods.append(attr)
      self._add_warning(
          "UNKNOWN_CATALOG_METHOD",
          f"Method '{attr}' on '{owner_root}' was not found in the Ansys API"
          " catalog; verify the signature with search_ansys_api before running"
          " with dry_run=False.",
          call_node.lineno,
      )


def inspect_code(
    code: str,
    *,
    app_type: str = "",
    catalog_methods: frozenset[str] | None = None,
    dry_run: bool = False,
) -> GuardResult:
  """Validates a Python snippet against AST safety rules and the API catalog.

  Args:
    code: Python source code passed to `execute_pyaedt`.
    app_type: Optional target solver class name (e.g. `'Hfss'`,
      `'Hfss3dLayout'`) for solver-specific port checks.
    catalog_methods: Optional explicit set of known method names for testing;
      defaults to loading leaf names from `ansys_api_catalog.json.gz`.
    dry_run: When `True`, flags constructors omitting `close_on_exit=False` or
      default `release_desktop()` calls as warnings; when `False`, blocks them.

  Returns:
    `GuardResult` describing whether execution is allowed (`ok=True`) or blocked
    (`ok=False, blocked=True`), along with violations and catalog warnings.
  """
  if not isinstance(code, str) or not code.strip():
    return GuardResult(
        ok=False,
        blocked=True,
        violations=[{
            "code": "EMPTY_CODE",
            "message": "Code snippet must be a non-empty Python string.",
            "line": 1,
        }],
        warnings=[],
        unknown_methods=[],
        checked_methods=[],
    )

  try:
    tree = ast.parse(code, mode="exec")
  except SyntaxError as exc:
    return GuardResult(
        ok=False,
        blocked=True,
        violations=[{
            "code": "SYNTAX_ERROR",
            "message": f"Python syntax error: {exc.msg}",
            "line": exc.lineno or 1,
        }],
        warnings=[],
        unknown_methods=[],
        checked_methods=[],
    )

  catalog_check_status = "ok"
  if catalog_methods is not None:
    known_methods = catalog_methods
  else:
    known_methods = load_catalog_method_names()
    if not known_methods and _CATALOG_UNAVAILABLE_REASON:
      catalog_check_status = "unavailable"

  visitor = _GuardVisitor(
      app_type=app_type,
      catalog_methods=known_methods,
      dry_run=dry_run,
  )
  if catalog_check_status == "unavailable":
    visitor.warnings.append({
        "code": "CATALOG_CHECK_UNAVAILABLE",
        "catalog_check": "unavailable",
        "message": (
            "API catalog method check is unavailable"
            f" ({_CATALOG_UNAVAILABLE_REASON}); AST safety rules were"
            " enforced without catalog method verification."
        ),
        "line": 1,
    })
  visitor.visit(tree)

  is_ok = not visitor.violations
  return GuardResult(
      ok=is_ok,
      blocked=not is_ok,
      violations=visitor.violations,
      warnings=visitor.warnings,
      unknown_methods=visitor.unknown_methods,
      checked_methods=visitor.checked_methods,
      catalog_check=catalog_check_status,
  )


validate_code = inspect_code
check_code = inspect_code
