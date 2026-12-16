"""CST Studio Suite API discovery and control-path router (`knowledge.py`).

Implements the read-only discovery layer of `cst-simulation`:
1. `search_cst_api`: delegates search, filter aliases, and filter validation to
   `cst_simulation/scripts/query_cst_api.py` (`search_cst_api`) and returns a
   compact payload (`matches`, `filters`, `warnings`, `catalog_source`). A
   small seed catalog is searched only when the engine or its catalog inputs
   are missing, and that fallback is always flagged in `warnings`.
2. `recommend_control_path`: ranks automation routes and CST-specific platform
   invariants from `cst_simulation/references/cst_control_paths.json`.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib.util
import json
import os
import pathlib
import re
import sys
from typing import Any

DEFAULT_LIMIT = 8
MAX_LIMIT = 50

_FILTER_FIELDS: tuple[str, ...] = ("layer", "solver", "verified", "module")
_STATS_KEYS: tuple[str, ...] = (
    "total_catalog_entries",
    "counts_by_vendor",
    "counts_by_layer",
    "counts_by_solver",
    "counts_by_verified",
)

# Last-resort seed entries, searched only when neither `query_cst_api.py` nor
# its catalog/`references/` inputs exist (`catalog_source="seed"` + warning).
_SEED_API_CATALOG: tuple[dict[str, str], ...] = (
    {
        "vendor": "cst",
        "module": "cst.interface",
        "signature": (
            "cst.interface.DesignEnvironment.new() -> DesignEnvironment"
        ),
        "purpose": (
            "Spawn an isolated CST Design Environment instance without passing"
            " --hide; follow immediately with set_quiet_mode(True)."
        ),
        "layer": "python_interface",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.interface",
        "signature": "DesignEnvironment.connect(pid: int) -> DesignEnvironment",
        "purpose": (
            "Attach to an already running CST Design Environment process by PID"
            " (use strictly read-only when attach=True)."
        ),
        "layer": "python_interface",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.interface",
        "signature": (
            "DesignEnvironment.set_quiet_mode(flag: bool = True) -> None"
        ),
        "purpose": (
            "Suppress blocking CST warning/message boxes during automated"
            " Python execution."
        ),
        "layer": "python_interface",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.interface",
        "signature": (
            "Modeler.add_to_history(header: str, vba_code: str, timeout: int ="
            " None) -> bool"
        ),
        "purpose": (
            "Append a persistent VBA history item to the 3D model so parametric"
            " Rebuild preserves geometry, ports, and solver settings."
        ),
        "layer": "python_interface",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.results",
        "signature": (
            "cst.results.ProjectFile(filepath: str, allow_interactive: bool ="
            " False)"
        ),
        "purpose": (
            "Open a .cst project archive or live result store in Python without"
            " consuming a solver license seat."
        ),
        "layer": "python_results",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.results",
        "signature": (
            "ResultModule.get_result_item(treepath: str, run_id: int = 0,"
            " load_impedances: bool = True)"
        ),
        "purpose": (
            "Read complex 0D/1D S-parameter, impedance, or monitor curve data"
            " from the CST result tree."
        ),
        "layer": "python_results",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "cst.eda.pcb_api",
        "signature": "PCB.geo_items(all: bool = True) -> list",
        "purpose": (
            "Enumerate stackup, net, trace, padstack, and polygon cutout"
            " geometry items from a CST PCB layout."
        ),
        "layer": "python_eda",
        "solver": "pcb",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "Brick",
        "signature": "Brick.Create()",
        "purpose": (
            "Create a 3D rectangular brick solid inside a With Brick ... End"
            " With history block after setting Name, Component, Material, and"
            " Xrange/Yrange/Zrange."
        ),
        "layer": "vba_3d",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "Units",
        "signature": "Units.Geometry(unit: String)",
        "purpose": (
            "Define project geometry length unit (e.g. 'mm', 'um', 'mil')"
            " inside a With Units ... End With history block."
        ),
        "layer": "vba_3d",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "Solver",
        "signature": "Solver.Start() -> Long",
        "purpose": "Run the 3D Time Domain (FIT) transient full-wave solver.",
        "layer": "vba_3d",
        "solver": "time_domain",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "FDSolver",
        "signature": "FDSolver.Start() -> Long",
        "purpose": (
            "Run the 3D Frequency Domain (FEM) tetrahedral/hexahedral solver."
        ),
        "layer": "vba_3d",
        "solver": "frequency_domain",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "EigenmodeSolver",
        "signature": "EigenmodeSolver.Start() -> Long",
        "purpose": "Run the 3D Eigenmode cavity resonance and Q-factor solver.",
        "layer": "vba_3d",
        "solver": "eigenmode",
        "verified": "doc-only",
    },
    {
        "vendor": "cst",
        "module": "IESolver",
        "signature": "IESolver.Start() -> Long",
        "purpose": "Run the 3D Integral Equation (MoM / MLFMM) surface solver.",
        "layer": "vba_3d",
        "solver": "integral_equation",
        "verified": "doc-only",
    },
    {
        "vendor": "cst",
        "module": "AsymptoticSolver",
        "signature": "AsymptoticSolver.Start() -> Long",
        "purpose": (
            "Run the 3D Asymptotic Shooting-and-Bouncing-Rays (SBR) solver."
        ),
        "layer": "vba_3d",
        "solver": "asymptotic",
        "verified": "doc-only",
    },
    {
        "vendor": "cst",
        "module": "TOUCHSTONE",
        "signature": "TOUCHSTONE.Write()",
        "purpose": (
            "Export N-port Touchstone (.sNp) S-parameter network data after"
            " setting FileName, Impedance, and NumberOfPorts."
        ),
        "layer": "vba_3d",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "Plot",
        "signature": (
            "Plot.ExportImage(filename: String, width: Long, height: Long)"
        ),
        "purpose": (
            "Render and export a 3D model viewport PNG/BMP after calling"
            " Plot.RestoreView and Plot.ZoomToStructure."
        ),
        "layer": "vba_3d",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "SimulationTask",
        "signature": "SimulationTask.Update()",
        "purpose": (
            "Execute a Design Studio schematic S-Parameter or Transient"
            " co-simulation task."
        ),
        "layer": "vba_des",
        "solver": "circuit",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "PCBStudio",
        "signature": "EDAImport.Import()",
        "purpose": (
            "Import ODB++, IPC-2581, or EDB layout databases into CST PCB"
            " Studio."
        ),
        "layer": "vba_pcb",
        "solver": "pcb",
        "verified": "doc-only",
    },
    {
        "vendor": "cst",
        "module": "idemmp_fitting",
        "signature": (
            "idemmp_fitting.exe -in <touchstone.sNp> -out <model.mod.h5> -DC 0"
        ),
        "purpose": (
            "Headless IdEM vector-fitting macromodel construction CLI (returns"
            " exit code 1 on normal completion)."
        ),
        "layer": "idem_cli",
        "solver": "idem",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "idemmp_passivity",
        "signature": (
            "idemmp_passivity.exe -in <in.mod.h5> -out <passive.mod.h5>"
        ),
        "purpose": "Headless IdEM passivity check and enforcement CLI.",
        "layer": "idem_cli",
        "solver": "idem",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "idemmp_export",
        "signature": (
            "idemmp_export.exe -in <passive.mod.h5> -out <macromodel.cir>"
            " -type 3"
        ),
        "purpose": "Headless IdEM SPICE subcircuit netlist exporter.",
        "layer": "idem_cli",
        "solver": "idem",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "CSTStudio.Application",
        "signature": "CSTStudio.Application.OpenFile(path: String)",
        "purpose": (
            "Unversioned Windows COM/SaxBasic automation entry point for"
            " opening a .cst project."
        ),
        "layer": "sax_basic",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "CST DESIGN ENVIRONMENT_AMD64",
        "signature": "CST DESIGN ENVIRONMENT_AMD64.exe --hide -m <macro.bas>",
        "purpose": (
            "Run a standalone CST VBA batch macro headlessly from CLI (macro"
            " Sub Main must end with Quit)."
        ),
        "layer": "cli",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "FEST3D",
        "signature": "CST DESIGN ENVIRONMENT_AMD64.exe -fest3d",
        "purpose": (
            "Launch FEST3D waveguide component synthesis and mode-matching"
            " solver environment."
        ),
        "layer": "fest3d",
        "solver": "frequency_domain",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "SPARK3D",
        "signature": "CST DESIGN ENVIRONMENT_AMD64.exe -spark3d",
        "purpose": (
            "Launch SPARK3D RF multipactor and corona breakdown analysis"
            " environment."
        ),
        "layer": "spark3d",
        "solver": "common",
        "verified": "live-verified",
    },
    {
        "vendor": "cst",
        "module": "Opera",
        "signature": "operapy",
        "purpose": (
            "Opera low-frequency FEA electromagnetics and multiphysics Python"
            " automation module."
        ),
        "layer": "opera",
        "solver": "common",
        "verified": "doc-only",
    },
)


class Error(ValueError):
  """Structured API search or control-path lookup error."""

  def __init__(
      self, code: str, message: str, *, suggestion: str | None = None
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion


KnowledgeError = Error


def default_control_paths_json_path() -> pathlib.Path:
  """Locates `references/cst_control_paths.json` relative to `scripts/mcp/`."""
  here = pathlib.Path(os.path.abspath(__file__)).parent
  cand = here.parent.parent / "references" / "cst_control_paths.json"
  if cand.is_file():
    return cand
  return cand


def _discover_query_cst_api_path() -> pathlib.Path | None:
  """Locates `cst_simulation/scripts/query_cst_api.py` when available."""
  here = pathlib.Path(os.path.abspath(__file__)).parent
  cand = here.parent / "query_cst_api.py"
  if cand.is_file():
    return cand
  return None


def _load_query_cst_api_module() -> Any | None:
  """Dynamically loads `cst_simulation/scripts/query_cst_api.py` when present."""
  qpath = _discover_query_cst_api_path()
  if qpath is None or not qpath.is_file():
    return None
  cache_name = f"_cst_mcp_query_api_{abs(hash(str(qpath)))}"
  existing = sys.modules.get(cache_name)
  if existing is not None:
    return existing
  try:
    spec = importlib.util.spec_from_file_location(cache_name, str(qpath))
    if spec is None or spec.loader is None:
      return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[cache_name] = mod
    spec.loader.exec_module(mod)
    return mod
  except Exception:  # pylint: disable=broad-exception-caught
    sys.modules.pop(cache_name, None)
    return None


def _seed_values(field_name: str) -> list[str]:
  """Returns the sorted filter values present in `_SEED_API_CATALOG`."""
  return sorted({row[field_name] for row in _SEED_API_CATALOG})


def _normalize_with_engine(
    qmod: Any | None, field_name: str, raw: str | None
) -> str:
  """Normalizes one filter value via `query_cst_api.normalize_<field>`."""
  value = (raw or "").strip()
  if not value:
    return ""
  if field_name == "module":
    return value
  normalizer = getattr(qmod, f"normalize_{field_name}", None)
  if callable(normalizer):
    return str(normalizer(value))
  return value


def _validate_limit(limit: Any) -> int:
  """Returns `limit` as an int in `1..MAX_LIMIT` or raises `INVALID_ARGUMENT`."""
  if isinstance(limit, bool):
    lim = None
  else:
    try:
      lim = int(limit)
    except (TypeError, ValueError):
      lim = None
  if lim is None or not 1 <= lim <= MAX_LIMIT:
    raise KnowledgeError(
        "INVALID_ARGUMENT",
        f"`limit` must be an integer from 1 to {MAX_LIMIT} (got {limit!r}).",
    )
  return lim


class CstKnowledgeIndex:
  """API catalog searcher (delegating to `query_cst_api.py`) and control router."""

  def __init__(
      self,
      *,
      control_paths_json: pathlib.Path | None = None,
      force_seed_catalog: bool = False,
  ) -> None:
    cpath = control_paths_json or default_control_paths_json_path()
    raw_ctrl = json.loads(cpath.read_text(encoding="utf-8"))
    self.platform_rules: dict[str, str] = dict(
        raw_ctrl.get("platform_rules", {})
    )
    self._routes: list[dict[str, Any]] = list(raw_ctrl.get("routes", []))
    self._force_seed = force_seed_catalog

  def _engine(self) -> Any | None:
    if self._force_seed:
      return None
    qmod = _load_query_cst_api_module()
    if qmod is None or not hasattr(qmod, "search_cst_api"):
      return None
    return qmod

  def search_api(
      self,
      query: str = "",
      *,
      layer: str | None = None,
      solver: str | None = None,
      verified: str | None = None,
      module: str | None = None,
      limit: int = DEFAULT_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches CST APIs via `query_cst_api.search_cst_api`.

    Filter aliases and validation are owned by `query_cst_api.py`
    (`LAYER_ALIASES`, `SOLVER_ALIASES`, `VERIFIED_ALIASES`, `VALID_*`). An
    empty `query` with at least one filter browses the filtered rows.

    Args:
      query: Keyword, literal signature, or regex query; may be empty when a
        filter is set.
      layer: Optional CST layer or alias (e.g. `vba_3d`, `python`, `idem`).
      solver: Optional CST solver or alias (e.g. `time_domain`, `t_solver`).
      verified: Optional verification status or alias (e.g. `live`).
      module: Optional case-insensitive module substring.
      limit: Number of matches to return, from 1 to `MAX_LIMIT`.
      include_stats: When true, add catalog-wide `counts_by_*` dictionaries.

    Returns:
      `query`, `filters`, `count`, `match_count`, `catalog_source`, `matches`,
      and `warnings` (plus stats keys when `include_stats` is true).

    Raises:
      KnowledgeError: `EMPTY_QUERY`, `INVALID_ARGUMENT`, or the engine's error
        code when the search cannot run.
    """
    q = (query or "").strip()
    raw_filters = {
        "layer": layer,
        "solver": solver,
        "verified": verified,
        "module": module,
    }
    if not q and not any((v or "").strip() for v in raw_filters.values()):
      raise KnowledgeError(
          "EMPTY_QUERY",
          "Provide a non-empty `query`, or set `layer`, `solver`, `verified`,"
          " or `module` to browse CST APIs.",
      )
    lim = _validate_limit(limit)

    qmod = self._engine()
    if qmod is None:
      return self._search_seed(
          q,
          raw_filters,
          lim,
          qmod=_load_query_cst_api_module() if self._force_seed else None,
          reason=(
              "seed catalog forced by caller"
              if self._force_seed
              else "query_cst_api.py was not found"
          ),
      )
    try:
      res = qmod.search_cst_api(
          q,
          layer=(layer or "").strip(),
          solver=(solver or "").strip(),
          verified=(verified or "").strip(),
          module=(module or "").strip(),
          limit=lim,
      )
    except FileNotFoundError as exc:
      return self._search_seed(
          q, raw_filters, lim, qmod=qmod, reason=f"catalog missing ({exc})"
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      raise KnowledgeError(
          "SEARCH_ENGINE_ERROR",
          f"query_cst_api.search_cst_api failed: {type(exc).__name__}: {exc}",
          suggestion=(
              'Run `python3 scripts/query_cst_api.py "<query>" --json` to'
              " reproduce the error."
          ),
      ) from exc

    if not isinstance(res, Mapping) or not res.get("ok"):
      err = res.get("error") if isinstance(res, Mapping) else None
      err = err if isinstance(err, Mapping) else {}
      message = str(err.get("message") or "CST API search failed.")
      raise KnowledgeError(
          str(err.get("code") or "SEARCH_ENGINE_ERROR"),
          message.replace("Unknown --", "Unknown "),
      )

    filters = {f: str(res.get(f) or "") or None for f in _FILTER_FIELDS}
    matches: list[dict[str, Any]] = []
    for raw_m in res.get("matches") or ():
      if not isinstance(raw_m, Mapping):
        continue
      item: dict[str, Any] = {
          k: raw_m[k]
          for k in (
              "vendor",
              "module",
              "signature",
              "purpose",
              "layer",
              "solver",
              "verified",
              "id",
              "kind",
          )
          if k in raw_m
      }
      purp = item.get("purpose")
      if isinstance(purp, str) and len(purp) > 64:
        item["purpose"] = purp[:61].rstrip() + "..."
      if "score" in raw_m:
        item["score"] = round(float(raw_m["score"]), 1)
      matches.append(item)
    match_count = int(res.get("match_count", len(matches)))
    warnings: list[str] = []
    for field_name in ("layer", "solver", "verified"):
      value = filters[field_name]
      counts = res.get(f"counts_by_{field_name}")
      if value and isinstance(counts, Mapping) and not counts.get(value):
        warnings.append(
            f"{field_name} filter matches no catalog rows: no CST entry has"
            f" {field_name}={value!r}; drop the filter or pick a value from"
            f" `include_stats=True` counts_by_{field_name}."
        )
    if match_count == 0:
      hint = res.get("suggested_regex")
      warnings.append(
          "0 matches: try fewer keywords, drop filters"
          + (f", or a broader regex such as {hint!r}." if hint else ".")
      )

    conf = str(res.get("confidence") or ("high" if matches else "low"))
    no_conf = bool(res.get("no_confident_match", False))
    out: dict[str, Any] = {
        "query": q,
        "filters": filters,
        "count": len(matches),
        "match_count": match_count,
        "catalog_source": self._catalog_source(qmod),
        "confidence": conf,
        "no_confident_match": no_conf,
        "matches": matches,
        "warnings": warnings,
    }
    if no_conf or conf == "low":
      sugg = list(res.get("suggestions") or ())
      if sugg:
        out["suggestions"] = sugg
    if include_stats:
      for key in _STATS_KEYS:
        if key in res:
          out[key] = res[key]
    return out

  def get_api_detail(
      self,
      ids: list[str] | str,
      *,
      max_members: int = 200,
  ) -> dict[str, Any]:
    """Hydrates full untruncated CST API records via `query_cst_api`."""
    qmod = self._engine()
    if qmod is None or not hasattr(qmod, "get_api_detail"):
      raise KnowledgeError(
          "CATALOG_UNAVAILABLE",
          "scripts/query_cst_api.py is unavailable; API detail hydration"
          " requires the full CST catalog.",
      )
    refs_dir = default_control_paths_json_path().parent
    try:
      res = qmod.get_api_detail(
          ids,
          refs_dir=refs_dir if refs_dir.is_dir() else None,
          max_members=max_members,
      )
    except FileNotFoundError as exc:
      raise KnowledgeError("CATALOG_UNAVAILABLE", str(exc)) from exc
    if not isinstance(res, Mapping) or not res.get("ok"):
      err = res.get("error") if isinstance(res, Mapping) else None
      err = err if isinstance(err, Mapping) else {}
      raise KnowledgeError(
          str(err.get("code") or "DETAIL_ENGINE_ERROR"),
          str(err.get("message") or "CST API detail lookup failed."),
      )
    out = dict(res)
    out["catalog_source"] = self._catalog_source(qmod)
    return out

  @staticmethod
  def _catalog_source(qmod: Any) -> str:
    """Names the catalog `query_cst_api.load_catalog` actually reads."""
    path_fn = getattr(qmod, "default_catalog_path", None)
    if callable(path_fn):
      cat = pathlib.Path(path_fn())
      if cat.is_file():
        return cat.name
    return "references/*.md"

  def _search_seed(
      self,
      q: str,
      raw_filters: Mapping[str, str | None],
      lim: int,
      *,
      qmod: Any | None,
      reason: str,
  ) -> dict[str, Any]:
    """Searches `_SEED_API_CATALOG`; used only when the real catalog is absent."""
    filters: dict[str, str | None] = {}
    for field_name in _FILTER_FIELDS:
      value = _normalize_with_engine(qmod, field_name, raw_filters[field_name])
      if value and field_name != "module":
        valid = _seed_values(field_name)
        lowered = {v.lower(): v for v in valid}
        if value.lower() not in lowered:
          raise KnowledgeError(
              "INVALID_ARGUMENT",
              f"Unknown {field_name} {raw_filters[field_name]!r} for the seed"
              f" catalog; valid values: {', '.join(valid)}.",
          )
        value = lowered[value.lower()]
      filters[field_name] = value or None

    q_low = q.lower()
    tokens = [t for t in re.split(r"[^A-Za-z0-9_.+-]+", q_low) if t]
    mod_low = (filters["module"] or "").lower()
    scored: list[tuple[float, dict[str, str]]] = []
    for row in _SEED_API_CATALOG:
      if any(
          filters[f] and row[f] != filters[f]
          for f in ("layer", "solver", "verified")
      ):
        continue
      if mod_low and mod_low not in row["module"].lower():
        continue
      hay_sig = row["signature"].lower()
      hay_mod = row["module"].lower()
      hay_purp = row["purpose"].lower()
      score = 0.0
      if q_low and q_low in hay_sig:
        score += 12.0
      if q_low and q_low in hay_mod:
        score += 10.0
      for tok in tokens:
        if tok in hay_sig:
          score += 5.0
        if tok in hay_mod:
          score += 4.0
        if tok in hay_purp:
          score += 2.0
      if not tokens:
        score += 1.0
      if score > 0.0:
        scored.append((score, dict(row)))

    scored.sort(key=lambda item: (-item[0], item[1]["signature"]))
    top = [item[1] for item in scored[:lim]]
    return {
        "query": q,
        "filters": filters,
        "count": len(top),
        "match_count": len(scored),
        "catalog_source": "seed",
        "matches": top,
        "warnings": [
            f"Searched the {len(_SEED_API_CATALOG)}-row seed catalog only"
            f" ({reason}); restore scripts/query_cst_api.py and"
            " scripts/cst_api_catalog.json.gz for full coverage."
        ],
    }

  def _normalize_solver(self, solver: str | None) -> str:
    """Normalizes and validates `solver` via `query_cst_api.py` tables."""
    if not (solver or "").strip():
      return ""
    qmod = _load_query_cst_api_module()
    value = _normalize_with_engine(qmod, "solver", solver)
    valid = list(getattr(qmod, "VALID_SOLVERS", ()) or _seed_values("solver"))
    if value not in valid:
      raise KnowledgeError(
          "INVALID_ARGUMENT",
          f"Unknown solver {solver!r}; valid values: {', '.join(valid)}.",
      )
    return value

  def recommend_control_path(
      self,
      task: str,
      *,
      solver: str | None = None,
      app: str | None = None,
      os_name: str | None = None,
  ) -> dict[str, Any]:
    """Ranks CST automation workflows from `references/cst_control_paths.json`."""
    t_clean = (task or "").strip()
    if not t_clean:
      raise KnowledgeError(
          "EMPTY_TASK",
          "Provide a non-empty `task` description to `recommend_control_path`.",
      )
    norm_solver = self._normalize_solver(solver) or None
    app_low = (app or "").strip().lower()
    task_low = t_clean.lower()
    task_tokens = [w for w in re.split(r"[^a-z0-9_+]+", task_low) if w]

    scored: list[tuple[float, dict[str, Any]]] = []
    for route in self._routes:
      score = 0.0
      if route["task_id"].lower() == task_low:
        score += 30.0
      elif task_low in route["task_id"].lower():
        score += 15.0
      if norm_solver and norm_solver in route.get("solvers", ()):
        score += 14.0
      if app_low and any(
          app_low == a.lower() or app_low in a.lower()
          for a in route.get("apps", ())
      ):
        score += 14.0
      kws = " ".join(route.get("keywords", ())).lower()
      title_low = str(route.get("title", "")).lower()
      for tok in task_tokens:
        if tok in kws:
          score += 4.0
        if tok in title_low:
          score += 3.0
      if score > 0.0:
        scored.append((score, route))

    if not scored:
      scored = [(1.0, self._routes[0])]
    scored.sort(key=lambda x: -x[0])

    platform_warnings: list[str] = []
    if os_name and os_name.strip().lower() == "linux":
      linux_msg = (
          "CST Studio Suite simulation execution targets Windows only; on"
          " Linux only read-only API/archive/result inspection and dry-run"
          " previews are available."
      )
      platform_warnings.append(linux_msg)

    return {
        "task": t_clean,
        "solver": norm_solver,
        "app": app or None,
        "count": min(3, len(scored)),
        "recommendations": [r for _, r in scored[:3]],
        "platform_rules": dict(self.platform_rules),
        "platform_warnings": platform_warnings,
    }
