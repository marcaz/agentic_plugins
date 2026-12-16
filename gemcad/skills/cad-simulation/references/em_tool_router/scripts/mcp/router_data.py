"""Data layer for `em-tool-router` MCP tools.

Provides:
- Read-only unified EDA API search (`search_eda_api`) over
  `em_tool_router/scripts/eda_api_catalog.json.gz`.
- Physics/task-to-skill routing (`recommend_tool`) backed by
  `em_tool_router/references/routing_matrix.json`.
- Cross-tool workflow handoffs (`list_cross_tool_pipelines`, `get_pipeline`)
  backed by `em_tool_router/references/cross_tool_pipelines.json`.
- Canonical MCP server inventory (`list_mcp_servers`) across the 4 vendor
  simulation MCPs plus `em-tool-router`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib.util
import json
import os
import pathlib
import re
import sys
from typing import Any

_VENDOR_ALIASES: dict[str, str] = {
    "ansys-simulation": "ansys",
    "ansys_simulation": "ansys",
    "pyaedt": "aedt",
    "edb": "pyedb",
    "sigrity-simulation": "sigrity",
    "sigrity_simulation": "sigrity",
    "cadence": "sigrity",
    "ads-simulation": "ads",
    "ads_simulation": "ads",
    "keysight": "ads",
    "cst-simulation": "cst",
    "cst_simulation": "cst",
    "simulia": "cst",
    "cadence-allegro": "allegro",
    "cadence_allegro": "allegro",
    "synopsys": "snps",
}

_DOMAIN_ALIASES: dict[str, str] = {
    "dc": "dcir",
    "ir": "dcir",
    "irdrop": "dcir",
    "ir_drop": "dcir",
    "pi": "pdn",
    "power_integrity": "pdn",
    "fem": "3d_em",
    "3d": "3d_em",
    "fullwave": "3d_em",
    "full_wave": "3d_em",
    "em": "3d_em",
    "2.5d": "2_5d_em",
    "2_5d": "2_5d_em",
    "planar": "2_5d_em",
    "2d": "2d_xsect",
    "xsect": "2d_xsect",
    "cross_section": "2d_xsect",
    "rlgc": "quasistatic",
    "quasi_static": "quasistatic",
    "magnetics": "quasistatic",
    "passivity": "macromodel",
    "idem": "macromodel",
    "si": "hsio",
    "signal_integrity": "hsio",
    "serdes": "hsio",
    "channel": "hsio",
    "rf": "rf_circuit",
    "microwave": "rf_circuit",
    "layout": "ecad",
    "pcb": "ecad",
    "brd": "ecad",
    "electrothermal": "thermal",
    "electro_thermal": "thermal",
    "cfd": "thermal",
    "spice": "circuit_transient",
    "transient": "circuit_transient",
    "circuit": "circuit_transient",
}

_OS_FAMILY_ALIASES: dict[str, str] = {
    "linux": "linux",
    "unix": "linux",
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "any": "any",
    "both": "any",
    "all": "any",
    "auto": "any",
}

_SKILL_FILTER_ALIASES: dict[str, str] = {
    "ansys": "ansys-simulation",
    "ansys-simulation": "ansys-simulation",
    "ansys_simulation": "ansys-simulation",
    "sigrity": "sigrity-simulation",
    "sigrity-simulation": "sigrity-simulation",
    "sigrity_simulation": "sigrity-simulation",
    "ads": "ads-simulation",
    "ads-simulation": "ads-simulation",
    "ads_simulation": "ads-simulation",
    "cst": "cst-simulation",
    "cst-simulation": "cst-simulation",
    "cst_simulation": "cst-simulation",
    "allegro": "cadence-allegro",
    "cadence-allegro": "cadence-allegro",
    "cadence_allegro": "cadence-allegro",
    "router": "em-tool-router",
    "em-tool-router": "em-tool-router",
    "em_tool_router": "em-tool-router",
}

_STOPWORDS: frozenset[str] = frozenset({
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "can",
    "do",
    "for",
    "from",
    "how",
    "i",
    "in",
    "into",
    "is",
    "it",
    "my",
    "need",
    "of",
    "on",
    "or",
    "run",
    "should",
    "simulate",
    "simulation",
    "solver",
    "task",
    "that",
    "the",
    "this",
    "to",
    "tool",
    "use",
    "using",
    "want",
    "what",
    "which",
    "with",
})

CANONICAL_MCP_SERVERS: tuple[dict[str, Any], ...] = (
    {
        "name": "ansys-simulation",
        "skill_name": "ansys-simulation",
        "skill_dir": "skills/ansys_simulation",
        "tool_count": 26,
        "tools": [
            "search_ansys_api",
            "get_ansys_api_detail",
            "recommend_control_path",
            "describe_environment",
            "inspect_edb",
            "list_aedt_sessions",
            "launch_aedt",
            "check_aedt_connection",
            "release_connection",
            "get_project_info",
            "open_project",
            "create_design",
            "create_hfss_design",
            "import_edb",
            "save_project",
            "close_projects",
            "archive_project",
            "list_setups",
            "create_setup",
            "add_sweep",
            "start_analysis",
            "get_analysis_status",
            "export_touchstone",
            "export_report_data",
            "export_image",
            "execute_pyaedt",
        ],
        "launcher_relpath": (
            "skills/ansys_simulation/scripts/mcp/launch_ansys_simulation_mcp.py"
        ),
        "setup_relpath": (
            "skills/ansys_simulation/scripts/mcp/setup_ansys_mcp.py"
        ),
        "setup_command": (
            "python3"
            " ${PLUGIN_ROOT}/skills/ansys_simulation/scripts/mcp/"
            "setup_ansys_mcp.py --check"
        ),
    },
    {
        "name": "sigrity-simulation",
        "skill_name": "sigrity-simulation",
        "skill_dir": "skills/sigrity_simulation",
        "tool_count": 30,
        "tools": [
            "search_sigrity_api",
            "get_sigrity_api_detail",
            "recommend_control_path",
            "describe_environment",
            "check_license",
            "list_jobs",
            "get_job_status",
            "get_job_result",
            "cancel_job",
            "fetch_job_files",
            "parse_result",
            "list_apps",
            "launch_app",
            "run_app_script",
            "capture_app_window",
            "close_app",
            "powerdc_resistance_measurement",
            "powerdc_irdrop",
            "powersi_extract_sparams",
            "powersi_tracecheck",
            "clarity3d_workbench_solve",
            "clarity3d_layout_solve",
            "powertree_run",
            "optimizepi_run",
            "celsius_run",
            "xtractim_run",
            "broadband_spice_fit",
            "translate_to_spd",
            "allegro_extracta",
            "pspice_run",
        ],
        "launcher_relpath": (
            "skills/sigrity_simulation/scripts/mcp/"
            "launch_sigrity_simulation_mcp.py"
        ),
        "setup_relpath": (
            "skills/sigrity_simulation/scripts/setup_sigrity_mcp.py"
        ),
        "setup_command": (
            "python3"
            " ${PLUGIN_ROOT}/skills/sigrity_simulation/scripts/"
            "setup_sigrity_mcp.py --check --json"
        ),
    },
    {
        "name": "ads-simulation",
        "skill_name": "ads-simulation",
        "skill_dir": "skills/ads_simulation",
        "tool_count": 30,
        "tools": [
            "search_ads_api",
            "get_ads_api_detail",
            "recommend_control_path",
            "describe_environment",
            "check_license",
            "list_jobs",
            "get_job_status",
            "get_job_result",
            "cancel_job",
            "fetch_job_files",
            "parse_result",
            "list_apps",
            "launch_app",
            "run_app_script",
            "capture_app_window",
            "close_app",
            "vendor_mcp_list_tools",
            "vendor_mcp_call",
            "run_circuit_netlist",
            "run_momentum_batch",
            "parse_dataset",
            "touchstone_audit",
            "linecalc_compute",
            "spice_model_generate",
            "ads_search_docs",
            "ads_workspace_summary",
            "ads_execute_python",
            "xxpro_inspect_project",
            "xxpro_configure_analysis",
            "xxpro_run_analysis",
        ],
        "launcher_relpath": (
            "skills/ads_simulation/scripts/mcp/launch_ads_simulation_mcp.py"
        ),
        "setup_relpath": "skills/ads_simulation/scripts/setup_ads_mcp.py",
        "setup_command": (
            "python3"
            " ${PLUGIN_ROOT}/skills/ads_simulation/scripts/"
            "setup_ads_mcp.py --check --json"
        ),
    },
    {
        "name": "cst-simulation",
        "skill_name": "cst-simulation",
        "skill_dir": "skills/cst_simulation",
        "tool_count": 30,
        "tools": [
            "search_cst_api",
            "get_cst_api_detail",
            "recommend_control_path",
            "describe_environment",
            "check_license",
            "list_jobs",
            "get_job_status",
            "get_job_result",
            "cancel_job",
            "fetch_job_files",
            "parse_result",
            "list_apps",
            "launch_app",
            "run_app_script",
            "capture_app_window",
            "close_app",
            "open_project",
            "project_info",
            "add_history_vba",
            "set_parameters",
            "run_solver",
            "export_touchstone",
            "read_results",
            "build_pcb_layout",
            "capture_view",
            "archive_inspect",
            "idem_fit",
            "idem_passivity",
            "idem_export_cir",
            "idem_check_accuracy",
        ],
        "launcher_relpath": (
            "skills/cst_simulation/scripts/mcp/launch_cst_simulation_mcp.py"
        ),
        "setup_relpath": "skills/cst_simulation/scripts/setup_cst_mcp.py",
        "setup_command": (
            "python3"
            " ${PLUGIN_ROOT}/skills/cst_simulation/scripts/"
            "setup_cst_mcp.py --check --json"
        ),
    },
    {
        "name": "em-tool-router",
        "skill_name": "em-tool-router",
        "skill_dir": "skills/em_tool_router",
        "tool_count": 7,
        "tools": [
            "search_eda_api",
            "get_eda_api_detail",
            "recommend_tool",
            "list_cross_tool_pipelines",
            "get_pipeline",
            "describe_eda_hosts",
            "list_mcp_servers",
        ],
        "launcher_relpath": (
            "skills/em_tool_router/scripts/mcp/launch_em_tool_router_mcp.py"
        ),
        "setup_relpath": (
            "skills/em_tool_router/scripts/setup_em_tool_router_mcp.py"
        ),
        "setup_command": (
            "python3"
            " ${PLUGIN_ROOT}/skills/em_tool_router/scripts/"
            "setup_em_tool_router_mcp.py --check --json"
        ),
    },
)


MCP_DEFAULT_LIMIT = 8
MCP_MAX_LIMIT = 50
DETAIL_DEFAULT_MAX_MEMBERS = 200

_VENDOR_SKILL_DIRS: Mapping[str, str] = {
    "aedt": "ansys_simulation",
    "pyedb": "ansys_simulation",
    "sigrity": "sigrity_simulation",
    "ads": "ads_simulation",
    "cst": "cst_simulation",
    "snps": "em_tool_router",
}

# Unified-catalog column index of each vendor-dependent filter field.
_VENDOR_FIELD_COLUMNS: dict[str, int] = {"layer": 4, "solver": 5, "verified": 6}


class LookupValidationError(RuntimeError):
  """Structured validation or lookup failure in `RouterDataService`."""

  def __init__(self, code: str, message: str) -> None:
    """Initializes the error with a machine-readable `code` and `message`."""
    super().__init__(message)
    self.code = code
    self.message = message


def _skill_root_dir() -> pathlib.Path:
  """Resolves `skills/em_tool_router` relative to this module."""
  here = pathlib.Path(os.path.abspath(__file__)).parent
  cand = here.parent.parent
  if (cand / "references").is_dir():
    return cand
  return cand


def default_routing_matrix_path() -> pathlib.Path:
  """Returns the path to `em_tool_router/references/routing_matrix.json`."""
  return _skill_root_dir() / "references" / "routing_matrix.json"


def default_pipelines_path() -> pathlib.Path:
  """Returns the path to `em_tool_router/references/cross_tool_pipelines.json`."""
  return _skill_root_dir() / "references" / "cross_tool_pipelines.json"


def default_unified_catalog_path() -> pathlib.Path:
  """Returns the path to `em_tool_router/scripts/eda_api_catalog.json.gz`."""
  return _skill_root_dir() / "scripts" / "eda_api_catalog.json.gz"


def default_plugin_mcp_config_path() -> pathlib.Path:
  """Returns the path to `em_tool_control/mcp_config.json`."""
  return _skill_root_dir().parent.parent / "mcp_config.json"


def _load_query_eda_api_module() -> Any:
  """Lazily imports `em_tool_router/scripts/query_eda_api.py`."""
  qpath = _skill_root_dir() / "scripts" / "query_eda_api.py"
  if not qpath.is_file():
    raise LookupValidationError(
        "CATALOG_ENGINE_MISSING",
        f"Cannot find query_eda_api.py at {qpath}.",
    )
  cache_name = f"_em_tool_router_query_eda_api_{abs(hash(str(qpath)))}"
  existing = sys.modules.get(cache_name)
  if existing is not None:
    return existing
  spec = importlib.util.spec_from_file_location(cache_name, str(qpath))
  if spec is None or spec.loader is None:
    raise LookupValidationError(
        "CATALOG_ENGINE_LOAD_ERROR",
        f"Unable to load module spec for {qpath}.",
    )
  mod = importlib.util.module_from_spec(spec)
  sys.modules[cache_name] = mod
  spec.loader.exec_module(mod)
  return mod


def _tokenize_task(text: str) -> list[str]:
  """Extracts normalized lowercase tokens from a free-form task description."""
  raw_tokens = re.findall(r"[a-z0-9_+.-]+", text.lower())
  tokens: list[str] = []
  for tok in raw_tokens:
    cleaned = tok.strip(".-")
    if cleaned and cleaned not in _STOPWORDS:
      tokens.append(cleaned)
    if tok.startswith(".") and len(tok) >= 3:
      tokens.append(tok)
  return tokens


def _extract_extensions(text: str) -> set[str]:
  """Extracts file-extension hints (e.g. `.brd`, `.spd`, `.s4p`) from `text`."""
  exts: set[str] = set()
  for match in re.finditer(r"(\.[a-z0-9]{2,8})\b", text.lower()):
    ext = match.group(1)
    if re.fullmatch(r"\.s\d+p", ext):
      exts.add(".snp")
    exts.add(ext)
  if "odb++" in text.lower():
    exts.add(".odb")
  if "ipc-2581" in text.lower() or "ipc2581" in text.lower():
    exts.add(".ipc2581")
  return exts


class RouterDataService:
  """Read-only service over router catalogs, routing matrix, and pipelines."""

  def __init__(
      self,
      *,
      routing_matrix_path: pathlib.Path | None = None,
      pipelines_path: pathlib.Path | None = None,
      catalog_path: pathlib.Path | None = None,
      catalog_override: dict[str, Any] | None = None,
      mcp_config_path: pathlib.Path | None = None,
  ) -> None:
    """Initializes the service with optional file overrides for testing.

    Args:
      routing_matrix_path: Optional override path to `routing_matrix.json`;
        `None` uses the skill's default file.
      pipelines_path: Optional override path to `cross_tool_pipelines.json`;
        `None` uses the skill's default file.
      catalog_path: Optional override path to `eda_api_catalog.json.gz`; `None`
        uses `em_tool_router/scripts/eda_api_catalog.json.gz`.
      catalog_override: Optional in-memory catalog payload dictionary for
        hermetic unit tests; `None` loads from disk lazily on first search.
      mcp_config_path: Optional override path to `mcp_config.json`; `None` uses
        `em_tool_control/mcp_config.json`.
    """
    rm_path = routing_matrix_path or default_routing_matrix_path()
    pl_path = pipelines_path or default_pipelines_path()
    self._routing_data: dict[str, Any] = json.loads(
        rm_path.read_text(encoding="utf-8")
    )
    self._pipelines_data: dict[str, Any] = json.loads(
        pl_path.read_text(encoding="utf-8")
    )
    self._explicit_catalog_path: pathlib.Path | None = catalog_path
    self._catalog_path = catalog_path or default_unified_catalog_path()
    self._catalog_override = catalog_override
    self._mcp_config_path = mcp_config_path or default_plugin_mcp_config_path()
    self._field_profile: dict[str, dict[str, set[str]]] | None = None

    self._valid_domains: set[str] = set(
        self._routing_data.get("valid_domains", ())
    )
    self._routes: list[dict[str, Any]] = list(
        self._routing_data.get("routes", ())
    )
    self._pipelines: list[dict[str, Any]] = list(
        self._pipelines_data.get("pipelines", ())
    )

  # -------------------------------------------------------------------------
  # 1. Unified EDA API Search (`search_eda_api`)
  # -------------------------------------------------------------------------
  def search_eda_api(
      self,
      query: str = "",
      *,
      vendor: str | None = None,
      layer: str | None = None,
      solver: str | None = None,
      verified: str | None = None,
      module: str | None = None,
      limit: int = MCP_DEFAULT_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches the unified multi-vendor EDA API catalog (`eda_api_catalog.json.gz`).

    Filter values are validated and alias-resolved by `query_eda_api.py`. On
    top of that, a `vendor` filter is checked against the fields that vendor
    actually populates whenever the search returns 0 hits: an incompatible
    `layer`/`solver`/`verified`
    value raises `INVALID_ARGUMENT` listing that vendor's valid values, and a
    filter on a field the vendor leaves empty (for example `verified` on
    Ansys rows) is dropped with an explicit `warnings[]` entry instead of
    silently returning 0 hits.

    Args:
      query: Free-text, identifier, or regex query; may be empty when at least
        one filter is set (filter browsing).
      vendor: Optional vendor or skill alias (`ansys`, `aedt`, `pyedb`,
        `sigrity`, `ads`, `cst`, `allegro`, `snps`, `ansys-simulation`, ...).
      layer: Optional API layer (canonical value or engine alias).
      solver: Optional solver/product (canonical value or engine alias).
      verified: Optional verification tier (`live-verified`, `doc-only`, `NOT
        verified`, or an alias such as `live`).
      module: Optional case-insensitive module substring.
      limit: Maximum number of rows to return (`1..50`).
      include_stats: When true, also returns `counts_by_vendor`.

    Returns:
      Compact response with canonical `matches`, normalized `filters`,
      `count`, `match_count`, `catalog_source`, and `warnings`.

    Raises:
      LookupValidationError: On empty queries, invalid limits, or invalid or
        vendor-incompatible filter values.
    """
    if isinstance(limit, bool):
      limit = int(limit)
    try:
      lim = int(limit)
    except (TypeError, ValueError) as exc:
      raise LookupValidationError(
          "INVALID_ARGUMENT",
          f"`limit` must be an integer between 1 and {MCP_MAX_LIMIT}.",
      ) from exc
    if lim < 1 or lim > MCP_MAX_LIMIT:
      raise LookupValidationError(
          "INVALID_ARGUMENT",
          f"`limit` must be between 1 and {MCP_MAX_LIMIT} (got {lim}).",
      )

    q_clean = (query or "").strip()
    v_raw = (vendor or "").strip().lower()
    if v_raw == "all":
      v_raw = ""
    v_norm = _VENDOR_ALIASES.get(v_raw, v_raw)
    fields: dict[str, str] = {
        "layer": (layer or "").strip(),
        "solver": (solver or "").strip(),
        "verified": (verified or "").strip(),
    }
    m_clean = (module or "").strip()

    if not q_clean and not v_norm and not m_clean and not any(fields.values()):
      raise LookupValidationError(
          "EMPTY_QUERY",
          "Provide a non-empty `query` or at least one filter (`vendor`,"
          " `layer`, `solver`, `verified`, `module`).",
      )

    qmod = _load_query_eda_api_module()
    raw_res = self._run_catalog_search(
        qmod, q_clean, v_norm, fields, m_clean, lim
    )
    warnings: list[str] = (
        list(raw_res.get("warnings") or ())
        if isinstance(raw_res, Mapping) and raw_res.get("ok")
        else []
    )

    catalog_unbundled = (
        isinstance(raw_res, Mapping) and raw_res.get("catalog_bundled") is False
    )
    if (
        isinstance(raw_res, Mapping)
        and raw_res.get("ok")
        and not catalog_unbundled
        and v_norm
        and any(fields.values())
        and not raw_res.get("matches")
    ):
      # Only a 0-hit result can come from a filter the vendor never uses, so
      # the per-vendor field profile is built lazily on that path alone.
      dropped = self._check_vendor_field_compat(
          qmod, v_norm, raw_res, fields, warnings
      )
      if dropped:
        for field_name in dropped:
          fields[field_name] = ""
        raw_res = self._run_catalog_search(
            qmod, q_clean, v_norm, fields, m_clean, lim
        )
    elif (
        isinstance(raw_res, Mapping)
        and raw_res.get("ok")
        and not catalog_unbundled
        and not v_norm
        and fields["verified"]
        and not any("verified" in w for w in warnings)
    ):
      warnings.append(
          "verified filter excludes all aedt, pyedb, allegro, and snps rows"
          " because those vendors carry no verification tier; drop `verified`"
          " to include them."
      )

    if not isinstance(raw_res, Mapping) or not raw_res.get("ok"):
      err_obj = raw_res.get("error", {}) if isinstance(raw_res, Mapping) else {}
      code = str(err_obj.get("code") or "INVALID_ARGUMENT")
      msg = str(err_obj.get("message") or "Catalog search failed.")
      if code == "INVALID_ARGUMENT" and v_norm:
        msg = self._vendor_scoped_filter_error(qmod, v_norm, fields, msg)
      raise LookupValidationError(code, msg)

    matches: list[dict[str, Any]] = []
    for raw_m in raw_res.get("matches") or ():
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
    conf = str(raw_res.get("confidence") or ("high" if matches else "low"))
    no_conf = bool(raw_res.get("no_confident_match", False))
    out: dict[str, Any] = {
        "query": q_clean,
        "filters": {
            "vendor": raw_res.get("vendor") or None,
            "layer": raw_res.get("layer") or None,
            "solver": raw_res.get("solver") or None,
            "verified": raw_res.get("verified") or None,
            "module": raw_res.get("module") or None,
        },
        "count": len(matches),
        "match_count": int(raw_res.get("match_count", len(matches))),
        "total_catalog_entries": int(raw_res.get("total_catalog_entries", 0)),
        "catalog_source": (
            "catalog_override"
            if self._catalog_override is not None
            else self._catalog_path.name
        ),
        "confidence": conf,
        "no_confident_match": no_conf,
        "matches": matches,
        "warnings": warnings,
    }
    if catalog_unbundled:
      out["catalog_bundled"] = False
      if "note" in raw_res:
        out["note"] = str(raw_res["note"])
    if no_conf or conf == "low":
      sugg = list(raw_res.get("suggestions") or ())
      if sugg:
        out["suggestions"] = sugg
    if include_stats:
      out["counts_by_vendor"] = dict(raw_res.get("counts_by_vendor") or {})
    return out

  def get_eda_api_detail(
      self,
      ids: list[str] | str,
      *,
      max_members: int = DETAIL_DEFAULT_MAX_MEMBERS,
      refs_dir: pathlib.Path | None = None,
  ) -> dict[str, Any]:
    """Hydrates full untruncated records, cards, and families for 1..20 IDs.

    Args:
      ids: Single ID string or list of 1..20 `row_id`, `card_id`, or `family_id`
        values returned by `search_eda_api`.
      max_members: Maximum number of `family_members` per item (`1..500`,
        default `200`).
      refs_dir: Optional override `references/` directory for tests; when
        `None`, resolves each vendor's skill `references/` directory when
        present.

    Returns:
      Dictionary with `items`, `count`, `not_found_ids`, `max_members`, and
      `catalog_source`.

    Raises:
      LookupValidationError: On invalid `ids`, invalid `max_members`, or missing
        catalog files.
    """
    qmod = _load_query_eda_api_module()
    kwargs: dict[str, Any] = {
        "max_members": max_members,
        "refs_dir": refs_dir,
    }
    if self._catalog_override is not None:
      kwargs["catalog"] = self._catalog_override
    else:
      kwargs["catalog_path"] = self._explicit_catalog_path
    raw_res = qmod.get_api_detail(ids, **kwargs)
    if not isinstance(raw_res, Mapping) or not raw_res.get("ok"):
      err_obj = raw_res.get("error", {}) if isinstance(raw_res, Mapping) else {}
      raise LookupValidationError(
          str(err_obj.get("code") or "INVALID_ARGUMENT"),
          str(err_obj.get("message") or "API detail lookup failed."),
      )

    items = [dict(item) for item in raw_res.get("items") or ()]
    if refs_dir is None:
      skills_root = _skill_root_dir().parent
      match_fn = getattr(qmod, "match_reference_files", None)
      if callable(match_fn):
        for item in items:
          skill_name = _VENDOR_SKILL_DIRS.get(str(item.get("vendor") or ""))
          if not skill_name:
            continue
          cand_refs = skills_root / skill_name / "references"
          if cand_refs.is_dir():
            item["reference_files"] = match_fn(
                cand_refs, str(item.get("signature") or "")
            )
    out: dict[str, Any] = {
        "items": items,
        "count": len(items),
        "not_found_ids": list(raw_res.get("not_found_ids") or ()),
        "max_members": int(raw_res.get("max_members", max_members)),
        "catalog_source": (
            "catalog_override"
            if self._catalog_override is not None
            else self._catalog_path.name
        ),
    }
    if raw_res.get("catalog_bundled") is False:
      out["catalog_bundled"] = False
      if "note" in raw_res:
        out["note"] = str(raw_res["note"])
    return out

  def _run_catalog_search(
      self,
      qmod: Any,
      q_clean: str,
      v_norm: str,
      fields: Mapping[str, str],
      m_clean: str,
      lim: int,
  ) -> Any:
    """Runs `query_eda_api.search_catalog` against the configured catalog."""
    kwargs: dict[str, Any] = {
        "vendor": v_norm,
        "layer": fields["layer"],
        "solver": fields["solver"],
        "verified": fields["verified"],
        "module": m_clean,
        "limit": lim,
    }
    if self._catalog_override is not None:
      kwargs["catalog"] = self._catalog_override
    else:
      kwargs["catalog_path"] = self._explicit_catalog_path
    return qmod.search_catalog(q_clean, **kwargs)

  def _vendor_field_profile(self, qmod: Any) -> dict[str, dict[str, set[str]]]:
    """Returns `{vendor: {field: populated values}}` for the active catalog."""
    if self._field_profile is not None:
      return self._field_profile
    if self._catalog_override is not None:
      data: Mapping[str, Any] = self._catalog_override
    else:
      data = qmod.load_catalog(self._explicit_catalog_path)
    profile: dict[str, dict[str, set[str]]] = {}
    for row in data.get("entries", ()):
      if not row:
        continue
      vendor_prof = profile.setdefault(
          str(row[0]), {name: set() for name in _VENDOR_FIELD_COLUMNS}
      )
      for name, col in _VENDOR_FIELD_COLUMNS.items():
        if len(row) > col and row[col]:
          vendor_prof[name].add(str(row[col]))
    self._field_profile = profile
    return profile

  def _populated_values(
      self, qmod: Any, v_norm: str, field_name: str
  ) -> set[str]:
    """Returns the populated `field_name` values for `v_norm` (Ansys = both)."""
    profile = self._vendor_field_profile(qmod)
    vendors = sorted(qmod.ANSYS_VENDORS) if v_norm == "ansys" else [v_norm]
    values: set[str] = set()
    for v in vendors:
      values |= profile.get(v, {}).get(field_name, set())
    return values

  def _check_vendor_field_compat(
      self,
      qmod: Any,
      v_norm: str,
      raw_res: Mapping[str, Any],
      requested: Mapping[str, str],
      warnings: list[str],
  ) -> list[str]:
    """Validates engine-normalized filters against `v_norm`'s populated fields.

    Args:
      qmod: Loaded `query_eda_api` module.
      v_norm: Normalized vendor filter.
      raw_res: Successful engine response carrying normalized filter values.
      requested: Filter values as passed by the caller (before aliasing).
      warnings: Output list receiving one warning per dropped filter.

    Returns:
      Names of filters on fields that `v_norm` never populates; the caller
      re-runs the search without them.

    Raises:
      LookupValidationError: When a filter value is not used by `v_norm` even
        though `v_norm` populates that field.
    """
    dropped: list[str] = []
    for field_name in _VENDOR_FIELD_COLUMNS:
      value = str(raw_res.get(field_name) or "")
      if not value:
        continue
      populated = self._populated_values(qmod, v_norm, field_name)
      if not populated:
        dropped.append(field_name)
        warnings.append(
            f"{field_name} filter ignored: {v_norm} rows have no"
            f" `{field_name}` value, so filtering on"
            f" {requested.get(field_name) or value!r} would return"
            " 0 hits; results are filtered by the remaining arguments only."
        )
      elif value not in populated:
        raise LookupValidationError(
            "INVALID_ARGUMENT",
            f"{field_name} {requested.get(field_name) or value!r} does not"
            f" apply to vendor {v_norm!r};"
            f" valid {field_name} values for {v_norm}:"
            f" {', '.join(sorted(populated))}.",
        )
    return dropped

  def _vendor_scoped_filter_error(
      self,
      qmod: Any,
      v_norm: str,
      fields: Mapping[str, str],
      message: str,
  ) -> str:
    """Narrows an engine `Unknown layer/solver` message to `v_norm`'s values."""
    for field_name in ("layer", "solver"):
      if not message.startswith(f"Unknown {field_name} "):
        continue
      try:
        populated = self._populated_values(qmod, v_norm, field_name)
      except (OSError, ValueError):
        return message
      if not populated:
        return (
            f"Unknown {field_name} {fields[field_name]!r}; vendor"
            f" {v_norm!r} rows have no `{field_name}` value, so omit the"
            f" `{field_name}` filter."
        )
      return (
          f"Unknown {field_name} {fields[field_name]!r} for vendor"
          f" {v_norm!r}; choose from: {', '.join(sorted(populated))}."
      )
    return message

  # -------------------------------------------------------------------------
  # 2. Physics/Task Tool Routing (`recommend_tool`)
  # -------------------------------------------------------------------------
  def recommend_tool(
      self,
      task: str,
      *,
      domain: str | None = None,
      vendor: str | None = None,
      os_family: str | None = None,
      input_format: str | None = None,
      limit: int = 3,
  ) -> dict[str, Any]:
    """Ranks EDA skills, MCP servers, and tools for a given `task`."""
    t_clean = (task or "").strip()
    if not t_clean:
      raise LookupValidationError(
          "EMPTY_TASK",
          "Provide a non-empty `task` description to `recommend_tool`.",
      )
    try:
      lim = int(limit)
    except (TypeError, ValueError) as exc:
      raise LookupValidationError(
          "INVALID_ARGUMENT", "`limit` must be an integer between 1 and 20."
      ) from exc
    if lim < 1 or lim > 20:
      raise LookupValidationError(
          "INVALID_ARGUMENT", "`limit` must be between 1 and 20."
      )

    norm_domain = self._normalize_domain(domain)
    norm_vendor = self._normalize_vendor_pref(vendor)
    norm_os = self._normalize_os_family(os_family)
    fmt_clean = (input_format or "").strip().lower()
    if fmt_clean and not fmt_clean.startswith("."):
      if fmt_clean in ("odb++", "odb"):
        fmt_clean = ".odb"
      elif fmt_clean in ("ipc-2581", "ipc2581"):
        fmt_clean = ".ipc2581"
      else:
        fmt_clean = f".{fmt_clean}"
    if re.fullmatch(r"\.s\d+p", fmt_clean):
      fmt_clean = ".snp"

    task_low = t_clean.lower()
    task_norm_spaces = re.sub(r"[\s/_-]+", " ", task_low)
    task_tokens = _tokenize_task(t_clean)
    task_exts = _extract_extensions(t_clean)
    if fmt_clean:
      task_exts.add(fmt_clean)

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, route in enumerate(self._routes):
      score = self._score_route(
          route,
          task_low=task_low,
          task_norm_spaces=task_norm_spaces,
          task_tokens=task_tokens,
          task_exts=task_exts,
          norm_domain=norm_domain,
          norm_vendor=norm_vendor,
          norm_os=norm_os,
      )
      if score > 0.0:
        scored.append((score, -idx, route))

    if not scored:
      # Fallback if no keywords matched: filter by domain/vendor if provided.
      for idx, route in enumerate(self._routes):
        if norm_domain and route["domain"] != norm_domain:
          continue
        if norm_vendor and route["vendor_tag"] != norm_vendor:
          continue
        scored.append((1.0, -idx, route))
      if not scored and self._routes:
        scored.append((1.0, 0, self._routes[0]))

    scored.sort(reverse=True)
    recommendations: list[dict[str, Any]] = []
    for raw_score, _, route in scored[:lim]:
      rec = self._format_route_recommendation(
          route, score=round(raw_score, 2), norm_vendor=norm_vendor
      )
      recommendations.append(rec)

    platform_warnings: list[str] = []
    if recommendations:
      top = recommendations[0]
      top_os = top.get("os_support", {})
      if norm_os == "linux" and not top_os.get("linux_native", True):
        warning_msg = (
            f"`{top['primary_skill']}` ({top['solver']}) requires a Windows"
            " host and is not native to Linux. Run on Windows or use one of the"
            " listed Linux-native `fallback_skills`."
        )
        platform_warnings.append(warning_msg)

    return {
        "task": t_clean,
        "filters": {
            "domain": norm_domain,
            "vendor": norm_vendor,
            "os_family": norm_os if norm_os != "any" else None,
            "input_format": fmt_clean or None,
        },
        "count": len(recommendations),
        "primary": recommendations[0] if recommendations else None,
        "recommendations": recommendations,
        "platform_warnings": platform_warnings,
    }

  def _normalize_domain(self, domain: str | None) -> str | None:
    """Validates and normalizes an optional `domain` filter."""
    if domain is None or not domain.strip():
      return None
    raw = domain.strip().lower().replace("-", "_").replace(" ", "_")
    if raw == "all":
      return None
    if raw in self._valid_domains:
      return raw
    mapped = _DOMAIN_ALIASES.get(raw)
    if mapped in self._valid_domains:
      return mapped
    raise LookupValidationError(
        "INVALID_ARGUMENT",
        f"Unknown domain {domain!r}; valid domains:"
        f" {sorted(self._valid_domains)}.",
    )

  def _normalize_vendor_pref(self, vendor: str | None) -> str | None:
    """Validates and normalizes an optional `vendor` preference."""
    if vendor is None or not vendor.strip():
      return None
    raw = vendor.strip().lower()
    if raw in ("all", "any", "auto"):
      return None
    valid_tags = {"ansys", "sigrity", "ads", "cst", "allegro"}
    if raw in valid_tags:
      return raw
    mapped = _VENDOR_ALIASES.get(raw)
    if mapped in ("aedt", "pyedb"):
      return "ansys"
    if mapped in valid_tags:
      return mapped
    raise LookupValidationError(
        "INVALID_ARGUMENT",
        f"Unknown vendor {vendor!r}; choose from: {sorted(valid_tags)}.",
    )

  def _normalize_os_family(self, os_family: str | None) -> str:
    """Validates and normalizes an optional `os_family` constraint."""
    if os_family is None or not os_family.strip():
      return "any"
    raw = os_family.strip().lower()
    mapped = _OS_FAMILY_ALIASES.get(raw)
    if mapped is None:
      raise LookupValidationError(
          "INVALID_ARGUMENT",
          f"Unknown os_family {os_family!r}; choose from: 'linux', 'windows',"
          " 'any'.",
      )
    return mapped

  def _score_route(
      self,
      route: Mapping[str, Any],
      *,
      task_low: str,
      task_norm_spaces: str,
      task_tokens: Sequence[str],
      task_exts: set[str],
      norm_domain: str | None,
      norm_vendor: str | None,
      norm_os: str,
  ) -> float:
    """Computes a physics/keyword/artifact match score for one route."""
    score = 0.0
    rid = str(route["route_id"]).lower()
    if rid == task_low:
      score += 45.0
    elif rid in task_low:
      score += 20.0

    if norm_domain:
      if route["domain"] == norm_domain:
        score += 18.0
      else:
        score -= 8.0

    for phrase in route.get("strong_phrases", ()):
      p_low = str(phrase).lower()
      p_norm = re.sub(r"[\s/_-]+", " ", p_low)
      if p_low in task_low or (len(p_norm) >= 4 and p_norm in task_norm_spaces):
        word_bonus = 4.0 * max(1, len(p_norm.split()))
        score += 10.0 + word_bonus

    kw_set = {str(k).lower() for k in route.get("keywords", ())}
    title_low = str(route.get("title", "")).lower()
    solver_low = str(route.get("solver", "")).lower()
    tool_names = {
        str(t).lower() for t in route.get("recommended_mcp_tools", ())
    }

    for tok in task_tokens:
      if tok in tool_names:
        score += 12.0
      if tok in kw_set:
        score += 4.5
      elif len(tok) >= 4 and any(
          kw.startswith(tok) or tok.startswith(kw)
          for kw in kw_set
          if len(kw) >= 4
      ):
        score += 2.5
      if len(tok) >= 3 and tok in solver_low:
        score += 3.5
      elif len(tok) >= 3 and tok in title_low:
        score += 2.0

    route_in_exts = {str(fmt).lower() for fmt in route.get("input_formats", ())}
    for ext in task_exts:
      if ext in route_in_exts:
        # Specific native formats (.aedb, .cst, .7zads, .wrk, .il, .scr, .ammx)
        # carry stronger vendor disambiguation than shared formats (.sNp, .brd).
        if ext in (
            ".aedb",
            ".aedt",
            ".cst",
            ".7zads",
            ".wrk",
            ".il",
            ".scr",
            ".ammx",
        ):
          score += 12.0
        else:
          score += 5.0

    # Explicit vendor mention in task text or `vendor` filter:
    explicit_vendors_in_text: set[str] = set()
    if any(
        w in task_low
        for w in (
            "ansys",
            "hfss",
            "siwave",
            "pyaedt",
            "pyedb",
            "q3d",
            "q2d",
            "maxwell",
            "icepak",
            "nexxim",
        )
    ):
      explicit_vendors_in_text.add("ansys")
    if any(
        w in task_low
        for w in (
            "sigrity",
            "powerdc",
            "powersi",
            "clarity",
            "optimizepi",
            "powertree",
            "celsius",
            "pspice",
            "xtractim",
            "extracta",
            "brd2spd",
        )
    ):
      explicit_vendors_in_text.add("sigrity")
    if any(
        w in task_low
        for w in (
            "keysight",
            "hpeesofsim",
            "momentum",
            "momengine",
            "linecalc",
            "channelsim",
            "rfpro",
            "sipro",
            "pipro",
        )
    ):
      explicit_vendors_in_text.add("ads")
    elif re.search(r"\bads\b", task_low):
      explicit_vendors_in_text.add("ads")
    if any(
        w in task_low
        for w in ("cst", "idem", "idemmp", "fest3d", "spark3d", "magus")
    ):
      explicit_vendors_in_text.add("cst")
    if any(
        w in task_low for w in ("allegro skill", "axldb", "axl", ".il", ".scr")
    ) or (
        "allegro" in task_low
        and any(
            w in task_low
            for w in (
                "draw",
                "edit",
                "create",
                "padstack",
                "cline",
                "shape",
                "void",
                "skill",
                "footprint",
                "reconstruct",
            )
        )
        and "extracta" not in task_low
        and "spd" not in task_low
    ):
      explicit_vendors_in_text.add("allegro")

    for v_mentioned in explicit_vendors_in_text:
      if route["vendor_tag"] == v_mentioned:
        score += 11.0

    if norm_vendor:
      if route["vendor_tag"] == norm_vendor:
        score += 22.0
      elif any(
          _VENDOR_ALIASES.get(fb["skill"], fb["skill"]) == norm_vendor
          for fb in route.get("fallback_skills", ())
      ):
        score += 8.0
      else:
        score -= 15.0

    if norm_os == "linux" and not route["os_support"].get("linux_native", True):
      # Keep CST routes discoverable with a warning when CST/IdEM/time-domain
      # is explicitly requested, while slightly favoring Linux-native peers on
      # generic ties.
      if "cst" not in explicit_vendors_in_text and norm_vendor != "cst":
        score -= 2.0

    return max(0.0, score)

  def _format_route_recommendation(
      self,
      route: Mapping[str, Any],
      *,
      score: float,
      norm_vendor: str | None,
  ) -> dict[str, Any]:
    """Formats one scored route entry into the public recommendation schema."""
    out = {
        "route_id": route["route_id"],
        "title": route["title"],
        "domain": route["domain"],
        "primary_skill": route["primary_skill"],
        "mcp_server": route["mcp_server"],
        "recommended_mcp_tools": list(route["recommended_mcp_tools"]),
        "solver": route["solver"],
        "input_formats": list(route["input_formats"]),
        "output_formats": list(route["output_formats"]),
        "os_support": dict(route["os_support"]),
        "fallback_skills": [dict(fb) for fb in route["fallback_skills"]],
        "rationale": route["rationale"],
        "handoff_notes": list(route["handoff_notes"]),
        "related_pipeline_ids": list(route["related_pipeline_ids"]),
        "score": score,
    }
    if norm_vendor and route["vendor_tag"] != norm_vendor:
      for fb in route["fallback_skills"]:
        if _VENDOR_ALIASES.get(fb["skill"], fb["skill"]) == norm_vendor:
          out["vendor_override_note"] = (
              f"Requested vendor `{norm_vendor}` maps to `{fb['skill']}`"
              f" ({fb['solver']}): {fb['when_to_prefer']}"
          )
          break
    return out

  # -------------------------------------------------------------------------
  # 3. Cross-Tool Pipelines (`list_cross_tool_pipelines`, `get_pipeline`)
  # -------------------------------------------------------------------------
  def list_cross_tool_pipelines(
      self,
      *,
      domain: str | None = None,
      skill: str | None = None,
  ) -> dict[str, Any]:
    """Lists registered cross-tool handoff pipelines with optional filters."""
    norm_dom: str | None = None
    if domain is not None and domain.strip():
      raw_dom = domain.strip().lower().replace("-", "_")
      if raw_dom != "all":
        dom_map = {
            "pdn": "pdn",
            "pi": "pdn",
            "macromodel": "pdn",
            "hsio": "hsio",
            "si": "hsio",
            "serdes": "hsio",
            "channel": "hsio",
            "pcb": "pcb",
            "ecad": "pcb",
            "layout": "pcb",
            "dcir": "dcir",
            "dc": "dcir",
            "ir": "dcir",
            "irdrop": "dcir",
        }
        norm_dom = dom_map.get(raw_dom)
        if norm_dom is None:
          raise LookupValidationError(
              "INVALID_ARGUMENT",
              f"Unknown pipeline domain {domain!r}; choose from: 'pdn',"
              " 'hsio', 'pcb', 'dcir'.",
          )

    norm_skill: str | None = None
    if skill is not None and skill.strip():
      raw_sk = skill.strip().lower()
      if raw_sk != "all":
        norm_skill = _SKILL_FILTER_ALIASES.get(raw_sk)
        if norm_skill is None:
          raise LookupValidationError(
              "INVALID_ARGUMENT",
              f"Unknown skill {skill!r}; choose from:"
              f" {sorted(set(_SKILL_FILTER_ALIASES.values()))}.",
          )

    items: list[dict[str, Any]] = []
    for pl in self._pipelines:
      if norm_dom and pl["domain"] != norm_dom:
        continue
      if norm_skill and norm_skill not in pl.get("skills_involved", ()):
        continue
      items.append({
          "pipeline_id": pl["pipeline_id"],
          "aliases": list(pl.get("aliases", ())),
          "title": pl["title"],
          "domain": pl["domain"],
          "summary": pl["summary"],
          "skills_involved": list(pl["skills_involved"]),
          "mcp_servers_involved": list(pl["mcp_servers_involved"]),
          "handoff_formats": list(pl["handoff_formats"]),
          "step_count": len(pl["steps"]),
      })

    return {
        "filters": {"domain": norm_dom, "skill": norm_skill},
        "count": len(items),
        "pipelines": items,
    }

  def get_pipeline(self, pipeline_id: str) -> dict[str, Any]:
    """Returns full step-by-step handoff specification for `pipeline_id`."""
    pid_clean = (pipeline_id or "").strip().lower().replace("-", "_")
    if not pid_clean:
      raise LookupValidationError(
          "EMPTY_PIPELINE_ID",
          "Provide a non-empty `pipeline_id` to `get_pipeline`.",
      )
    for pl in self._pipelines:
      canonical = str(pl["pipeline_id"]).lower()
      aliases = {str(a).lower() for a in pl.get("aliases", ())}
      if pid_clean == canonical or pid_clean in aliases:
        return {"pipeline_id": pl["pipeline_id"], "pipeline": dict(pl)}

    valid_ids = [str(p["pipeline_id"]) for p in self._pipelines]
    raise LookupValidationError(
        "NOT_FOUND",
        f"Unknown pipeline_id {pipeline_id!r}; available pipelines:"
        f" {valid_ids}.",
    )

  # -------------------------------------------------------------------------
  # 4. MCP Server Inventory (`list_mcp_servers`)
  # -------------------------------------------------------------------------
  def list_mcp_servers(
      self,
      *,
      include_router: bool = True,
      skill: str | None = None,
  ) -> dict[str, Any]:
    """Lists the 4 vendor simulation MCP servers (+ optional `em-tool-router`)."""
    norm_skill: str | None = None
    if skill is not None and skill.strip():
      raw_sk = skill.strip().lower()
      if raw_sk != "all":
        norm_skill = _SKILL_FILTER_ALIASES.get(raw_sk)
        if norm_skill is None or norm_skill == "cadence-allegro":
          raise LookupValidationError(
              "INVALID_ARGUMENT",
              f"Unknown MCP server/skill {skill!r}; choose from:"
              " 'ansys-simulation', 'sigrity-simulation', 'ads-simulation',"
              " 'cst-simulation', 'em-tool-router'.",
          )

    registered_names: set[str] = set()
    if self._mcp_config_path.is_file():
      try:
        cfg = json.loads(self._mcp_config_path.read_text(encoding="utf-8"))
        if isinstance(cfg, Mapping) and isinstance(
            cfg.get("mcpServers"), Mapping
        ):
          registered_names = {str(k) for k in cfg["mcpServers"]}
      except (OSError, ValueError):
        registered_names = set()

    servers_out: list[dict[str, Any]] = []
    for srv in CANONICAL_MCP_SERVERS:
      if (
          not include_router
          and srv["name"] == "em-tool-router"
          and not norm_skill
      ):
        continue
      if norm_skill and srv["skill_name"] != norm_skill:
        continue
      entry = dict(srv)
      entry["tools"] = list(srv["tools"])
      entry["registered_in_plugin_mcp_config"] = (
          srv["name"] in registered_names if registered_names else True
      )
      servers_out.append(entry)

    total_tools = sum(int(s["tool_count"]) for s in servers_out)
    return {
        "include_router": bool(include_router),
        "skill_filter": norm_skill,
        "count": len(servers_out),
        "total_tool_count": total_tools,
        "servers": servers_out,
    }
