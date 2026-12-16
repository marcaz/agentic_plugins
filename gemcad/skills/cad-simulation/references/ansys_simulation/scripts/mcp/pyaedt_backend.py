"""Generalized all-solver PyAEDT backend bound to one explicit AEDT session.

Supports all major AEDT product lines (`Hfss`, `Hfss3dLayout`, `Q3d`, `Q2d`,
`Maxwell3d`, `Maxwell2d`, `Icepak`, `Circuit`, `Mechanical`, `TwinBuilder`,
`Emit`, `Rmxprt`) over local PID/port or remote `host:port` gRPC targets, while
preserving safe disconnect semantics (`release_desktop(close_projects=False,
close_on_exit=False)`).
"""

from __future__ import annotations

import builtins as py_builtins
from collections.abc import Callable, Mapping, MutableMapping
import importlib
import inspect
import io
import os
import pathlib
import sys
import threading
from typing import Any, TYPE_CHECKING

if not TYPE_CHECKING and "edb_inspect" not in globals():
  import edb_inspect  # pylint: disable=g-import-not-at-top
  import execute_guard  # pylint: disable=g-import-not-at-top
  import install_detect  # pylint: disable=g-import-not-at-top
  import target as target_mod  # pylint: disable=g-import-not-at-top


def _build_safe_builtins() -> dict[str, Any]:
  """Builds a defense-in-depth `__builtins__` mapping for `execute_pyaedt`."""
  blocked_builtins = execute_guard.BLOCKED_BUILTINS
  blocked_roots = execute_guard.BLOCKED_IMPORT_ROOTS
  blocked_getattr = execute_guard.ALWAYS_BLOCKED_GETATTR_NAMES

  def _guarded_import(
      name: str,
      globals_map: Any = None,
      locals_map: Any = None,
      fromlist: Any = (),
      level: int = 0,
  ) -> Any:
    root_mod = str(name).split(".", 1)[0]
    if root_mod in blocked_roots:
      raise ImportError(
          f"Importing module {name!r} is blocked in execute_pyaedt."
      )
    return py_builtins.__import__(
        name, globals_map, locals_map, fromlist, level
    )

  def _guarded_getattr(obj: Any, attr_name: str, *default: Any) -> Any:
    if (
        not isinstance(attr_name, str)
        or attr_name.startswith("__")
        or attr_name in blocked_getattr
    ):
      raise AttributeError(
          f"Dynamic getattr access to {attr_name!r} is blocked in"
          " execute_pyaedt."
      )
    return py_builtins.getattr(obj, attr_name, *default)

  safe: dict[str, Any] = {
      k: v for k, v in vars(py_builtins).items() if k not in blocked_builtins
  }
  safe["__import__"] = _guarded_import
  safe["getattr"] = _guarded_getattr
  return safe


class BackendCommandError(ValueError):
  """Raised when a backend command or argument fails validation."""


SUPPORTED_APP_TYPES: tuple[str, ...] = (
    "Hfss",
    "Hfss3dLayout",
    "Q3d",
    "Q2d",
    "Maxwell3d",
    "Maxwell2d",
    "Icepak",
    "Circuit",
    "Mechanical",
    "TwinBuilder",
    "Emit",
    "Rmxprt",
)

_DESIGN_TYPE_TO_APP: dict[str, str] = {
    "hfss": "Hfss",
    "hfss 3d layout design": "Hfss3dLayout",
    "em design": "Hfss3dLayout",
    "q3d extractor": "Q3d",
    "2d extractor": "Q2d",
    "maxwell 3d": "Maxwell3d",
    "maxwell 2d": "Maxwell2d",
    "icepak": "Icepak",
    "circuit design": "Circuit",
    "twin builder": "TwinBuilder",
    "mechanical": "Mechanical",
    "emit": "Emit",
    "rmxprt": "Rmxprt",
    "rmxprt design": "Rmxprt",
}

_HFSS_SOLUTION_ALIASES: dict[str, str] = {
    "DrivenModal": "Modal",
    "DrivenTerminal": "Terminal",
    "Modal": "Modal",
    "Terminal": "Terminal",
    "SBR+": "SBR+",
    "Transient": "Transient",
    "Eigenmode": "Eigenmode",
}

_LINUX_MAINWIN_SOLVERS = frozenset({"Q3d", "Q2d", "Circuit", "TwinBuilder"})

_HEADLESS_COMMANDS = frozenset({"inspect_edb"})
_DESKTOP_COMMANDS = frozenset({
    "ping",
    "project_info",
    "open_project",
    "save_project",
    "close_projects",
    "archive_project",
})
_DESIGN_COMMANDS = frozenset({
    "create_design",
    "create_hfss_design",
    "import_edb",
    "list_setups",
    "create_setup",
    "add_sweep",
    "start_analysis",
    "analysis_status",
    "export_touchstone",
    "export_report_data",
    "export_image",
    "execute_pyaedt",
})


def _default_desktop_factory(**kwargs: Any) -> Any:
  aedt_core = importlib.import_module("ansys.aedt.core")
  desktop_cls = getattr(aedt_core, "Desktop")
  return desktop_cls(**kwargs)


def _default_app_factory(app_type: str, **kwargs: Any) -> Any:
  aedt_core = importlib.import_module("ansys.aedt.core")
  cls = getattr(aedt_core, app_type, None)
  if cls is None:
    raise BackendCommandError(f"Unsupported PyAEDT solver class: {app_type!r}.")
  sig = inspect.signature(cls.__init__)
  has_var_kw = any(
      p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
  )
  filtered = (
      dict(kwargs)
      if has_var_kw
      else {k: v for k, v in kwargs.items() if k in sig.parameters}
  )
  return cls(**filtered)


def _required_text(arguments: Mapping[str, Any], name: str) -> str:
  value = arguments.get(name)
  if not isinstance(value, str) or not value.strip():
    raise BackendCommandError(f"{name} must be a non-empty string.")
  return value.strip()


def _optional_text(
    arguments: Mapping[str, Any], name: str, default: str = ""
) -> str:
  value = arguments.get(name, default)
  if value is None:
    return default
  if not isinstance(value, str):
    raise BackendCommandError(f"{name} must be a string.")
  return value.strip()


def _read_value(obj: Any, name: str, *args: Any) -> Any:
  value = getattr(obj, name)
  return value(*args) if callable(value) else value


def _object_name(obj: Any) -> str | None:
  if obj is None or isinstance(obj, bool):
    return None
  if isinstance(obj, str):
    return obj or None
  get_name = getattr(obj, "GetName", None)
  if callable(get_name):
    return str(get_name())
  name = getattr(obj, "name", None)
  return str(name) if name is not None else None


def _release_handle(handle: Any) -> bool:
  desktop = getattr(handle, "desktop_class", handle)
  return bool(
      desktop.release_desktop(close_projects=False, close_on_exit=False)
  )


def _active_design(desktop: Any, project: Any) -> Any:
  if project is None:
    return None
  project_name = _object_name(project)
  try:
    designs = list(_read_value(desktop, "design_list", project_name))
  except Exception:  # pylint: disable=broad-exception-caught
    designs = None
  if designs == []:
    return None
  try:
    return desktop.active_design(project)
  except TypeError:
    return desktop.active_design()


def _bind_circuit_design_handle(
    desktop: Any,
    app: Any,
    project_name: str,
    design_name: str,
) -> None:
  """Binds the Circuit design handle when multi-design '<id>;<name>' lookup leaves it unset.

  In projects with multiple Circuit designs, oProject.GetTopDesignList() returns
  '<id>;<name>' strings while PyAEDT's Circuit initializer and
  set_active_design() compare or pass bare design names, leaving _odesign
  unbound. Because Design.odesign is a read-only property with no public handle
  setter, this helper activates the full '<id>;<name>' entry on oProject and
  assigns _odesign (and resets _oanalysis) directly.
  """
  try:
    current_design = getattr(app, "odesign", None)
  except Exception:  # pylint: disable=broad-exception-caught
    current_design = None
  if current_design is None:
    current_design = getattr(app, "_odesign", None)
  if current_design is not None and not isinstance(current_design, bool):
    return

  odesktop = getattr(desktop, "odesktop", None) or getattr(
      app, "odesktop", None
  )
  set_active_proj = getattr(odesktop, "SetActiveProject", None)
  if not callable(set_active_proj):
    return
  oproject = set_active_proj(project_name)
  if oproject is None:
    return
  get_top_list = getattr(oproject, "GetTopDesignList", None)
  set_active_des = getattr(oproject, "SetActiveDesign", None)
  if not callable(get_top_list) or not callable(set_active_des):
    return
  top_designs = list(get_top_list() or [])
  full_name = next(
      (
          str(entry)
          for entry in top_designs
          if str(entry).split(";")[-1] == design_name
      ),
      "",
  )
  if not full_name:
    return
  odesign = set_active_des(full_name)
  if odesign is None:
    return
  app._odesign = odesign  # pylint: disable=protected-access
  app._oanalysis = None  # pylint: disable=protected-access


def _linux_mainwin_warnings(
    app_type: str, target: target_mod.SessionTarget
) -> list[str]:
  if (
      sys.platform.startswith("linux")
      and target.is_local
      and app_type in _LINUX_MAINWIN_SOLVERS
  ):
    return [
        f"{app_type} on Linux Desktop runs under the MainWin compatibility"
        " layer, which can hang on interactive solver COM calls; prefer"
        " 'ansysedt -ng -batchsolve' or a Windows gRPC endpoint if the solve"
        " stalls."
    ]
  return []


class PyAedtBackend:
  """Stateful per-session PyAEDT command dispatcher."""

  def __init__(
      self,
      *,
      desktop_factory: Callable[..., Any] | None = None,
      app_factory: Callable[..., Any] | None = None,
      hfss_factory: Callable[..., Any] | None = None,
      edb_inspector: Callable[..., dict[str, Any]] | None = None,
      version: str | None = None,
  ) -> None:
    """Initializes the backend with optional test doubles."""
    self._desktop_factory = desktop_factory or _default_desktop_factory
    if app_factory is not None:
      self._app_factory = app_factory
    elif hfss_factory is not None:
      self._app_factory = (
          lambda app_type, **kw: hfss_factory(**kw)
          if app_type == "Hfss"
          else _default_app_factory(app_type, **kw)
      )
    else:
      self._app_factory = _default_app_factory
    self._edb_inspector = edb_inspector or edb_inspect.inspect_edb_database
    self._version = version
    self._desktop: Any = None
    self._bound_target: target_mod.SessionTarget | None = None
    self._apps: dict[tuple[str, str, str], Any] = {}
    self._lock = threading.RLock()

  @property
  def bound_target(self) -> target_mod.SessionTarget | None:
    """Returns the currently bound `SessionTarget`, if any."""
    with self._lock:
      return self._bound_target

  @property
  def is_local_session(self) -> bool:
    """Returns whether the currently bound target is local."""
    with self._lock:
      return bool(self._bound_target and self._bound_target.is_local)

  @property
  def session_pid(self) -> int | None:
    """Returns the local AEDT PID when bound to a local Desktop session."""
    with self._lock:
      if (
          self._desktop is None
          or self._bound_target is None
          or not self._bound_target.is_local
      ):
        return None
      pid = getattr(self._desktop, "aedt_process_id", None)
      return pid if type(pid) is int and pid > 0 else None  # pylint: disable=unidiomatic-typecheck

  def execute(
      self,
      target: target_mod.SessionTarget | None,
      command: str,
      arguments: Mapping[str, Any] | None,
  ) -> dict[str, Any]:
    """Executes one validated command against PyAEDT or headless PyEDB."""
    with self._lock:
      return self._execute(target, command, arguments)

  def release(self) -> bool:
    """Disconnects from AEDT with close_projects=False, close_on_exit=False."""
    with self._lock:
      if self._desktop is None:
        return False
      desktop = self._desktop
      self._apps.clear()
      self._desktop = None
      self._bound_target = None
      return _release_handle(desktop)

  def close_for_user_request(self) -> bool:
    """Honors explicit local user window-close intent on Windows."""
    with self._lock:
      if self._desktop is None:
        return False
      desktop = self._desktop
      self._apps.clear()
      self._desktop = None
      self._bound_target = None
      desktop.odesktop.QuitApplication()
      return True

  def _execute(
      self,
      target: target_mod.SessionTarget | None,
      command: str,
      arguments: Mapping[str, Any] | None,
  ) -> dict[str, Any]:
    all_cmds = _HEADLESS_COMMANDS | _DESKTOP_COMMANDS | _DESIGN_COMMANDS
    if command not in all_cmds:
      raise BackendCommandError(f"Unsupported backend command: {command!r}.")
    if arguments is None:
      arguments = {}
    if not isinstance(arguments, Mapping):
      raise BackendCommandError("Command arguments must be an object.")

    if command in _HEADLESS_COMMANDS:
      aedb_path = _required_text(arguments, "aedb_path")
      ver = _optional_text(arguments, "version")
      return self._edb_inspector(aedb_path, version=ver)

    if target is None:
      raise BackendCommandError(
          f"Command {command!r} requires an explicit AEDT session target."
      )

    if command in _DESKTOP_COMMANDS:
      return self._execute_desktop(target, command, arguments)
    return self._execute_design(target, command, arguments)

  def _effective_version(
      self,
      target: target_mod.SessionTarget,
      hint: str = "",
  ) -> str | None:
    if hint:
      return hint
    if self._desktop is not None:
      existing = getattr(self._desktop, "aedt_version_id", None)
      if isinstance(existing, str) and existing.strip():
        return existing.strip()
    if self._version:
      return self._version
    if target.is_local:
      installs = install_detect.discover_aedt_installations()
      if installs and installs[0].version != "unknown":
        return installs[0].version
    return None

  def _connection_kwargs(
      self,
      target: target_mod.SessionTarget,
      *,
      version_hint: str = "",
  ) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "non_graphical": False,
        "new_desktop": False,
        "close_on_exit": False,
    }
    ver = self._effective_version(target, hint=version_hint)
    if ver:
      kwargs["version"] = ver
    if target.kind == "pid":
      kwargs["aedt_process_id"] = target.value
    else:
      kwargs["machine"] = "127.0.0.1" if target.is_local else target.host
      kwargs["port"] = target.value
    return kwargs

  def _desktop_for(
      self,
      target: target_mod.SessionTarget,
      *,
      version_hint: str = "",
  ) -> Any:
    if self._desktop is None:
      self._desktop = self._desktop_factory(
          **self._connection_kwargs(target, version_hint=version_hint)
      )
      self._bound_target = target
      return self._desktop

    if not self._target_matches(target):
      bound_key = self._bound_target.key if self._bound_target else "unknown"
      raise BackendCommandError(
          f"Broker is bound to {bound_key}; requested {target.key}."
      )
    return self._desktop

  def _target_matches(self, target: target_mod.SessionTarget) -> bool:
    if target == self._bound_target:
      return True
    if self._bound_target is not None and (
        target.is_local != self._bound_target.is_local
    ):
      return False
    if target.kind == "pid":
      return getattr(self._desktop, "aedt_process_id", None) == target.value
    return getattr(self._desktop, "port", None) == target.value

  def _resolve_app_type(
      self,
      desktop: Any,
      project_name: str,
      design_name: str,
      explicit_app_type: str = "",
  ) -> str:
    if explicit_app_type:
      canonical = execute_guard.normalize_app_type(explicit_app_type)
      if canonical not in SUPPORTED_APP_TYPES:
        supported = ", ".join(SUPPORTED_APP_TYPES)
        raise BackendCommandError(
            f"Unsupported app_type {explicit_app_type!r}; choose from:"
            f" {supported}."
        )
      return canonical

    for (cached_proj, cached_des, cached_type), _ in self._apps.items():
      if cached_proj == project_name and cached_des == design_name:
        return cached_type

    design_type_fn = getattr(desktop, "design_type", None)
    if callable(design_type_fn) and project_name and design_name:
      try:
        raw_dt = design_type_fn(project_name, design_name)
        if isinstance(raw_dt, str) and raw_dt.strip():
          mapped = _DESIGN_TYPE_TO_APP.get(raw_dt.strip().lower())
          if mapped:
            return mapped
          norm = execute_guard.normalize_app_type(raw_dt)
          if norm in SUPPORTED_APP_TYPES:
            return norm
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    return "Hfss"

  def _get_or_create_app(
      self,
      target: target_mod.SessionTarget,
      *,
      project_name: str,
      design_name: str,
      app_type: str,
      solution_type: str = "",
      setup_name: str = "",
  ) -> Any:
    desktop = self._desktop_for(target)
    cache_key = (project_name, design_name, app_type)
    cached = self._apps.get(cache_key)
    if cached is not None:
      return cached

    kwargs = self._connection_kwargs(self._bound_target or target)
    if project_name:
      kwargs["project"] = project_name
    if design_name:
      kwargs["design"] = design_name
    if solution_type:
      if app_type == "Hfss" and solution_type in _HFSS_SOLUTION_ALIASES:
        kwargs["solution_type"] = _HFSS_SOLUTION_ALIASES[solution_type]
      else:
        kwargs["solution_type"] = solution_type
    if setup_name:
      kwargs["setup"] = setup_name

    app = self._app_factory(app_type, **kwargs)
    if app_type == "Circuit" and project_name and design_name:
      _bind_circuit_design_handle(desktop, app, project_name, design_name)
    actual_proj = str(
        getattr(app, "project_name", project_name) or project_name
    )
    actual_des = str(getattr(app, "design_name", design_name) or design_name)
    self._apps[(actual_proj, actual_des, app_type)] = app
    if (project_name, design_name, app_type) != (
        actual_proj,
        actual_des,
        app_type,
    ):
      self._apps[cache_key] = app
    return app

  def _execute_desktop(
      self,
      target: target_mod.SessionTarget,
      command: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    ver_hint = _optional_text(arguments, "version")
    desktop = self._desktop_for(target, version_hint=ver_hint)
    if command == "ping":
      return self._ping(desktop, target)
    if command == "project_info":
      return self._project_info(desktop, target)
    if command == "open_project":
      return self._open_project(desktop, target, arguments)
    if command == "save_project":
      return self._save_project(desktop, target, arguments)
    if command == "close_projects":
      return self._close_projects(desktop, target, arguments)
    if command == "archive_project":
      return self._archive_project(desktop, target, arguments)
    raise BackendCommandError(f"Unhandled desktop command: {command!r}.")

  def _ping(
      self, desktop: Any, target: target_mod.SessionTarget
  ) -> dict[str, Any]:
    project = desktop.active_project()
    design = _active_design(desktop, project)
    ver = getattr(desktop, "aedt_version_id", None) or self._version or ""
    return {
        "connected": True,
        "target": target.to_dict(),
        "aedt_version": str(ver) if ver else None,
        "pid": getattr(desktop, "aedt_process_id", None),
        "port": getattr(desktop, "port", None),
        "active_project": _object_name(project),
        "active_design": _object_name(design),
    }

  def _project_info(
      self, desktop: Any, target: target_mod.SessionTarget
  ) -> dict[str, Any]:
    projects = [str(item) for item in _read_value(desktop, "project_list")]
    project = desktop.active_project()
    design = _active_design(desktop, project)
    project_name = _object_name(project)
    design_name = _object_name(design)
    design_type = None
    designs_in_active: list[str] = []
    if project_name:
      try:
        designs_in_active = [
            str(d) for d in _read_value(desktop, "design_list", project_name)
        ]
      except Exception:  # pylint: disable=broad-exception-caught
        designs_in_active = []
      if design_name and hasattr(desktop, "design_type"):
        try:
          design_type = desktop.design_type(project_name, design_name)
        except Exception:  # pylint: disable=broad-exception-caught
          design_type = None
    return {
        "target": target.to_dict(),
        "projects": projects,
        "designs": designs_in_active,
        "active_project": project_name,
        "active_design": design_name,
        "design_type": str(design_type) if design_type is not None else None,
    }

  def _open_project(
      self,
      desktop: Any,
      target: target_mod.SessionTarget,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    project_path = _required_text(arguments, "project_path")
    design_name = _optional_text(arguments, "design_name")
    load_fn = getattr(desktop, "load_project", None)
    if callable(load_fn):
      loaded = load_fn(project_path, design_name or None)
      if loaded is False:
        raise BackendCommandError(f"Failed to open project {project_path!r}.")
    else:
      desktop.odesktop.OpenProject(project_path)
    info = self._project_info(desktop, target)
    return {
        **info,
        "opened_path": project_path,
    }

  def _save_project(
      self,
      desktop: Any,
      target: target_mod.SessionTarget,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    explicit_project = _optional_text(arguments, "project_name")
    if explicit_project:
      project_name = explicit_project
    else:
      project = desktop.active_project()
      project_name = _object_name(project) or ""
    if not project_name:
      raise BackendCommandError("AEDT has no active project to save.")
    path = _optional_text(arguments, "path")
    saved = bool(desktop.save_project(project_name, path or None))
    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "path": path or None,
        "saved": saved,
    }

  def _close_projects(
      self,
      desktop: Any,
      target: target_mod.SessionTarget,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    project_names = arguments.get("project_names")
    if not isinstance(project_names, list) or not project_names:
      raise BackendCommandError("project_names must be a non-empty list.")
    if any(
        not isinstance(name, str) or not name.strip() for name in project_names
    ):
      raise BackendCommandError(
          "project_names must contain only non-empty strings."
      )
    save = arguments.get("save", False)
    if not isinstance(save, bool):
      raise BackendCommandError("save must be a boolean.")

    available = [str(item) for item in _read_value(desktop, "project_list")]
    closed: list[str] = []
    not_found: list[str] = []
    for raw_name in project_names:
      name = raw_name.strip()
      if name not in available:
        not_found.append(name)
        continue
      if save:
        desktop.save_project(name)
      desktop.odesktop.CloseProject(name)
      available.remove(name)
      closed.append(name)
    self._apps = {
        key: app for key, app in self._apps.items() if key[0] not in closed
    }
    return {
        "target": target.to_dict(),
        "closed": closed,
        "not_found": not_found,
        "remaining": [
            str(item) for item in _read_value(desktop, "project_list")
        ],
        "saved_before_close": save,
    }

  def _archive_project(
      self,
      desktop: Any,
      target: target_mod.SessionTarget,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    archive_path = _required_text(arguments, "archive_path")
    project_name = _optional_text(arguments, "project_name")
    include_external = bool(arguments.get("include_external_files", True))
    include_results = bool(arguments.get("include_results_file", True))

    if not project_name:
      active_proj = desktop.active_project()
      project_name = _object_name(active_proj) or ""
    if not project_name:
      raise BackendCommandError("AEDT has no active project to archive.")

    app = None
    for (cached_proj, _, _), cached_app in self._apps.items():
      if cached_proj == project_name:
        app = cached_app
        break

    if app is not None and hasattr(app, "archive_project"):
      archived = bool(
          app.archive_project(
              project_path=archive_path,
              include_external_files=include_external,
              include_results_file=include_results,
          )
      )
    elif hasattr(desktop, "archive_project"):
      archived = bool(
          desktop.archive_project(
              project_name=project_name,
              archive_path=archive_path,
          )
      )
    else:
      odesktop = getattr(desktop, "odesktop", None)
      if odesktop is None:
        raise BackendCommandError("Desktop handle cannot archive projects.")
      oproject = odesktop.SetActiveProject(project_name)
      oproject.SaveProjectArchive(
          archive_path, include_external, include_results, [], ""
      )
      archived = True

    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "archive_path": archive_path,
        "archived": archived,
    }

  def _execute_design(
      self,
      target: target_mod.SessionTarget,
      command: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    desktop = self._desktop_for(target)

    if command == "create_hfss_design":
      project_name = _required_text(arguments, "project_name")
      design_name = _required_text(arguments, "design_name")
      sol = _optional_text(arguments, "solution_type", "DrivenModal")
      if sol not in _HFSS_SOLUTION_ALIASES:
        raise BackendCommandError(f"Unsupported HFSS solution_type: {sol!r}.")
      app = self._get_or_create_app(
          target,
          project_name=project_name,
          design_name=design_name,
          app_type="Hfss",
          solution_type=sol,
      )
      return {
          "target": target.to_dict(),
          "project_name": str(getattr(app, "project_name", project_name)),
          "design_name": str(getattr(app, "design_name", design_name)),
          "app_type": "Hfss",
          "solution_type": str(
              getattr(app, "solution_type", _HFSS_SOLUTION_ALIASES[sol])
          ),
      }

    if command == "create_design":
      project_name = _required_text(arguments, "project_name")
      design_name = _required_text(arguments, "design_name")
      raw_app_type = _optional_text(arguments, "app_type", "Hfss")
      app_type = self._resolve_app_type(
          desktop, project_name, design_name, raw_app_type
      )
      sol = _optional_text(arguments, "solution_type")
      if app_type == "Hfss" and sol and sol not in _HFSS_SOLUTION_ALIASES:
        raise BackendCommandError(f"Unsupported HFSS solution_type: {sol!r}.")
      app = self._get_or_create_app(
          target,
          project_name=project_name,
          design_name=design_name,
          app_type=app_type,
          solution_type=sol,
      )
      return {
          "target": target.to_dict(),
          "project_name": str(getattr(app, "project_name", project_name)),
          "design_name": str(getattr(app, "design_name", design_name)),
          "app_type": app_type,
          "solution_type": str(getattr(app, "solution_type", sol) or ""),
      }

    if command == "import_edb":
      aedb_raw = _required_text(arguments, "aedb_path")
      aedb_dir = edb_inspect.resolve_aedb_directory(aedb_raw)
      edb_def = aedb_dir / "edb.def"
      input_arg = str(edb_def if edb_def.is_file() else aedb_dir)
      project_name = _optional_text(arguments, "project_name")
      design_name = _optional_text(arguments, "design_name")
      app = self._get_or_create_app(
          target,
          project_name=project_name,
          design_name=design_name,
          app_type="Hfss3dLayout",
      )
      imported = bool(app.import_edb(input_arg))
      if not imported:
        raise BackendCommandError(
            f"Hfss3dLayout.import_edb failed for {str(aedb_dir)!r}."
        )
      active_proj = _object_name(desktop.active_project())
      active_des = _object_name(
          _active_design(desktop, desktop.active_project())
      )
      final_proj = active_proj or str(
          getattr(app, "project_name", project_name) or project_name
      )
      final_des = active_des or str(
          getattr(app, "design_name", design_name) or design_name
      )
      if (final_proj, final_des) != (project_name, design_name) and final_proj:
        refreshed = self._get_or_create_app(
            target,
            project_name=final_proj,
            design_name=final_des,
            app_type="Hfss3dLayout",
        )
        self._apps[(final_proj, final_des, "Hfss3dLayout")] = refreshed
      return {
          "target": target.to_dict(),
          "aedb_path": str(aedb_dir),
          "imported": True,
          "project_name": final_proj,
          "design_name": final_des,
          "app_type": "Hfss3dLayout",
      }

    if command == "execute_pyaedt":
      return self._execute_pyaedt(desktop, target, arguments)

    project_name = _required_text(arguments, "project_name")
    design_name = _required_text(arguments, "design_name")
    explicit_type = _optional_text(arguments, "app_type")
    app_type = self._resolve_app_type(
        desktop, project_name, design_name, explicit_type
    )
    app = self._get_or_create_app(
        target,
        project_name=project_name,
        design_name=design_name,
        app_type=app_type,
    )

    if command == "list_setups":
      return self._list_setups(app, app_type, target, project_name, design_name)
    if command == "create_setup":
      return self._create_setup(
          app, app_type, target, project_name, design_name, arguments
      )
    if command == "add_sweep":
      return self._add_sweep(
          app, app_type, target, project_name, design_name, arguments
      )
    if command == "start_analysis":
      return self._start_analysis(
          app, app_type, target, project_name, design_name, arguments
      )
    if command == "analysis_status":
      return self._analysis_status(
          app, app_type, target, project_name, design_name
      )
    if command == "export_touchstone":
      return self._export_touchstone(
          app, app_type, target, project_name, design_name, arguments
      )
    if command == "export_report_data":
      return self._export_report_data(
          app, app_type, target, project_name, design_name, arguments
      )
    if command == "export_image":
      return self._export_image(
          app, app_type, target, project_name, design_name, arguments
      )
    raise BackendCommandError(f"Unhandled design command: {command!r}.")

  def _list_setups(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
  ) -> dict[str, Any]:
    setup_summaries: list[dict[str, Any]] = []
    setups_list = list(getattr(app, "setups", []) or [])
    if setups_list:
      for setup_obj in setups_list:
        s_name = str(getattr(setup_obj, "name", setup_obj))
        sweeps_raw = getattr(setup_obj, "sweeps", []) or []
        sweep_names = [str(getattr(sw, "name", sw)) for sw in sweeps_raw]
        setup_summaries.append({"name": s_name, "sweeps": sweep_names})
    elif hasattr(app, "get_setups"):
      for s_name in app.get_setups():
        setup_summaries.append({"name": str(s_name), "sweeps": []})

    ports: list[str] = []
    for attr in ("excitation_names", "ports", "port_list"):
      val = getattr(app, attr, None)
      if isinstance(val, (list, tuple)):
        ports = [str(x) for x in val]
        break

    boundaries: list[str] = []
    if app_type != "Circuit":
      try:
        raw_bounds = getattr(app, "boundaries", None)
      except Exception:  # pylint: disable=broad-exception-caught
        raw_bounds = None
      if isinstance(raw_bounds, (list, tuple)):
        for b_item in raw_bounds:
          b_name = getattr(b_item, "name", b_item)
          boundaries.append(str(b_name))
      elif isinstance(raw_bounds, Mapping):
        boundaries = [str(k) for k in raw_bounds.keys()]

    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "setups": setup_summaries,
        "ports": ports,
        "boundaries": boundaries,
    }

  def _create_setup(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    create_fn = getattr(app, "create_setup", None)
    if not callable(create_fn):
      raise BackendCommandError(
          f"Solver {app_type} does not expose create_setup()."
      )
    setup_name = _required_text(arguments, "setup_name")
    setup_type = _optional_text(arguments, "setup_type")
    props = arguments.get("props") or {}
    if not isinstance(props, Mapping):
      raise BackendCommandError("props must be a dictionary of setup options.")

    sig = inspect.signature(create_fn)
    call_kwargs: dict[str, Any] = dict(props)
    if setup_type and "setup_type" in sig.parameters:
      call_kwargs["setup_type"] = setup_type
    setup_obj = create_fn(name=setup_name, **call_kwargs)
    if setup_obj is False or setup_obj is None:
      raise BackendCommandError(
          f"create_setup failed for {setup_name!r} on {app_type}."
      )
    created_name = str(getattr(setup_obj, "name", setup_name))
    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "setup_name": created_name,
    }

  def _add_sweep(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    setup_name = _required_text(arguments, "setup_name")
    sweep_name = _optional_text(arguments, "sweep_name") or None
    unit = _optional_text(arguments, "unit", "GHz")
    sweep_type = _optional_text(arguments, "sweep_type", "Interpolating")
    start_freq = float(arguments.get("start_frequency", 1.0))
    stop_freq = float(arguments.get("stop_frequency", 10.0))
    count = arguments.get("count")
    step_size = arguments.get("step_size")

    sweep_obj: Any = None
    if step_size is not None and float(step_size) > 0:
      step_val = float(step_size)
      if hasattr(app, "create_linear_step_sweep"):
        sweep_obj = app.create_linear_step_sweep(
            setup=setup_name,
            unit=unit,
            start_frequency=start_freq,
            stop_frequency=stop_freq,
            step_size=step_val,
            name=sweep_name,
            sweep_type=sweep_type,
        )
      else:
        setup_obj = self._find_setup(app, setup_name)
        if hasattr(setup_obj, "create_linear_step_sweep"):
          sweep_obj = setup_obj.create_linear_step_sweep(
              unit=unit,
              start_frequency=start_freq,
              stop_frequency=stop_freq,
              step_size=step_val,
              name=sweep_name,
              sweep_type=sweep_type,
          )
        elif hasattr(setup_obj, "add_sweep_step"):
          sweep_obj = setup_obj.add_sweep_step(
              start=start_freq,
              stop=stop_freq,
              step_size=step_val,
              units=unit,
          )
        elif self._set_circuit_sweep_data(
            setup_obj, start_freq, stop_freq, step_val, unit
        ):
          sweep_obj = True
    else:
      pts = int(count) if count is not None else 101
      if hasattr(app, "create_linear_count_sweep"):
        sweep_obj = app.create_linear_count_sweep(
            setup=setup_name,
            unit=unit,
            start_frequency=start_freq,
            stop_frequency=stop_freq,
            num_of_freq_points=pts,
            name=sweep_name,
            sweep_type=sweep_type,
        )
      else:
        setup_obj = self._find_setup(app, setup_name)
        if hasattr(setup_obj, "create_frequency_sweep"):
          sweep_obj = setup_obj.create_frequency_sweep(
              unit=unit,
              start_frequency=start_freq,
              stop_frequency=stop_freq,
              num_of_freq_points=pts,
              name=sweep_name,
              sweep_type=sweep_type,
          )
        elif hasattr(setup_obj, "add_sweep_count"):
          sweep_obj = setup_obj.add_sweep_count(
              start=start_freq,
              stop=stop_freq,
              count=pts,
              units=unit,
          )
        elif hasattr(setup_obj, "add_sweep"):
          sweep_obj = setup_obj.add_sweep(
              name=sweep_name, sweep_type=sweep_type
          )
        elif self._set_circuit_sweep_data(
            setup_obj,
            start_freq,
            stop_freq,
            (stop_freq - start_freq) / max(pts - 1, 1),
            unit,
        ):
          sweep_obj = True

    if sweep_obj is False or sweep_obj is None:
      raise BackendCommandError(
          f"Failed to add sweep to setup {setup_name!r} on {app_type}."
      )
    resolved_name = (
        str(getattr(sweep_obj, "name", sweep_name or "Sweep"))
        if not isinstance(sweep_obj, bool)
        else (sweep_name or "Sweep")
    )
    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "setup_name": setup_name,
        "sweep_name": resolved_name,
        "start_frequency": start_freq,
        "stop_frequency": stop_freq,
        "unit": unit,
        "sweep_type": sweep_type,
    }

  @staticmethod
  def _set_circuit_sweep_data(
      setup_obj: Any,
      start_freq: float,
      stop_freq: float,
      step_val: float,
      unit: str,
  ) -> bool:
    props = getattr(setup_obj, "props", None)
    if not isinstance(props, MutableMapping):
      return False
    sweep_data = (
        f"LIN {start_freq:g}{unit} {stop_freq:g}{unit} {step_val:g}{unit}"
    )
    sweep_def = props.get("SweepDefinition")
    if isinstance(sweep_def, MutableMapping):
      sweep_def["Data"] = sweep_data
    else:
      props["SweepDefinition"] = {"Data": sweep_data}
    update_fn = getattr(setup_obj, "update", None)
    if callable(update_fn):
      return update_fn() is not False
    return True

  @staticmethod
  def _find_setup(app: Any, setup_name: str) -> Any:
    get_setup = getattr(app, "get_setup", None)
    if callable(get_setup):
      found = get_setup(setup_name)
      if found:
        return found
    for item in getattr(app, "setups", []) or []:
      if str(getattr(item, "name", "")) == setup_name:
        return item
    raise BackendCommandError(f"Setup {setup_name!r} not found in design.")

  def _start_analysis(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    setup_name = _optional_text(arguments, "setup_name")
    blocking = arguments.get("blocking", False)
    if not isinstance(blocking, bool):
      raise BackendCommandError("blocking must be a boolean.")

    if hasattr(app, "analyze_setup") and setup_name:
      started = bool(app.analyze_setup(name=setup_name, blocking=blocking))
    elif hasattr(app, "analyze"):
      sig = inspect.signature(app.analyze)
      kw: dict[str, Any] = {}
      if setup_name and "setup" in sig.parameters:
        kw["setup"] = setup_name
      if "blocking" in sig.parameters:
        kw["blocking"] = blocking
      started = bool(app.analyze(**kw))
    else:
      raise BackendCommandError(
          f"Solver {app_type} does not expose analyze_setup() or analyze()."
      )

    result: dict[str, Any] = {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "setup_name": setup_name or None,
        "blocking": blocking,
        "started": started,
    }
    warnings = _linux_mainwin_warnings(app_type, target)
    if warnings:
      result["warnings"] = warnings
    return result

  def _analysis_status(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
  ) -> dict[str, Any]:
    running = False
    if hasattr(app, "are_there_simulations_running"):
      running = bool(_read_value(app, "are_there_simulations_running"))
    setups: list[str] = []
    if hasattr(app, "get_setups"):
      setups = [str(item) for item in app.get_setups()]
    elif hasattr(app, "setups"):
      setups = [
          str(getattr(item, "name", item))
          for item in getattr(app, "setups", []) or []
      ]
    result: dict[str, Any] = {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "running": running,
        "setups": setups,
    }
    warnings = _linux_mainwin_warnings(app_type, target)
    if warnings:
      result["warnings"] = warnings
    return result

  def _export_touchstone(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    export_fn = getattr(app, "export_touchstone", None)
    if not callable(export_fn):
      raise BackendCommandError(
          f"Solver {app_type} does not support Touchstone S-parameter export."
      )
    output_file = _required_text(arguments, "output_file")
    setup_name = _optional_text(arguments, "setup_name") or None
    sweep_name = _optional_text(arguments, "sweep_name") or None
    pathlib.Path(output_file).parent.mkdir(parents=True, exist_ok=True)
    exported = export_fn(
        setup=setup_name,
        sweep=sweep_name,
        output_file=output_file,
    )
    if exported is False:
      raise BackendCommandError(
          f"export_touchstone failed for {project_name}/{design_name}."
      )
    resolved_path = (
        str(exported) if isinstance(exported, str) and exported else output_file
    )
    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "output_file": resolved_path,
        "exported": True,
    }

  def _export_report_data(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    output_file = _optional_text(arguments, "output_file")
    plot_name = _optional_text(arguments, "plot_name")
    setup_sweep_name = _optional_text(arguments, "setup_sweep_name") or None
    expressions = arguments.get("expressions")
    post = getattr(app, "post", None)
    if post is None:
      raise BackendCommandError(
          f"Solver {app_type} has no postprocessor available."
      )

    if plot_name and output_file and hasattr(post, "export_report_to_file"):
      out_path = pathlib.Path(output_file)
      out_path.parent.mkdir(parents=True, exist_ok=True)
      ext = out_path.suffix or ".csv"
      exported = post.export_report_to_file(
          output_dir=str(out_path.parent),
          plot_name=plot_name,
          extension=ext,
      )
      if exported is False:
        raise BackendCommandError(f"Failed to export report {plot_name!r}.")
      return {
          "target": target.to_dict(),
          "project_name": project_name,
          "design_name": design_name,
          "app_type": app_type,
          "plot_name": plot_name,
          "output_file": (
              str(exported) if isinstance(exported, str) else str(out_path)
          ),
          "exported": True,
      }

    if hasattr(post, "get_solution_data"):
      sol_data = post.get_solution_data(
          expressions=expressions,
          setup_sweep_name=setup_sweep_name,
      )
      if sol_data is False or sol_data is None:
        raise BackendCommandError(
            "post.get_solution_data returned no solution data."
        )
      exported_path = None
      if output_file and hasattr(sol_data, "export_data_to_csv"):
        pathlib.Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        sol_data.export_data_to_csv(output_file)
        exported_path = output_file
      expr_list = list(getattr(sol_data, "expressions", []) or [])
      primary_sweep = getattr(sol_data, "primary_sweep_values", []) or []
      return {
          "target": target.to_dict(),
          "project_name": project_name,
          "design_name": design_name,
          "app_type": app_type,
          "expressions": [str(e) for e in expr_list],
          "point_count": len(primary_sweep),
          "output_file": exported_path,
          "exported": True,
      }

    raise BackendCommandError(
        f"Solver {app_type} postprocessor cannot export report data."
    )

  def _export_image(
      self,
      app: Any,
      app_type: str,
      target: target_mod.SessionTarget,
      project_name: str,
      design_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    output_file = _required_text(arguments, "output_file")
    orientation = _optional_text(arguments, "orientation", "isometric")
    show_axis = bool(arguments.get("show_axis", True))
    show_grid = bool(arguments.get("show_grid", True))
    width = int(arguments.get("width", 1920) or 1920)
    height = int(arguments.get("height", 1080) or 1080)

    out_path = pathlib.Path(os.path.expanduser(output_file)).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    post = getattr(app, "post", None)
    export_pic = getattr(post, "export_model_picture", None) if post else None
    if not callable(export_pic):
      raise BackendCommandError(
          f"Solver {app_type} does not expose post.export_model_picture()."
      )

    sig = inspect.signature(export_pic)
    if "output_file" in sig.parameters:
      exported = export_pic(
          output_file=str(out_path),
          width=width,
          height=height,
      )
    else:
      pic_kwargs: dict[str, Any] = {"full_name": str(out_path)}
      if "show_axis" in sig.parameters:
        pic_kwargs["show_axis"] = show_axis
      if "show_grid" in sig.parameters:
        pic_kwargs["show_grid"] = show_grid
      if "orientation" in sig.parameters:
        pic_kwargs["orientation"] = orientation
      if "width" in sig.parameters:
        pic_kwargs["width"] = width
      if "height" in sig.parameters:
        pic_kwargs["height"] = height
      exported = export_pic(**pic_kwargs)

    if exported is False:
      raise BackendCommandError(
          f"export_model_picture failed for {project_name}/{design_name}."
      )
    resolved_file = (
        str(exported)
        if isinstance(exported, str) and exported
        else str(out_path)
    )
    return {
        "target": target.to_dict(),
        "project_name": project_name,
        "design_name": design_name,
        "app_type": app_type,
        "output_file": resolved_file,
        "exported": True,
    }

  def _execute_pyaedt(
      self,
      desktop: Any,
      target: target_mod.SessionTarget,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    code = _required_text(arguments, "code")
    project_name = _optional_text(arguments, "project_name")
    design_name = _optional_text(arguments, "design_name")
    explicit_type = _optional_text(arguments, "app_type")
    dry_run = arguments.get("dry_run", True)
    if not isinstance(dry_run, bool):
      raise BackendCommandError("dry_run must be a boolean.")

    if not project_name:
      project_name = _object_name(desktop.active_project()) or ""
    if not design_name and project_name:
      design_name = (
          _object_name(_active_design(desktop, desktop.active_project())) or ""
      )

    resolved_type = ""
    if project_name and design_name:
      resolved_type = self._resolve_app_type(
          desktop, project_name, design_name, explicit_type
      )
    elif explicit_type:
      resolved_type = execute_guard.normalize_app_type(explicit_type)

    guard = execute_guard.inspect_code(
        code, app_type=resolved_type, dry_run=dry_run
    )
    if not guard.ok:
      first_msg = (
          guard.violations[0]["message"]
          if guard.violations
          else "Blocked by execute_guard."
      )
      raise BackendCommandError(f"GUARD_BLOCKED: {first_msg}")

    if dry_run:
      return {
          "target": target.to_dict(),
          "dry_run": True,
          "executed": False,
          "app_type": resolved_type or None,
          "project_name": project_name or None,
          "design_name": design_name or None,
          **guard.to_dict(),
      }

    app = None
    if project_name and design_name:
      app = self._get_or_create_app(
          target,
          project_name=project_name,
          design_name=design_name,
          app_type=resolved_type or "Hfss",
      )

    stdout_buf = io.StringIO()
    scope: dict[str, Any] = {
        "__builtins__": _build_safe_builtins(),
        "__name__": "__execute_pyaedt__",
        "desktop": desktop,
        "app": app,
        "result": None,
        "print": lambda *a, **k: print(
            *a, **{**k, "file": k.get("file", stdout_buf)}
        ),
    }
    if app is not None and resolved_type:
      scope[resolved_type.lower()] = app

    compiled = compile(code, "<execute_pyaedt>", "exec")
    exec(compiled, scope, scope)  # pylint: disable=exec-used

    raw_stdout = stdout_buf.getvalue()
    clipped_stdout, was_truncated = execute_guard.truncate_output(raw_stdout)

    user_result = scope.get("result")
    serialized_result: Any
    try:
      import json  # pylint: disable=g-import-not-at-top

      json.dumps(user_result, allow_nan=False)
      serialized_result = user_result
    except (TypeError, ValueError):
      serialized_result = repr(user_result)

    raw_res_str = str(serialized_result)
    if len(raw_res_str.encode("utf-8", errors="replace")) > (
        execute_guard.MAX_OUTPUT_BYTES
    ):
      serialized_result, res_trunc = execute_guard.truncate_output(raw_res_str)
      was_truncated = was_truncated or res_trunc

    return {
        "target": target.to_dict(),
        "dry_run": False,
        "executed": True,
        "app_type": resolved_type or None,
        "project_name": project_name or None,
        "design_name": design_name or None,
        "stdout": clipped_stdout,
        "output_truncated": was_truncated,
        "user_result": serialized_result,
        "warnings": guard.warnings,
    }
