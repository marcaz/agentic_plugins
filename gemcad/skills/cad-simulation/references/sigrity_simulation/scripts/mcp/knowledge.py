"""Knowledge search and control-path router for `sigrity-simulation` MCP.

Wraps `scripts/query_sigrity_api.py` (with forward- and backward-compatibility
across catalog schemas 1.2 and 1.3 `verified` filtering) and ranks workflow
recommendations from `references/sigrity_control_paths.json` enriched with the
26-app metadata in `references/sigrity_apps.json`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import os as _os
import pathlib
import re
import sys
import types
from typing import Any

_USED_PACKAGE_IMPORTS = False
try:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

_WORD_RE = re.compile(r"[A-Za-z0-9_.+:\-]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_DELIM_TRANS = str.maketrans("._+:-", "     ")

_STOPWORDS: frozenset[str] = frozenset({
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "i",
    "in",
    "into",
    "is",
    "it",
    "my",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "use",
    "using",
    "via",
    "want",
    "with",
})

_VALID_OS: dict[str, str] = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "linux": "linux",
}

DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 50
_MATCH_KEYS: tuple[str, ...] = (
    "vendor",
    "module",
    "signature",
    "purpose",
    "layer",
    "solver",
    "verified",
)
_STATS_KEYS: tuple[str, ...] = (
    "counts_by_vendor",
    "counts_by_layer",
    "counts_by_solver",
    "counts_by_verified",
)

_CONTROL_PATHS_CACHE: dict[str, dict[str, Any]] = {}


def _load_query_module() -> Any:
  """Loads `scripts/query_sigrity_api.py` sharing its in-memory catalog cache."""
  mod_name = "_sigrity_sim_query_sigrity_api"
  cached = sys.modules.get(mod_name)
  if cached is not None:
    return cached

  script_path = (
      app_registry.resolve_skill_dir() / "scripts" / "query_sigrity_api.py"
  )
  if not script_path.is_file():
    raise FileNotFoundError(
        f"Cannot locate query_sigrity_api.py at {script_path}"
    )
  source_bytes = script_path.read_bytes()
  module = types.ModuleType(mod_name)
  module.__file__ = str(script_path)
  sys.modules[mod_name] = module
  exec(compile(source_bytes, str(script_path), "exec"), module.__dict__)  # pylint: disable=exec-used
  return module


def _tokenize(text: str) -> list[str]:
  """Splits snake_case, CamelCase, Tcl namespaces, and words into search tokens."""
  tokens: list[str] = []
  for raw in _WORD_RE.findall(text):
    low = raw.lower().strip("._+:-")
    if not low:
      continue
    if low not in _STOPWORDS and len(low) >= 2:
      tokens.append(low)
    for part in raw.translate(_DELIM_TRANS).split():
      p_low = part.lower()
      if len(p_low) >= 2 and p_low not in _STOPWORDS:
        tokens.append(p_low)
      if not part.islower() and not part.isdigit():
        for sub in _CAMEL_BOUNDARY_RE.split(part):
          s_low = sub.lower()
          if len(s_low) >= 2 and s_low not in _STOPWORDS:
            tokens.append(s_low)
  return tokens


def _load_indexed_control_paths(
    control_paths_file: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Loads and indexes `references/sigrity_control_paths.json` with BM25 weights."""
  if control_paths_file is not None:
    resolved = pathlib.Path(control_paths_file)
  else:
    resolved = (
        app_registry.resolve_skill_dir()
        / "references"
        / "sigrity_control_paths.json"
    )
  cache_key = str(resolved.resolve())
  cached = _CONTROL_PATHS_CACHE.get(cache_key)
  if cached is not None:
    return cached

  if not resolved.is_file():
    raise FileNotFoundError(
        f"Missing Sigrity control-path routing table at {resolved}"
    )

  raw = json.loads(resolved.read_text(encoding="utf-8"))
  tasks: list[dict[str, Any]] = list(raw.get("tasks", ()))
  doc_tf: list[dict[str, float]] = []
  doc_len: list[float] = []
  df: dict[str, int] = {}

  for task in tasks:
    tf: dict[str, float] = {}

    def _add(text_val: str, weight: float) -> None:
      for tok in _tokenize(text_val):
        tf[tok] = tf.get(tok, 0.0) + weight  # pylint: disable=cell-var-from-loop

    _add(str(task.get("task_id", "")), 3.2)
    _add(str(task.get("title", "")), 2.2)
    _add(str(task.get("solver", "")), 2.6)
    _add(str(task.get("app", "")), 2.6)
    _add(str(task.get("category", "")), 1.3)
    kws = task.get("keywords", ())
    if kws:
      _add(" ".join(str(k) for k in kws), 3.0)
    for path_item in task.get("paths", ()):
      _add(str(path_item.get("ref", "")), 2.5)
      _add(str(path_item.get("app", "")), 2.2)
      aqs = path_item.get("api_queries", ())
      if aqs:
        _add(" ".join(str(q) for q in aqs), 2.0)

    doc_tf.append(tf)
    doc_len.append(sum(tf.values()) or 1.0)
    for tok in tf:
      df[tok] = df.get(tok, 0) + 1

  n_docs = max(len(tasks), 1)
  avgdl = (sum(doc_len) / n_docs) if doc_len else 1.0
  idf = {
      tok: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
      for tok, freq in df.items()
  }
  bundle = {
      "data": raw,
      "tasks": tasks,
      "doc_tf": doc_tf,
      "doc_len": doc_len,
      "avgdl": avgdl,
      "idf": idf,
  }
  _CONTROL_PATHS_CACHE[cache_key] = bundle
  return bundle


def _search_error(code: str, message: str, **extra: Any) -> dict[str, Any]:
  return {"ok": False, "error": {"code": code, "message": message}, **extra}


def search_scope_summary() -> str:
  """Returns the layer and solver coverage derived from the query engine."""
  qmod = _load_query_module()
  return (
      f"{len(qmod.VALID_LAYERS)} layers ({', '.join(qmod.VALID_LAYERS)}) and"
      f" {len(qmod.VALID_SOLVERS)} solvers ({', '.join(qmod.VALID_SOLVERS)})"
  )


def search(
    query: str = "",
    layer: str = "",
    solver: str = "",
    module: str = "",
    verified: str = "",
    limit: int = DEFAULT_SEARCH_LIMIT,
    include_stats: bool = False,
    *,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | pathlib.Path | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Searches the Sigrity API catalog across every engine layer and solver.

  Filter validation and alias handling (including the `layer="python"`
  umbrella) are delegated to `query_sigrity_api.search_sigrity_api`.

  Args:
    query: Literal, regex, or natural-language query. May be empty when at least
      one filter is set (filter browsing).
    layer: Optional layer filter or alias.
    solver: Optional solver filter or alias.
    module: Optional case-insensitive module substring filter.
    verified: Optional verification filter (`live-verified`, `doc-only`, `NOT
      verified`, or an alias).
    limit: Maximum number of matches to return (1..50).
    include_stats: When true, adds the engine `counts_by_*` dicts.
    catalog: Optional in-memory catalog (tests).
    catalog_path: Optional catalog path override.
    refs_dir: Optional reference Markdown directory override.

  Returns:
    `{ok, query, filters, count, match_count, catalog_source, matches,
    warnings}` on success, or `{ok: False, error: {code, message}}`.
  """
  if not isinstance(query, str):
    return _search_error("INVALID_ARGUMENT", "query must be a string.")
  if (
      isinstance(limit, bool)
      or not isinstance(limit, int)
      or not 1 <= limit <= MAX_SEARCH_LIMIT
  ):
    return _search_error(
        "INVALID_ARGUMENT",
        f"limit must be an integer between 1 and {MAX_SEARCH_LIMIT} (got"
        f" {limit!r}).",
    )
  filters_in = {
      "layer": (layer or "").strip(),
      "solver": (solver or "").strip(),
      "module": (module or "").strip(),
      "verified": (verified or "").strip(),
  }
  q_str = query.strip()
  if not q_str and not any(filters_in.values()):
    return _search_error(
        "EMPTY_QUERY",
        "query is empty and no filter is set; pass a query or at least one of"
        " layer, solver, module, or verified to browse.",
    )

  qmod = _load_query_module()
  res = qmod.search_sigrity_api(
      q_str,
      layer=filters_in["layer"],
      solver=filters_in["solver"],
      module=filters_in["module"],
      verified=filters_in["verified"],
      limit=limit,
      catalog=catalog,
      catalog_path=catalog_path,
      refs_dir=refs_dir,
  )
  if not res.get("ok"):
    err = res.get("error")
    if not isinstance(err, Mapping):
      err = {"code": "SEARCH_ERROR", "message": str(err)}
    extra = {k: v for k, v in res.items() if k.startswith("valid_")}
    return _search_error(
        str(err.get("code", "SEARCH_ERROR")),
        str(err.get("message", "")),
        **extra,
    )

  layer_key = filters_in["layer"].lower().replace("-", "_").replace(" ", "_")
  umbrellas = getattr(qmod, "LAYER_UMBRELLAS", {})
  filters = {
      "layer": (
          layer_key
          if layer_key in umbrellas
          else str(res.get("layer", filters_in["layer"]) or "")
      ),
      "solver": str(res.get("solver", filters_in["solver"]) or ""),
      "module": filters_in["module"],
      "verified": str(res.get("verified", filters_in["verified"]) or ""),
  }
  matches: list[dict[str, Any]] = []
  for m in res.get("matches", ()):
    if not isinstance(m, Mapping):
      continue
    item = {k: m[k] for k in (*_MATCH_KEYS, "id", "kind") if k in m}
    purp = item.get("purpose")
    if isinstance(purp, str) and len(purp) > 64:
      item["purpose"] = purp[:61].rstrip() + "..."
    if "score" in m:
      item["score"] = round(float(m["score"]), 1)
    matches.append(item)
  warnings: list[str] = []
  if layer_key in umbrellas:
    warnings.append(
        f"layer filter {layer_key!r} is an umbrella over"
        f" {', '.join(sorted(umbrellas[layer_key]))}; pass one of them to"
        " narrow results."
    )
  match_count = int(res.get("match_count", len(matches)))
  if not matches and res.get("suggested_regex"):
    warnings.append(
        "0 matches; try a broader regex query such as"
        f" {res['suggested_regex']!r} or drop a filter."
    )
  if catalog is not None:
    source = "inline"
  else:
    source = pathlib.Path(catalog_path or qmod.default_catalog_path()).name
  conf = str(res.get("confidence") or ("high" if matches else "low"))
  no_conf = bool(res.get("no_confident_match", False))
  out: dict[str, Any] = {
      "ok": True,
      "query": q_str,
      "filters": filters,
      "count": len(matches),
      "match_count": match_count,
      "catalog_source": source,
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


def get_detail(
    ids: list[str] | str,
    max_members: int = 200,
    *,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | pathlib.Path | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated Sigrity catalog records, cards, and families."""
  qmod = _load_query_module()
  eff_refs = (
      refs_dir
      if refs_dir is not None
      else app_registry.resolve_skill_dir() / "references"
  )
  res = qmod.get_api_detail(
      ids,
      max_members=max_members,
      catalog=catalog,
      catalog_path=catalog_path,
      refs_dir=eff_refs,
  )
  if not res.get("ok"):
    err = res.get("error")
    if not isinstance(err, Mapping):
      err = {"code": "DETAIL_ERROR", "message": str(err)}
    return _search_error(
        str(err.get("code", "DETAIL_ERROR")), str(err.get("message", ""))
    )
  source = (
      "inline"
      if catalog is not None
      else pathlib.Path(catalog_path or qmod.default_catalog_path()).name
  )
  out = dict(res)
  out["catalog_source"] = source
  return out


def recommend(
    task: str,
    solver: str = "",
    app: str = "",
    os: str = "",  # pylint: disable=redefined-builtin
    *,
    control_paths_file: str | pathlib.Path | None = None,
    apps_json_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Recommends ranked Sigrity MCP tools, batch CLI flags, and solver traps."""
  if not isinstance(task, str) or not task.strip():
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "task must be a non-empty string.",
        },
    }

  os_clean = (os or "").strip().lower()
  if os_clean and os_clean not in _VALID_OS:
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": f"Unknown os {os!r}; choose from: windows, linux.",
        },
    }
  effective_os = _VALID_OS.get(os_clean, "windows")

  registry = app_registry.load_registry(apps_json_path)
  resolved_app: app_registry.AppSpec | None = None
  if app.strip():
    try:
      resolved_app = registry.resolve(app)
    except app_registry.AppRegistryError as exc:
      return {
          "ok": False,
          "error": {"code": exc.code, "message": exc.message},
      }

  qmod = _load_query_module()
  solver_norm = ""
  if solver.strip():
    s_key = re.sub(r"[\s\-]+", "_", solver.strip().lower())
    solver_norm = qmod.SOLVER_ALIASES.get(s_key, "")
    if not solver_norm:
      return {
          "ok": False,
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": (
                  f"Unknown solver {solver!r}; choose from:"
                  f" {', '.join(qmod.VALID_SOLVERS)}."
              ),
          },
      }

  bundle = _load_indexed_control_paths(control_paths_file)
  tasks: Sequence[dict[str, Any]] = bundle["tasks"]
  doc_tf: Sequence[dict[str, float]] = bundle["doc_tf"]
  doc_len: Sequence[float] = bundle["doc_len"]
  avgdl: float = bundle["avgdl"]
  idf: Mapping[str, float] = bundle["idf"]

  combined_query = " ".join(
      p
      for p in (
          task.strip(),
          solver_norm,
          resolved_app.name if resolved_app else "",
          resolved_app.category if resolved_app else "",
      )
      if p
  )
  q_tokens = _tokenize(combined_query)
  k1 = 1.2
  b = 0.65

  scored: list[tuple[float, int]] = []
  for idx, task_entry in enumerate(tasks):
    tf = doc_tf[idx]
    dl = doc_len[idx]
    score = 0.0
    for tok in q_tokens:
      f = tf.get(tok, 0.0)
      if f <= 0.0:
        continue
      tok_idf = idf.get(tok, 0.5)
      score += tok_idf * (
          (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / avgdl))
      )

    entry_solver = str(task_entry.get("solver") or "")
    if solver_norm and entry_solver == solver_norm:
      score += 6.0
    if resolved_app is not None:
      entry_app = str(task_entry.get("app") or "").lower()
      if entry_app and entry_app == resolved_app.name.lower():
        score += 7.0
      elif resolved_app.category == "Translators_Generators" and (
          entry_solver == "extracta"
      ):
        score += 5.5
      elif resolved_app.cli_family == "cli11_workbench" and entry_solver in (
          "clarity3d_workbench",
          "celsius",
      ):
        score += 3.5
    scored.append((score, idx))

  scored.sort(key=lambda pair: (-pair[0], pair[1]))
  best_idx = scored[0][1] if scored else 0
  matched_task = tasks[best_idx]

  target_app = resolved_app
  if target_app is None and matched_task.get("app"):
    try:
      target_app = registry.resolve(str(matched_task["app"]))
    except app_registry.AppRegistryError:
      target_app = None

  warnings: list[str] = []
  raw_rules: Sequence[dict[str, Any]] = bundle["data"].get("platform_rules", ())
  active_products = {
      p
      for p in (
          solver_norm,
          str(matched_task.get("solver") or ""),
          target_app.key if target_app else "",
      )
      if p
  }
  for rule in raw_rules:
    conds = rule.get("conditions") or {}
    rule_os = [str(x).lower() for x in conds.get("os", ())]
    rule_prods = {str(x).lower() for x in conds.get("products", ())}
    if rule_os and effective_os not in rule_os:
      continue
    if rule_prods and not (rule_prods & active_products):
      continue
    warn_text = str(rule.get("warning") or "").strip()
    if warn_text and warn_text not in warnings:
      warnings.append(warn_text)

  enriched_paths: list[dict[str, Any]] = []
  for p in matched_task.get("paths", ()):
    p_copy = dict(p)
    if resolved_app is not None and p_copy.get("ref") == "translate_to_spd":
      p_copy["app"] = resolved_app.name
    sigs: list[dict[str, Any]] = []
    for aq in p_copy.get("api_queries", ())[:2]:
      sr = qmod.search_sigrity_api(str(aq), limit=2)
      for m in sr.get("matches", ())[:2]:
        sigs.append({
            "layer": m.get("layer"),
            "solver": m.get("solver"),
            "signature": m.get("signature"),
            "purpose": m.get("purpose"),
        })
    p_copy["catalog_signatures"] = sigs
    enriched_paths.append(p_copy)

  return {
      "ok": True,
      "matched_task_id": matched_task.get("task_id"),
      "title": matched_task.get("title"),
      "category": matched_task.get("category"),
      "effective_os": effective_os,
      "solver": solver_norm or matched_task.get("solver"),
      "recommended_app": target_app.to_dict() if target_app else None,
      "warnings": warnings,
      "recommended_path": enriched_paths[0] if enriched_paths else None,
      "paths": enriched_paths,
  }


search_sigrity_api = search
get_sigrity_api_detail = get_detail
recommend_control_path = recommend
