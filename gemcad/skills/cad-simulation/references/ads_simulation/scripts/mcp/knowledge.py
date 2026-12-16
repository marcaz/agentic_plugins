"""API catalog search and task-to-control-path routing for Keysight ADS.

`search_api` delegates catalog loading, filter validation, alias handling, and
ranking to `scripts/query_ads_api.py` (backed by
`scripts/ads_api_catalog.json.gz`, or `references/*.md` when the catalog is
missing). Only when `query_ads_api.py` itself is absent does it fall back to a
small built-in seed catalog, and it then says so in `catalog_source` and
`warnings`. Also routes natural-language or canonical tasks to ranked MCP
control paths via `references/ads_control_paths.json`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib.util
import json
import os
import pathlib
import re
from typing import Any

DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 50

# Degraded-mode rows used only when `scripts/query_ads_api.py` is missing.
_SEED_API_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "keysight.ads.de.open_workspace",
        "symbol": "open_workspace",
        "layer": "ads_python_de",
        "solver": "de",
        "signature": "open_workspace(path: str | Path) -> Workspace",
        "verified": "live-verified",
        "summary": (
            "Opens an existing Keysight ADS workspace directory in bundled"
            " Python (`HPEESOF_DIR` must be set prior to import)."
        ),
    },
    {
        "name": "keysight.ads.de.create_workspace",
        "symbol": "create_workspace",
        "layer": "ads_python_de",
        "solver": "de",
        "signature": "create_workspace(path: str | Path) -> Workspace",
        "verified": "live-verified",
        "summary": "Creates and opens a new ADS workspace directory.",
    },
    {
        "name": "keysight.ads.de.db_uu.open_design",
        "symbol": "open_design",
        "layer": "ads_python_de",
        "solver": "de",
        "signature": (
            "open_design(lcv_name: str, mode: DesignMode = ...) -> Design"
        ),
        "verified": "live-verified",
        "summary": (
            "Opens a schematic or layout design (`lib:cell:view`) in user"
            " units."
        ),
    },
    {
        "name": "keysight.ads.dataset.open",
        "symbol": "open_dataset_for_reading",
        "layer": "ads_dataset",
        "solver": "dataset",
        "signature": "open(path: str | Path) -> Dataset",
        "verified": "live-verified",
        "summary": (
            "Opens an ADS `.ds` simulation dataset for reading variable blocks"
            " and converting sweeps to DataFrames."
        ),
    },
    {
        "name": "keysight.ads.dds.open_dds_file",
        "symbol": "open_dds_file",
        "layer": "ads_dds",
        "solver": "dds",
        "signature": "open_dds_file(path: str | Path) -> DDSFile",
        "verified": "live-verified",
        "summary": (
            "Opens or manipulates an ADS Data Display (`.dds`) document."
        ),
    },
    {
        "name": "keysight.ads.ael.call",
        "symbol": "ael.call",
        "layer": "ads_python_de",
        "solver": "de",
        "signature": "ael.call.<ael_func>(*args)",
        "verified": "live-verified",
        "summary": "Bridges Python calls directly into ADS AEL functions.",
    },
    {
        "name": "de_open_workspace",
        "symbol": "de_open_workspace",
        "layer": "ael",
        "solver": "de",
        "signature": 'de_open_workspace("workspace_path");',
        "verified": "live-verified",
        "summary": "AEL command to open an ADS workspace.",
    },
    {
        "name": "hpeesofsim",
        "symbol": "hpeesofsim",
        "layer": "cli",
        "solver": "circuit",
        "signature": "bin\\hpeesofsim.exe <netlist.ckt>",
        "verified": "live-verified",
        "summary": (
            "Headless ADS circuit simulator for S_Param, HB, Tran, AC, and DC"
            " netlists. Omit `-r` so `.ds` dataset output is written."
        ),
    },
    {
        "name": "adsMomWrapper",
        "symbol": "adsMomWrapper.bat",
        "layer": "cli",
        "solver": "momentum",
        "signature": (
            "bin\\adsMomWrapper.bat -O -3D --dsName=<name> --dsDir=<dir> proj"
            " proj"
        ),
        "verified": "live-verified",
        "summary": (
            "Verified Momentum 3D planar EM batch wrapper setting Tiburon DLL"
            " paths before invoking MomEngine."
        ),
    },
    {
        "name": "aglmutil",
        "symbol": "aglmutil.exe",
        "layer": "cli",
        "solver": "general",
        "signature": "..\\EEsof_License_Tools\\bin\\aglmutil.exe -h",
        "verified": "live-verified",
        "summary": (
            "Keysight Agile license utility; pass `-h` in batch (never `-v`,"
            " which blocks waiting for Enter on stdin)."
        ),
    },
    {
        "name": "lmutil lmstat",
        "symbol": "lmutil",
        "layer": "cli",
        "solver": "general",
        "signature": "lmutil.exe lmstat -c <license_source> -a",
        "verified": "live-verified",
        "summary": "Queries live FlexLM floating seat counts for ADS features.",
    },
    {
        "name": "S_Param",
        "symbol": "S_Param",
        "layer": "netlist",
        "solver": "circuit",
        "signature": "S_Param:SP1 Start=1 GHz Stop=10 GHz Step=0.1 GHz",
        "verified": "live-verified",
        "summary": "ADS `hpeesofsim` S-parameter frequency sweep controller.",
    },
    {
        "name": "HB",
        "symbol": "HB",
        "layer": "netlist",
        "solver": "circuit",
        "signature": "HB:HB1 Freq[1]=2.4 GHz Order[1]=5",
        "verified": "doc-verified",
        "summary": "ADS `hpeesofsim` Harmonic Balance nonlinear controller.",
    },
    {
        "name": "MSUB",
        "symbol": "MSUB",
        "layer": "netlist",
        "solver": "linecalc",
        "signature": (
            "model Sub1 MSUB H=0.2 mm Er=4.3 Mur=1 Cond=5.8e7 Hu=10 mm T=0.035"
            " mm TanD=0.02"
        ),
        "verified": "live-verified",
        "summary": (
            "Microstrip substrate definition for LineCalc and MLIN models."
        ),
    },
    {
        "name": "MLIN",
        "symbol": "MLIN",
        "layer": "netlist",
        "solver": "linecalc",
        "signature": 'MLIN:TL1 n1 n2 Subst="Sub1" W=0.35 mm L=10 mm',
        "verified": "live-verified",
        "summary": "Microstrip transmission line distributed element.",
    },
    {
        "name": "ads-mcp.search_docs",
        "symbol": "search_docs",
        "layer": "vendor_mcp",
        "solver": "de",
        "signature": (
            "vendor_mcp_call(server='ads-mcp', tool='search_docs',"
            " arguments={'query': ...})"
        ),
        "verified": "live-verified",
        "summary": (
            "Offline full-text search over bundled Keysight ADS documentation."
        ),
    },
    {
        "name": "keysight-xxpro-mcp.xxpro_list_analyses",
        "symbol": "xxpro_list_analyses",
        "layer": "vendor_mcp",
        "solver": "xxpro",
        "signature": (
            "vendor_mcp_call(server='keysight-xxpro-mcp',"
            " tool='xxpro_list_analyses', arguments={})"
        ),
        "verified": "live-verified",
        "summary": (
            "Lists SIPro/PIPro/RFPro analyses in an active XXPro session."
        ),
    },
    {
        "name": "keysight-tcd-mcp.list_skills",
        "symbol": "list_skills",
        "layer": "vendor_mcp",
        "solver": "tcd",
        "signature": (
            "vendor_mcp_call(server='keysight-tcd-mcp', tool='list_skills',"
            " arguments={})"
        ),
        "verified": "live-verified",
        "summary": (
            "Lists bundled electro-thermal automation skills on"
            " `keysight-tcd-mcp`."
        ),
    },
    {
        "name": "keysight.edatoolbox.ads",
        "symbol": "CircuitSimulator",
        "layer": "edatoolbox",
        "solver": "circuit",
        "signature": (
            "CircuitSimulator().run_netlist(netlist_str, output_dir=...)"
        ),
        "verified": "live-verified",
        "summary": "Keysight `edatoolbox` wrapper around `hpeesofsim`.",
    },
)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> list[str]:
  raw = text.lower().replace(".", " ").replace(":", " ").replace("-", "_")
  tokens = _TOKEN_RE.findall(raw)
  expanded: list[str] = list(tokens)
  for tok in tokens:
    if "_" in tok:
      expanded.extend(part for part in tok.split("_") if part)
  return expanded


class KnowledgeError(ValueError):
  """Structured catalog query or control-path routing error."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message

  def to_dict(self) -> dict[str, str]:
    return {"code": self.code, "message": self.message}


def _skill_root() -> pathlib.Path:
  candidate = pathlib.Path(os.path.abspath(__file__)).parents[2]
  if (candidate / "references").is_dir():
    return candidate
  return candidate


_ROW_KEYS: tuple[str, ...] = (
    "vendor",
    "module",
    "signature",
    "purpose",
    "layer",
    "solver",
    "verified",
)
_FILTER_KEYS: tuple[str, ...] = ("layer", "solver", "verified", "module")
_STATS_KEYS: tuple[str, ...] = (
    "counts_by_vendor",
    "counts_by_layer",
    "counts_by_solver",
    "counts_by_verified",
)


def _seed_row(seed: Mapping[str, Any]) -> dict[str, str]:
  return {
      "vendor": "keysight_ads",
      "module": str(seed.get("name", "")),
      "signature": str(seed.get("signature", "")),
      "purpose": str(seed.get("summary", "")),
      "layer": str(seed.get("layer", "")),
      "solver": str(seed.get("solver", "")),
      "verified": str(seed.get("verified", "")),
  }


class AdsKnowledgeIndex:
  """Keysight ADS API catalog search and control-path playbook router."""

  def __init__(
      self,
      *,
      skill_dir: pathlib.Path | None = None,
      control_paths_json: pathlib.Path | None = None,
  ) -> None:
    self._skill_dir = skill_dir or _skill_root()
    self._control_paths_path = control_paths_json or (
        self._skill_dir / "references" / "ads_control_paths.json"
    )
    self._query_mod: Any = None
    self._query_mod_checked = False
    self._control_doc: dict[str, Any] | None = None

  def _load_query_module(self) -> Any:
    """Imports `scripts/query_ads_api.py` once; returns None if it is absent."""
    if not self._query_mod_checked:
      self._query_mod_checked = True
      q_script = self._skill_dir / "scripts" / "query_ads_api.py"
      if q_script.is_file():
        spec = importlib.util.spec_from_file_location(
            "_ads_query_api_mod", str(q_script)
        )
        if spec and spec.loader:
          mod = importlib.util.module_from_spec(spec)
          spec.loader.exec_module(mod)
          self._query_mod = mod
    return self._query_mod

  def search_api(
      self,
      query: str = "",
      *,
      layer: str = "",
      solver: str = "",
      verified: str = "",
      module: str = "",
      limit: int = DEFAULT_SEARCH_LIMIT,
      include_stats: bool = False,
  ) -> dict[str, Any]:
    """Searches the Keysight ADS API catalog via `query_ads_api`.

    Args:
      query: Free text, identifier, or regex. May be empty when any filter is
        set, which browses the filtered rows sorted by module and signature.
      layer: Layer filter or alias (validated by `query_ads_api`).
      solver: Solver filter or alias (validated by `query_ads_api`).
      verified: Verification tier or alias (validated by `query_ads_api`).
      module: Case-insensitive substring of the row `module` column.
      limit: Maximum rows to return, `1..50`.
      include_stats: Adds the catalog-wide `counts_by_*` dicts.

    Returns:
      `query`, `filters`, `count`, `match_count`, `catalog_source`, `matches`,
      and `warnings` (plus `counts_by_*` when `include_stats` is true).

    Raises:
      KnowledgeError: On an empty request, an out-of-range `limit`, an invalid
        filter value, or an unreadable catalog.
    """
    q_clean = (query or "").strip()
    filters_in = {
        "layer": (layer or "").strip(),
        "solver": (solver or "").strip(),
        "verified": (verified or "").strip(),
        "module": (module or "").strip(),
    }
    if not q_clean and not any(filters_in.values()):
      raise KnowledgeError(
          "EMPTY_QUERY",
          "`query` is empty and no filter is set. Pass a query, or set"
          " `layer`, `solver`, `verified`, or `module` to browse.",
      )
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_SEARCH_LIMIT
    ):
      raise KnowledgeError(
          "INVALID_ARGUMENT",
          f"`limit` must be an integer in 1..{MAX_SEARCH_LIMIT} (got"
          f" {limit!r}).",
      )

    mod = self._load_query_module()
    if mod is None:
      return self._search_seed(q_clean, filters_in, limit)

    gz_path = self._skill_dir / "scripts" / "ads_api_catalog.json.gz"
    try:
      res = mod.search_ads_api(
          q_clean,
          catalog_path=gz_path if gz_path.is_file() else None,
          limit=limit,
          **filters_in,
      )
    except FileNotFoundError as exc:
      raise KnowledgeError("CATALOG_UNAVAILABLE", str(exc)) from exc
    if not res.get("ok"):
      err = res.get("error") or {}
      raise KnowledgeError(
          str(err.get("code") or "SEARCH_FAILED"),
          str(err.get("message") or "query_ads_api search failed."),
      )

    matches: list[dict[str, Any]] = []
    for m in res.get("matches", []):
      item: dict[str, Any] = {k: m.get(k, "") for k in _ROW_KEYS}
      purp = item.get("purpose")
      if isinstance(purp, str) and len(purp) > 64:
        item["purpose"] = purp[:61].rstrip() + "..."
      for extra_k in ("id", "kind"):
        if extra_k in m:
          item[extra_k] = m[extra_k]
      if "score" in m:
        item["score"] = round(float(m["score"]), 1)
      matches.append(item)
    warnings: list[str] = []
    match_count = int(res.get("match_count", len(matches)))
    if match_count == 0:
      hint = res.get("suggested_regex")
      if hint == q_clean:
        hint = None
      warnings.append(
          "0 matches: relax or drop filters, or retry with a broader query"
          + (f" such as the regex {hint!r}." if hint else ".")
      )
    conf = str(res.get("confidence") or ("high" if matches else "low"))
    no_conf = bool(res.get("no_confident_match", False))
    out: dict[str, Any] = {
        "query": q_clean,
        "filters": {k: res.get(k, filters_in[k]) for k in _FILTER_KEYS},
        "count": len(matches),
        "match_count": match_count,
        "catalog_source": (
            gz_path.name if gz_path.is_file() else "references_markdown"
        ),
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
        out[key] = dict(res.get(key) or {})
    return out

  def get_api_detail(
      self,
      ids: list[str] | str,
      *,
      max_members: int = 200,
  ) -> dict[str, Any]:
    """Hydrates full untruncated Keysight ADS catalog records via `query_ads_api`."""
    mod = self._load_query_module()
    if mod is None:
      raise KnowledgeError(
          "CATALOG_UNAVAILABLE",
          "scripts/query_ads_api.py is missing; API detail hydration requires"
          " the full skill tree.",
      )
    gz_path = self._skill_dir / "scripts" / "ads_api_catalog.json.gz"
    refs_dir = self._skill_dir / "references"
    try:
      res = mod.get_api_detail(
          ids,
          catalog_path=gz_path if gz_path.is_file() else None,
          refs_dir=refs_dir if refs_dir.is_dir() else None,
          max_members=max_members,
      )
    except FileNotFoundError as exc:
      raise KnowledgeError("CATALOG_UNAVAILABLE", str(exc)) from exc
    if not res.get("ok"):
      err = res.get("error") or {}
      raise KnowledgeError(
          str(err.get("code") or "DETAIL_FAILED"),
          str(err.get("message") or "query_ads_api detail lookup failed."),
      )
    out = dict(res)
    out["catalog_source"] = (
        gz_path.name if gz_path.is_file() else "references_markdown"
    )
    return out

  def _search_seed(
      self, q_clean: str, filters_in: Mapping[str, str], limit: int
  ) -> dict[str, Any]:
    """Token-overlap search over the seed rows (degraded mode only)."""
    q_tokens = set(_tokenize(q_clean))
    scored: list[tuple[int, dict[str, str]]] = []
    for seed in _SEED_API_CATALOG:
      row = _seed_row(seed)
      if any(
          val and val.lower() not in row[key].lower()
          for key, val in filters_in.items()
      ):
        continue
      blob = " ".join([*row.values(), str(seed.get("symbol", ""))])
      score = len(q_tokens & set(_tokenize(blob))) if q_tokens else 1
      if score > 0:
        scored.append((score, row))
    scored.sort(key=lambda pair: -pair[0])
    matches = [row for _, row in scored[:limit]]
    return {
        "query": q_clean,
        "filters": dict(filters_in),
        "count": len(matches),
        "match_count": len(scored),
        "catalog_source": "seed",
        "matches": matches,
        "warnings": [
            "scripts/query_ads_api.py is missing, so only the"
            f" {len(_SEED_API_CATALOG)}-row built-in seed catalog was"
            " searched; restore the full skill tree for complete results."
        ],
    }

  def _ensure_control_doc(self) -> dict[str, Any]:
    if self._control_doc is None:
      self._control_doc = json.loads(
          self._control_paths_path.read_text(encoding="utf-8")
      )
    return self._control_doc

  def recommend_control_path(
      self,
      task: str,
      *,
      solver: str = "",
      app: str = "",
      os_name: str = "",
      limit: int = 3,
  ) -> dict[str, Any]:
    """Ranks recommended ADS MCP control paths and runtime traps for `task`."""
    t_clean = (task or "").strip()
    if not t_clean:
      raise KnowledgeError("EMPTY_TASK", "`task` must be a non-empty string.")
    if int(limit) <= 0:
      raise KnowledgeError("INVALID_LIMIT", "`limit` must be >= 1.")

    doc = self._ensure_control_doc()
    tasks: Sequence[Mapping[str, Any]] = doc.get("tasks", [])
    q_tokens = set(_tokenize(f"{t_clean} {solver} {app}"))
    solver_low = solver.strip().lower()
    app_low = app.strip().lower()
    os_low = os_name.strip().lower()

    ranked: list[tuple[float, dict[str, Any]]] = []
    for item in tasks:
      blob = " ".join([
          str(item.get("task_id", "")),
          str(item.get("title", "")),
          str(item.get("category", "")),
          str(item.get("solver", "")),
          str(item.get("app", "")),
          " ".join(str(k) for k in item.get("keywords", [])),
      ])
      d_toks = set(_tokenize(blob))
      overlap = len(q_tokens & d_toks)
      score = float(overlap)
      if t_clean.lower() == str(item.get("task_id", "")).lower():
        score += 10.0
      elif t_clean.lower() in blob.lower():
        score += 4.0
      if solver_low and solver_low == str(item.get("solver", "")).lower():
        score += 5.0
      if app_low and app_low in str(item.get("app", "")).lower():
        score += 5.0
      ranked.append((score, dict(item)))

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    chosen = [
        {**entry, "score": round(sc, 3)}
        for sc, entry in ranked[: max(1, int(limit))]
    ]

    warnings: list[str] = []
    matched_products = {str(c.get("solver", "")).lower() for c in chosen} | (
        {solver_low} if solver_low else set()
    )
    for rule in doc.get("platform_rules", []):
      cond = rule.get("conditions", {})
      rule_oses = [str(x).lower() for x in cond.get("os", [])]
      rule_prods = [str(x).lower() for x in cond.get("products", [])]
      os_match = (not rule_oses) or (os_low and os_low in rule_oses)
      prod_match = (not rule_prods) or bool(matched_products & set(rule_prods))
      if os_match and prod_match:
        warnings.append(str(rule.get("warning", "")))

    return {
        "task": t_clean,
        "solver": solver or None,
        "app": app or None,
        "os": os_name or "windows",
        "count": len(chosen),
        "recommendations": chosen,
        "platform_warnings": warnings,
    }
