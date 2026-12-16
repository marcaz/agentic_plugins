"""Headless `.aedb` board inspection without launching an AEDT Desktop session.

Uses `pyedb.Edb` in read-only mode inside the worker Python environment to count
stackup layers, nets, components, padstack definitions/instances, ports, and
layout primitives so callers can feed `board_objects` directly into
`recommend_control_path` (e.g. routing 100k+ primitive boards to `.NET EDB`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import importlib
import inspect
import os
import pathlib
from typing import Any, TYPE_CHECKING

if not TYPE_CHECKING and "install_detect" not in globals():
  import install_detect  # pylint: disable=g-import-not-at-top

LARGE_BOARD_OBJECT_THRESHOLD = 100_000


class EdbInspectionError(ValueError):
  """Raised when an `.aedb` path is invalid or cannot be inspected."""


def resolve_aedb_directory(aedb_path: str | pathlib.Path) -> pathlib.Path:
  """Validates and normalizes a path to an `.aedb` folder."""
  if not isinstance(aedb_path, (str, pathlib.Path)):
    raise EdbInspectionError("aedb_path must be a string path to an .aedb dir.")
  raw_str = str(aedb_path).strip()
  if not raw_str:
    raise EdbInspectionError("aedb_path must be a non-empty path.")

  candidate = pathlib.Path(os.path.expanduser(raw_str)).resolve()
  if candidate.is_file() and candidate.name.lower() == "edb.def":
    candidate = candidate.parent

  if not candidate.exists():
    raise EdbInspectionError(f"EDB path does not exist: {str(candidate)!r}.")
  if not candidate.is_dir():
    raise EdbInspectionError(
        "Expected an .aedb directory (or edb.def), got file:"
        f" {str(candidate)!r}."
    )
  if (
      not (candidate / "edb.def").is_file()
      and candidate.suffix.lower() != ".aedb"
  ):
    raise EdbInspectionError(
        f"Directory {str(candidate)!r} does not contain 'edb.def' and is not an"
        " '.aedb' database."
    )
  return candidate


def _safe_len(obj: Any) -> int:
  if obj is None:
    return 0
  try:
    return len(obj)
  except TypeError:
    try:
      return sum(1 for _ in obj)
    except TypeError:
      return 0


def _safe_keys(obj: Any, limit: int = 64) -> list[str]:
  if obj is None:
    return []
  if isinstance(obj, Mapping):
    return [str(k) for k in list(obj.keys())[:limit]]
  if isinstance(obj, (list, tuple, set)):
    out: list[str] = []
    for item in list(obj)[:limit]:
      name = getattr(item, "name", None)
      out.append(str(name if name is not None else item))
    return out
  return []


def _default_edb_factory(
    aedb_dir: pathlib.Path,
    version: str | None,
) -> Any:
  """Opens `pyedb.Edb` in read-only mode using the detected AEDT release."""
  installs = install_detect.discover_aedt_installations()
  effective_version = version
  if installs:
    top = installs[0]
    if top.version_code:
      os.environ.setdefault(
          f"ANSYSEM_ROOT{top.version_code}", str(top.install_dir)
      )
    if not effective_version and top.version != "unknown":
      effective_version = top.version

  try:
    pyedb_mod = importlib.import_module("pyedb")
    edb_cls = getattr(pyedb_mod, "Edb")
  except (ImportError, AttributeError) as exc:
    raise RuntimeError(
        "pyedb is not installed in the worker Python environment. Run"
        " setup_ansys_mcp.py --install --with-pyaedt."
    ) from exc

  sig = inspect.signature(edb_cls)
  kwargs: dict[str, Any] = {"edbpath": str(aedb_dir), "isreadonly": True}
  if effective_version:
    if "version" in sig.parameters:
      kwargs["version"] = effective_version
    elif "edbversion" in sig.parameters:
      kwargs["edbversion"] = effective_version
  return edb_cls(**kwargs)


def _close_edb_safely(edb_handle: Any) -> None:
  """Closes an EDB handle and terminates any owned RPC server subprocess."""
  for method_name in ("close", "close_edb"):
    fn = getattr(edb_handle, method_name, None)
    if not callable(fn):
      continue
    try:
      sig = inspect.signature(fn)
      if "terminate_rpc_session" in sig.parameters:
        fn(terminate_rpc_session=True)
      else:
        fn()
      return
    except Exception:  # pylint: disable=broad-exception-caught
      continue


def inspect_edb_database(
    aedb_path: str | pathlib.Path,
    *,
    version: str = "",
    edb_factory: Callable[[pathlib.Path, str | None], Any] | None = None,
) -> dict[str, Any]:
  """Inspects an `.aedb` database headlessly and returns object counts.

  Args:
    aedb_path: Path to an `.aedb` directory (or its `edb.def` file).
    version: Optional AEDT/EDB version string override.
    edb_factory: Optional `(aedb_dir, version) -> edb` override for hermetic
      unit tests.

  Returns:
    JSON-serializable summary with layer, net, component, padstack, port, and
    primitive counts plus `board_objects` and `recommended_layer`.
  """
  aedb_dir = resolve_aedb_directory(aedb_path)
  opener = edb_factory or _default_edb_factory
  edb = opener(aedb_dir, version.strip() or None)
  if edb is None or getattr(edb, "db", True) is False:
    raise RuntimeError(f"Failed to open EDB database at {str(aedb_dir)!r}.")

  try:
    stackup = getattr(edb, "stackup", None)
    all_layers = getattr(stackup, "layers", None) if stackup else None
    signal_layers = getattr(stackup, "signal_layers", None) if stackup else None
    dielectric_layers = (
        getattr(stackup, "dielectric_layers", None) if stackup else None
    )

    nets_holder = getattr(edb, "nets", None)
    nets_map = (
        getattr(nets_holder, "nets", nets_holder)
        if nets_holder is not None
        else None
    )
    signal_nets = getattr(nets_holder, "signal", None) if nets_holder else None
    power_nets = getattr(nets_holder, "power", None) if nets_holder else None

    components_holder = getattr(edb, "components", None)
    comp_instances = (
        getattr(components_holder, "instances", components_holder)
        if components_holder is not None
        else None
    )

    padstacks_holder = getattr(edb, "padstacks", None)
    padstack_defs = (
        getattr(padstacks_holder, "definitions", None)
        if padstacks_holder is not None
        else None
    )
    padstack_instances = (
        getattr(padstacks_holder, "instances", None)
        if padstacks_holder is not None
        else None
    )

    modeler = getattr(edb, "modeler", None)
    primitives = getattr(modeler, "primitives", None) if modeler else None

    ports_obj = getattr(edb, "ports", None)
    excitations_obj = getattr(edb, "excitations", None)
    port_count = max(_safe_len(ports_obj), _safe_len(excitations_obj))

    layer_count = _safe_len(all_layers)
    signal_layer_count = _safe_len(signal_layers)
    dielectric_layer_count = _safe_len(dielectric_layers)
    net_count = _safe_len(nets_map)
    component_count = _safe_len(comp_instances)
    padstack_def_count = _safe_len(padstack_defs)
    padstack_inst_count = _safe_len(padstack_instances)
    primitive_count = _safe_len(primitives)
    board_objects = primitive_count + padstack_inst_count + component_count

    recommended_layer = (
        "dotnet_edb"
        if board_objects >= LARGE_BOARD_OBJECT_THRESHOLD
        else "pyedb"
    )

    return {
        "aedb_path": str(aedb_dir),
        "requires_live_session": False,
        "layer_count": layer_count,
        "signal_layer_count": signal_layer_count,
        "dielectric_layer_count": dielectric_layer_count,
        "net_count": net_count,
        "signal_net_count": _safe_len(signal_nets),
        "power_net_count": _safe_len(power_nets),
        "component_count": component_count,
        "padstack_definition_count": padstack_def_count,
        "padstack_instance_count": padstack_inst_count,
        "port_count": port_count,
        "primitive_count": primitive_count,
        "board_objects": board_objects,
        "recommended_layer": recommended_layer,
        "layer_names": _safe_keys(all_layers),
        "sample_net_names": _safe_keys(nets_map),
    }
  finally:
    _close_edb_safely(edb)
