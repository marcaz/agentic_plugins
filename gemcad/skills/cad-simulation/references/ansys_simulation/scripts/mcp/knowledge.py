#!/usr/bin/env python3
"""Knowledge and routing layer for the `ansys-simulation` MCP server.

Provides pure, JSON-serializable `search(...)`, `get_detail(...)`, and
`recommend(...)` functions backed by `scripts/query_ansys_api.py` (20,200+
catalog rows) and `references/control_paths.json` using only the Python
standard library.
"""

from __future__ import annotations

import gc
import json
import math
import os as _os
import re
import sys
import types
import zlib

TYPE_CHECKING = False
if TYPE_CHECKING:
  from collections.abc import Sequence
  import pathlib
  from typing import Any


_WORD_RE = re.compile(r"[A-Za-z0-9_.+-]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_DELIM_TRANS = str.maketrans("._+-", "    ")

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
    "linux": "linux",
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "macos": "macos",
    "darwin": "macos",
    "mac": "macos",
}

_SOLVER_ALIASES: dict[str, str] = {
    "hfss": "hfss",
    "hfss3d": "hfss",
    "hfss3dlayout": "hfss3dlayout",
    "hfss_3d_layout": "hfss3dlayout",
    "3dlayout": "hfss3dlayout",
    "3d_layout": "hfss3dlayout",
    "q3d": "q3d",
    "q3dextractor": "q3d",
    "q2d": "q2d",
    "2dextractor": "q2d",
    "q2dextractor": "q2d",
    "maxwell": "maxwell",
    "maxwell3d": "maxwell",
    "maxwell2d": "maxwell",
    "circuit": "circuit",
    "nexxim": "circuit",
    "icepak": "icepak",
    "siwave": "siwave",
    "edb": "edb",
    "pyedb": "edb",
    "dotnet_edb": "edb",
    "emit": "emit",
    "twinbuilder": "twinbuilder",
    "twin_builder": "twinbuilder",
    "simplorer": "twinbuilder",
    "mechanical": "mechanical",
    "rmxprt": "rmxprt",
    "common": "common",
}

_OBJECT_NOUNS_PATTERN = (
    r"(?:primitives?|objects?|traces?|vias?|pads?|padstacks?|polygons?|"
    r"shapes?|nets?|pins?|components?|elements?|items?)"
)
_K_COUNT_WITH_NOUN_RE = re.compile(
    rf"\b(\d+(?:\.\d+)?)\s*k\+?\s*(?:pcb\s+|layout\s+|edb\s+|board\s+)*"
    rf"{_OBJECT_NOUNS_PATTERN}\b",
    re.IGNORECASE,
)
_K_PLUS_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*k\+(?!\s*(?:hz|ohm|v|w|pa)\b)",
    re.IGNORECASE,
)
_M_COUNT_WITH_NOUN_RE = re.compile(
    rf"\b(\d+(?:\.\d+)?)\s*m\+?\s*{_OBJECT_NOUNS_PATTERN}\b",
    re.IGNORECASE,
)
_INT_COUNT_WITH_NOUN_RE = re.compile(
    rf"\b(\d{{1,3}}(?:[,_]\d{{3}})+|\d{{4,9}})\+?\s*"
    rf"(?:pcb\s+|layout\s+|edb\s+|board\s+)*{_OBJECT_NOUNS_PATTERN}\b",
    re.IGNORECASE,
)
_HUNDRED_THOUSAND_RE = re.compile(
    r"\bhundred\s+thousand\b",
    re.IGNORECASE,
)

_CONTROL_PATHS_CACHE: dict[str, dict[str, Any]] = {}
_FAST_CATALOG_CACHE: dict[str, dict[str, Any]] = {}
_SIG_HAYSTACK_CACHE: dict[int, tuple[int, str]] = {}
_QUERY_SIG_MEMO: dict[tuple[int, str, str, str], list[dict[str, str]]] = {}


def _resolve_skill_dir() -> str:
  """Resolves the `ansys_simulation` skill root across CLI and runfiles."""
  here_abs = _os.path.abspath(__file__)
  cand_abs = _os.path.dirname(_os.path.dirname(_os.path.dirname(here_abs)))
  cand_real = _os.path.dirname(
      _os.path.dirname(_os.path.dirname(_os.path.realpath(here_abs)))
  )
  candidates = [cand_abs]
  if cand_real != cand_abs:
    candidates.append(cand_real)
  for cand in candidates:
    if _os.path.isfile(_os.path.join(cand, "references", "control_paths.json")):
      return cand
    if _os.path.isfile(_os.path.join(cand, "scripts", "query_ansys_api.py")):
      return cand
  return candidates[0]


def _load_query_module() -> Any:
  """Loads `scripts/query_ansys_api.py` sharing its in-memory `_CACHE`."""
  mod_name = "_ansys_sim_query_ansys_api"
  cached = sys.modules.get(mod_name)
  if cached is not None:
    return cached
  script_path = _os.path.join(
      _resolve_skill_dir(), "scripts", "query_ansys_api.py"
  )
  if not _os.path.isfile(script_path):
    raise FileNotFoundError(
        f"Cannot locate query_ansys_api.py at {script_path}"
    )
  with open(script_path, "rb") as fp:
    source_bytes = fp.read()
  module = types.ModuleType(mod_name)
  module.__file__ = script_path
  sys.modules[mod_name] = module
  exec(compile(source_bytes, script_path, "exec"), module.__dict__)  # pylint: disable=exec-used
  return module


def _singularize(token: str) -> str:
  if len(token) > 4 and token.endswith("ies"):
    return token[:-3] + "y"
  if (
      len(token) > 4
      and token.endswith("es")
      and token[-3] in ("s", "x", "z", "h")
  ):
    return token[:-2]
  if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
    return token[:-1]
  return token


def _tokenize(text: str) -> list[str]:
  """Splits identifiers, snake_case, CamelCase, and words into search stems."""
  out: list[str] = []
  for raw in _WORD_RE.findall(text):
    low = raw.lower().strip("._+-")
    if not low:
      continue
    if low not in _STOPWORDS and len(low) >= 2:
      out.append(low)
      sing = _singularize(low)
      if sing != low:
        out.append(sing)
    for part in raw.translate(_DELIM_TRANS).split():
      if part.islower() or part.isdigit():
        s_low = part.lower()
        if len(s_low) >= 2 and s_low not in _STOPWORDS:
          out.append(s_low)
          s_sing = _singularize(s_low)
          if s_sing != s_low:
            out.append(s_sing)
      else:
        for sub in _CAMEL_BOUNDARY_RE.split(part):
          s_low = sub.lower()
          if len(s_low) >= 2 and s_low not in _STOPWORDS:
            out.append(s_low)
            s_sing = _singularize(s_low)
            if s_sing != s_low:
              out.append(s_sing)
  return out


def _load_indexed_control_paths(
    control_paths_file: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Loads and indexes `control_paths.json` with BM25 term statistics."""
  raw_path = (
      _os.fspath(control_paths_file)
      if control_paths_file is not None
      else _os.path.join(
          _resolve_skill_dir(), "references", "control_paths.json"
      )
  )
  key = _os.path.realpath(raw_path)
  cached = _CONTROL_PATHS_CACHE.get(key)
  if cached is not None:
    return cached

  if not _os.path.isfile(raw_path):
    raise FileNotFoundError(
        f"Missing control_paths routing table at {raw_path}"
    )

  gc_was_enabled = gc.isenabled()
  if gc_was_enabled:
    gc.disable()
  try:
    with open(raw_path, "r", encoding="utf-8") as fp:
      raw = json.load(fp)
  finally:
    if gc_was_enabled:
      gc.enable()
  tasks: list[dict[str, Any]] = raw.get("tasks", [])
  doc_tf: list[dict[str, float]] = []
  doc_len: list[float] = []
  df: dict[str, int] = {}

  for task in tasks:
    tf: dict[str, float] = {}

    def _add_tokens(text_val: str, weight: float) -> None:
      for tok in _tokenize(text_val):
        tf[tok] = tf.get(tok, 0.0) + weight  # pylint: disable=cell-var-from-loop

    _add_tokens(task.get("task_id", ""), 3.0)
    _add_tokens(task.get("title", ""), 2.2)
    _add_tokens(task.get("category", ""), 1.3)
    kws = task.get("keywords", ())
    if kws:
      _add_tokens(" ".join(kws), 2.8)
    t_paths = task.get("paths", ())
    if t_paths:
      _add_tokens(" ".join(p.get("ref", "") for p in t_paths), 2.4)
      _add_tokens(
          " ".join(aq for p in t_paths for aq in p.get("api_queries", ())),
          2.0,
      )

    doc_tf.append(tf)
    total_w = sum(tf.values()) or 1.0
    doc_len.append(total_w)
    for tok in tf:
      df[tok] = df.get(tok, 0) + 1

  n_docs = max(len(tasks), 1)
  avgdl = (sum(doc_len) / n_docs) if doc_len else 1.0
  idf: dict[str, float] = {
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
  _CONTROL_PATHS_CACHE[key] = bundle
  return bundle


def _infer_object_count(task_text: str) -> int:
  """Extracts implied board primitive/object counts from natural language."""
  best = 0
  for match in _M_COUNT_WITH_NOUN_RE.finditer(task_text):
    best = max(best, int(float(match.group(1)) * 1_000_000))
  for match in _K_COUNT_WITH_NOUN_RE.finditer(task_text):
    best = max(best, int(float(match.group(1)) * 1_000))
  for match in _K_PLUS_RE.finditer(task_text):
    val = int(float(match.group(1)) * 1_000)
    if val >= 5_000:
      best = max(best, val)
  for match in _INT_COUNT_WITH_NOUN_RE.finditer(task_text):
    cleaned = match.group(1).replace(",", "").replace("_", "")
    best = max(best, int(cleaned))
  if _HUNDRED_THOUSAND_RE.search(task_text):
    best = max(best, 100_000)
  return best


_LINUX_HINTS = r"on\s+linux|linux\s+host|under\s+linux"


def _infer_os(task_text: str) -> str:
  """Infers execution OS when explicitly stated in the task description."""
  low = task_text.lower()
  if re.search(r"\b(?:" + _LINUX_HINTS + r")\b", low):
    return "linux"
  if re.search(r"\b(?:on\s+windows|windows\s+host|win32|printwindow)\b", low):
    return "windows"
  return ""


def _infer_solver(task_text: str) -> str:
  """Infers target Ansys solver from unambiguous keywords in `task_text`."""
  low = task_text.lower()
  if any(
      marker in low
      for marker in (
          "hfss 3d layout",
          "hfss3dlayout",
          "3d layout",
          "3dlayout",
          "create_edge_port",
          "create_ports_by_nets",
          "edit_hfss_extents",
          "setup3dlayout",
          "importedb",
          "import_edb",
          "postprocessor3dlayout",
      )
  ):
    return "hfss3dlayout"
  if re.search(r"\bq3d\b", low):
    return "q3d"
  if re.search(r"\b(?:q2d|2d\s+extractor)\b", low):
    return "q2d"
  if re.search(r"\b(?:maxwell|maxwell3d|maxwell2d|magnetostatic)\b", low):
    return "maxwell"
  if re.search(r"\b(?:icepak|electro-thermal|electrothermal)\b", low):
    return "icepak"
  if re.search(r"\b(?:siwave|siwave_ng|dcir|syz)\b", low):
    return "siwave"
  if re.search(
      r"\b(?:nexxim|create_interface_port|create_touchstone_component|"
      r"linear\s+network\s+analysis)\b",
      low,
  ) or (
      re.search(r"\b(?:circuit|lna|schematic)\b", low)
      and "equivalent circuit" not in low
      and "twin" not in low
      and "simplorer" not in low
      and "emit" not in low
  ):
    return "circuit"
  if re.search(r"\b(?:twinbuilder|twin\s+builder|simplorer)\b", low):
    return "twinbuilder"
  if re.search(
      r"\b(?:mechanical|assign_fixed_support|assign_thermal_map|"
      r"assign_uniform_convection)\b",
      low,
  ):
    return "mechanical"
  if re.search(r"\b(?:emit|co-site|cosite)\b", low):
    return "emit"
  if re.search(
      r"(?:\.aedb\b|\bpyedb\b|\bdotnet_edb\b|\bansys\.ansoft\.edb\b|"
      r"\binspect_edb\b|\banstranslator\b|\bedbtogds\b|\.net\s+edb\b)",
      low,
  ):
    return "edb"
  if re.search(r"\bhfss\b", low):
    return "hfss"
  return ""


def _load_fast_catalog_gz(gz_path: str) -> dict[str, Any] | None:
  """Loads a Schema 1.2 gzipped catalog without importing `query_ansys_api`."""
  cached = _FAST_CATALOG_CACHE.get(gz_path)
  if cached is not None:
    return cached
  with open(gz_path, "rb") as fp:
    raw = fp.read()
  if raw[:2] == b"\x1f\x8b":
    raw = zlib.decompress(raw, zlib.MAX_WBITS | 32)
  gc_was_enabled = gc.isenabled()
  if gc_was_enabled:
    gc.disable()
  try:
    loaded: dict[str, Any] = json.loads(raw)
  finally:
    if gc_was_enabled:
      gc.enable()
  entries = loaded.get("entries", ())
  if not entries or len(entries[0]) < 6:
    return None
  _FAST_CATALOG_CACHE[gz_path] = loaded
  return loaded


def _get_sig_haystack(entries: Sequence[Sequence[str]], cat_id: int) -> str:
  """Builds a contiguous lowercased signature buffer for C substring scans."""
  cached = _SIG_HAYSTACK_CACHE.get(cat_id)
  if cached is not None and cached[0] == len(entries):
    return cached[1]
  parts = [row[2] if len(row) > 2 else "" for row in entries]
  haystack = "\n".join(parts).lower()
  if entries and haystack.count("\n") != len(entries) - 1:
    haystack = "\n".join(p.replace("\n", " ") for p in parts).lower()
  _SIG_HAYSTACK_CACHE[cat_id] = (len(entries), haystack)
  return haystack


def _lookup_catalog_signatures(
    qmod: Any,
    cat_data: dict[str, Any],
    api_queries: Sequence[str],
    *,
    layer_hint: str = "",
    solver_hint: str = "",
    per_query_limit: int = 2,
    max_total: int = 6,
) -> list[dict[str, str]]:
  """Resolves top verbatim catalog signatures for a path's `api_queries`."""
  entries: Sequence[Sequence[str]] = cat_data.get("entries", ())
  cat_id = id(cat_data)
  haystack = _get_sig_haystack(entries, cat_id)
  n_entries = len(entries)
  results: list[dict[str, str]] = []
  seen_sigs: set[str] = set()

  for q_str in api_queries:
    if len(results) >= max_total:
      break
    memo_key = (cat_id, q_str, layer_hint, solver_hint)
    hits = _QUERY_SIG_MEMO.get(memo_key)
    if hits is None:
      q_low = q_str.strip().lower()
      q_len = len(q_low)
      matched_rows: list[tuple[int, int, str, str, Sequence[str]]] = []
      if q_low and "\n" not in q_low:
        search_pos = 0
        cur_idx = 0
        cur_pos = 0
        while True:
          found = haystack.find(q_low, search_pos)
          if found < 0:
            break
          line_start = haystack.rfind("\n", 0, found) + 1
          line_end_pos = haystack.find("\n", found)
          line_end = line_end_pos if line_end_pos >= 0 else len(haystack)
          search_pos = line_end + 1
          cur_idx += haystack.count("\n", cur_pos, line_start)
          cur_pos = line_start
          idx = cur_idx
          if 0 <= idx < n_entries:
            row = entries[idx]
            if len(row) >= 4:
              sig_low = haystack[line_start:line_end]
              if not (
                  solver_hint == "hfss3dlayout"
                  and sig_low.startswith(("hfss.wave_port", "hfss.lumped_port"))
              ):
                if len(row) >= 5 and row[4]:
                  lyr = row[4]
                else:
                  if qmod is None:
                    qmod = _load_query_module()
                  lyr = qmod.infer_ansys_layer(row[1], row[2])
                if len(row) >= 6 and row[5]:
                  slv = row[5]
                else:
                  if qmod is None:
                    qmod = _load_query_module()
                  slv = qmod.infer_ansys_solver(lyr, row[1], row[2])
                if sig_low == q_low:
                  tier = 0
                elif sig_low.startswith(q_low) and (
                    len(sig_low) == q_len or sig_low[q_len] in " (.<"
                ):
                  tier = 1
                else:
                  tier = 2
                mismatch = 0
                if layer_hint and lyr != layer_hint:
                  mismatch += 2
                if solver_hint and slv not in (solver_hint, "common"):
                  if not (
                      solver_hint in ("hfss3dlayout", "siwave") and slv == "edb"
                  ):
                    mismatch += 1
                matched_rows.append((mismatch, tier, lyr, slv, row))

      if matched_rows:
        if solver_hint == "hfss3dlayout":
          strict = [m for m in matched_rows if m[3] != "hfss"]
          if strict:
            matched_rows = strict
        matched_rows.sort(key=lambda it: (it[0], it[1], it[4][1], it[4][2]))
        hits = [
            {
                "query": q_str,
                "layer": lyr,
                "solver": slv,
                "module": r[1],
                "signature": r[2],
                "purpose": r[3],
            }
            for _, _, lyr, slv, r in matched_rows[:per_query_limit]
        ]
      else:
        if qmod is None:
          qmod = _load_query_module()
        search_res = qmod.search_ansys_api(
            q_str,
            layer=layer_hint,
            solver=solver_hint if solver_hint == "hfss3dlayout" else "",
            limit=per_query_limit,
            catalog=cat_data,
        )
        if not search_res.get("ok") or not search_res.get("matches"):
          search_res = qmod.search_ansys_api(
              q_str, limit=per_query_limit, catalog=cat_data
          )
        hits = [
            {
                "query": q_str,
                "layer": m["layer"],
                "solver": m["solver"],
                "module": m["module"],
                "signature": m["signature"],
                "purpose": m["purpose"],
            }
            for m in search_res.get("matches", ())
            if not (
                solver_hint == "hfss3dlayout"
                and m["signature"].startswith(
                    ("Hfss.wave_port", "Hfss.lumped_port")
                )
            )
        ][:per_query_limit]
      _QUERY_SIG_MEMO[memo_key] = hits

    for item in hits:
      sig = item["signature"]
      if sig not in seen_sigs:
        seen_sigs.add(sig)
        results.append(item)
        if len(results) >= max_total:
          break

  return results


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
)


def _search_error(code: str, message: str) -> dict[str, Any]:
  return {"ok": False, "error": {"code": code, "message": message}}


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
    limit: int = DEFAULT_SEARCH_LIMIT,
    *,
    verified: str = "",
    include_stats: bool = False,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Searches the Ansys API catalog across every engine layer and solver.

  Filter validation and aliases (`LAYER_ALIASES`, `LAYER_UMBRELLAS` such as
  `layer="python"`, and `SOLVER_ALIASES`) are delegated to
  `query_ansys_api.search_ansys_api`.

  Args:
    query: Case-insensitive API name, keywords, glob, or regex. May be empty
      when `layer`, `solver`, or `module` is set (filter browsing).
    layer: Optional layer filter, alias, or umbrella.
    solver: Optional solver filter or alias (for example `Maxwell3d`).
    module: Optional case-insensitive module substring filter.
    limit: Maximum matches to return (`1..50`, default `8`).
    verified: Accepted for cross-vendor parity. Ansys rows carry no verification
      status, so a non-empty value is ignored with a warning.
    include_stats: When true, adds the engine `counts_by_*` dicts.
    catalog_path: Optional override path or loaded dict for testing.
    refs_dir: Optional override `references/` directory for testing.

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
  layer_in = (layer or "").strip()
  solver_in = (solver or "").strip()
  module_in = (module or "").strip()
  verified_in = (verified or "").strip()
  q_str = query.strip()
  if not q_str and not (layer_in or solver_in or module_in):
    return _search_error(
        "EMPTY_QUERY",
        "query is empty and no layer, solver, or module filter is set; pass a"
        " query or at least one filter to browse.",
    )

  warnings: list[str] = []
  if verified_in:
    warnings.append(
        "verified filter ignored: Ansys catalog rows carry no verification"
        f" status, so verified={verified_in!r} cannot narrow results; drop it"
        " and check the signature against references/ or a live session."
    )

  qmod = _load_query_module()
  res = qmod.search_ansys_api(
      q_str,
      layer=layer_in,
      solver=solver_in,
      module=module_in,
      limit=limit,
      catalog_path=catalog_path,
      refs_dir=refs_dir,
  )
  if not res.get("ok"):
    err = res.get("error")
    if not isinstance(err, dict):
      err = {"code": "SEARCH_ERROR", "message": str(err)}
    return _search_error(
        str(err.get("code", "SEARCH_ERROR")), str(err.get("message", ""))
    )

  matches: list[dict[str, Any]] = []
  for m in res.get("matches", ()):
    if not isinstance(m, dict):
      continue
    item = {k: m[k] for k in (*_MATCH_KEYS, "id", "kind") if k in m}
    purp = item.get("purpose")
    if isinstance(purp, str) and len(purp) > 64:
      item["purpose"] = purp[:61].rstrip() + "..."
    if "score" in m:
      item["score"] = round(float(m["score"]), 1)
    matches.append(item)
  if not matches and res.get("suggested_regex"):
    warnings.append(
        "0 matches; try a broader regex query such as"
        f" {res['suggested_regex']!r} or drop a filter."
    )
  if isinstance(catalog_path, dict):
    source = "inline"
  else:
    source = _os.path.basename(str(catalog_path or qmod.default_catalog_path()))
  conf = str(res.get("confidence") or ("high" if matches else "low"))
  no_conf = bool(res.get("no_confident_match", False))
  out: dict[str, Any] = {
      "ok": True,
      "query": q_str,
      "filters": {
          "layer": str(res.get("layer", layer_in) or ""),
          "solver": str(res.get("solver", solver_in) or ""),
          "module": module_in,
          "verified": "",
      },
      "count": len(matches),
      "match_count": int(res.get("match_count", len(matches))),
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
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated Ansys catalog records, cards, and families."""
  qmod = _load_query_module()
  eff_refs = (
      refs_dir
      if refs_dir is not None
      else _os.path.join(_resolve_skill_dir(), "references")
  )
  res = qmod.get_api_detail(
      ids,
      max_members=max_members,
      catalog_path=catalog_path,
      refs_dir=eff_refs,
  )
  if not res.get("ok"):
    err = res.get("error")
    if not isinstance(err, dict):
      err = {"code": "DETAIL_ERROR", "message": str(err)}
    return _search_error(
        str(err.get("code", "DETAIL_ERROR")), str(err.get("message", ""))
    )
  source = (
      "inline"
      if isinstance(catalog_path, dict)
      else _os.path.basename(str(catalog_path or qmod.default_catalog_path()))
  )
  out = dict(res)
  out["catalog_source"] = source
  return out


get_ansys_api_detail = get_detail


def recommend(
    task: str,
    os: str = "",  # pylint: disable=redefined-outer-name
    has_live_session: bool = False,
    board_objects: int = 0,
    solver: str = "",
    *,
    control_paths_file: str | pathlib.Path | None = None,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Recommends ranked Ansys control paths, traps, and catalog signatures.

  Args:
    task: Natural-language description of the engineering simulation task.
    os: Optional execution OS (`"linux"`, `"windows"`, `"macos"`, or `""`).
    has_live_session: Whether an interactive AEDT session is already attached.
    board_objects: Known `.aedb` primitive/padstack object count (`0` if
      unknown; counts mentioned in `task` text are also detected).
    solver: Optional explicit solver or `app_type` filter.
    control_paths_file: Optional override path to `control_paths.json`.
    catalog_path: Optional override path or dict for the API catalog.
    refs_dir: Optional override `references/` path for the API catalog.

  Returns:
    A JSON-serializable dictionary with `ok`, `matched_task_id`,
    `requires_live_session`, `warnings`, `recommended_path`, and ordered
    `paths` (each with `kind`, `ref`, `before`, `after`, `traps`, `warnings`,
    `requires_live_session`, `api_queries`, and `catalog_signatures`).
  """
  if not isinstance(task, str) or not task.strip():
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "task must be a non-empty string.",
        },
    }
  if (
      isinstance(board_objects, bool)
      or not isinstance(board_objects, int)
      or board_objects < 0
  ):
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "board_objects must be a non-negative integer.",
        },
    }
  if not isinstance(has_live_session, bool):
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "has_live_session must be a boolean.",
        },
    }

  os_clean = os.strip().lower()
  if os_clean:
    if os_clean not in _VALID_OS:
      return {
          "ok": False,
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": (
                  f"Unknown os {os!r}; choose from: linux, windows, macos."
              ),
          },
      }
    effective_os = _VALID_OS[os_clean]
  else:
    effective_os = _infer_os(task)

  solver_clean = re.sub(r"[\s-]+", "_", solver.strip().lower())
  if solver_clean:
    if solver_clean not in _SOLVER_ALIASES:
      return {
          "ok": False,
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": (
                  f"Unknown solver {solver!r}; choose from:"
                  f" {', '.join(sorted(set(_SOLVER_ALIASES.values())))}."
              ),
          },
      }
    effective_solver = _SOLVER_ALIASES[solver_clean]
  else:
    effective_solver = _infer_solver(task)

  qmod: Any = None
  try:
    bundle = _load_indexed_control_paths(control_paths_file)
    if isinstance(catalog_path, dict):
      cat_data = catalog_path
    elif catalog_path is None and refs_dir is None:
      already_qmod = sys.modules.get("_ansys_sim_query_ansys_api")
      existing_cache = (
          getattr(already_qmod, "_CACHE", None) if already_qmod else None
      )
      if existing_cache:
        qmod = already_qmod
        cat_data = next(iter(existing_cache.values()))
      else:
        default_gz = _os.path.join(
            _resolve_skill_dir(), "scripts", "ansys_api_catalog.json.gz"
        )
        fast_cat = (
            _load_fast_catalog_gz(default_gz)
            if _os.path.isfile(default_gz)
            else None
        )
        if fast_cat is not None:
          cat_data = fast_cat
        else:
          qmod = _load_query_module()
          if _os.path.isfile(default_gz):
            cat_data = qmod.load_catalog(default_gz, refs_dir="")
          else:
            cat_data = qmod.load_catalog()
    else:
      qmod = _load_query_module()
      cat_data = qmod.load_catalog(catalog_path, refs_dir=refs_dir)
  except FileNotFoundError as exc:
    return {
        "ok": False,
        "error": {
            "code": "NOT_FOUND",
            "message": str(exc),
        },
    }

  task_clean = task.strip()
  task_low = task_clean.lower()
  inferred_objects = _infer_object_count(task_clean)
  effective_board_objects = max(board_objects, inferred_objects)

  wants_long_tail = bool(
      re.search(
          r"(?:\blong[- ]tail\b|\bcustom\s+pyaedt\b|\barbitrary\s+pyaedt\b|"
          r"\bad[- ]hoc\s+pyaedt\b|\bunmapped\b|\bnot\s+(?:covered|wrapped|"
          r"exposed)\b|\bobscure\b|\bexecute_pyaedt\b|\bdry[_ ]run\b|"
          r"\bunsupported\s+api\b|\bfield\s+calculator\b|\boptimetrics\b|"
          r"\bcustom\s+snippet\b|\binline\s+pyaedt\b|\bfloquet\b)",
          task_low,
      )
  )
  wants_inspect_only = bool(
      re.search(
          r"(?:\binspect_edb\b|\binspect\b.*\.(?:aedb|edb)|\binspect\s+edb\b|"
          r"\bcount\s+(?:layers|primitives|nets|components|pads)\b|"
          r"\bread[-"
          r" ]only\b.*\.aedb|\bwithout\s+(?:launching|opening)\s+aedt\b)",
          task_low,
      )
      and not re.search(
          r"\b(?:cutout|crop|rebuild|populate|bulk\s+build|create_edge_port|"
          r"import_edb|importedb)\b",
          task_low,
      )
  )
  wants_mcp = bool(
      re.search(
          r"(?:\bmcp\b|\blive\s+session\b|\bdescribe_environment\b|"
          r"\binspect_edb\b|\blist_aedt_sessions\b|\blaunch_aedt\b|"
          r"\bcheck_aedt_connection\b|\brelease_connection\b|"
          r"\bget_project_info\b|\bopen_project\b|\bcreate_design\b|"
          r"\bimport_edb\b|\bclose_projects\b|\blist_setups\b|"
          r"\bexecute_pyaedt\b|\brecommend_control_path\b|\bsearch_ansys_api\b)",
          task_low,
      )
  )
  wants_cli_batch = bool(
      re.search(
          r"(?:\bcli\b|\bcommand[- ]line\b|-batchsolve\b|\bbatchsolve\b|"
          r"\bbatch\s+solve\b|\banstranslator\b|\bedbtogds\b|\bsiwave_ng\b|"
          r"-runscriptandexit\b)",
          task_low,
      )
  )
  wants_com = bool(
      re.search(
          r"(?:\bnative\s+com\b|\bironpython\b|\bodesktop\b|\bodesign\b|"
          r"\bomodule\b|\boeditor\b|\bassignwaveport\b|\bexportnetworkdata\b)",
          task_low,
      )
  )
  wants_siwave_cmd = bool(
      re.search(
          r"(?:\.scr\b|\bscrrundcsimulation\b|\bscrrunsyz|\bscrexport|"
          r"\bsiwave\s+script\b)",
          task_low,
      )
  )
  wants_solve = bool(
      re.search(
          r"(?:\bsolve\b|\bsolving\b|\banalyze\b|\bsimulate\b|\bstart_analysis\b|"
          r"\bbatchsolve\b|\bextraction\b|\bdc\s+resistance\b|\bdcr\b|\bdcir\b)",
          task_low,
      )
  )
  is_board_or_edb_topic = bool(
      effective_solver in ("", "edb", "hfss3dlayout", "siwave")
      and re.search(
          r"(?:\.aedb\b|\bedb\b|\bpcb\b|\bboard\b|\blayout\b|\bprimitives?\b|"
          r"\btraces?\b|\bvias?\b|\bpolygons?\b|\bpadstacks?\b|\bstackup\b)",
          task_low,
      )
  )

  # Score tasks using BM25 + keyword phrase + solver alignment.
  q_tokens = list(dict.fromkeys(_tokenize(task_clean)))
  tasks: list[dict[str, Any]] = bundle["tasks"]
  doc_tf: list[dict[str, float]] = bundle["doc_tf"]
  doc_len: list[float] = bundle["doc_len"]
  avgdl: float = bundle["avgdl"]
  idf: dict[str, float] = bundle["idf"]
  k1 = 1.5
  b = 0.75

  scored_tasks: list[tuple[float, int]] = []
  for idx, t_entry in enumerate(tasks):
    tf = doc_tf[idx]
    dl = doc_len[idx]
    score = 0.0
    for q_tok in q_tokens:
      freq = tf.get(q_tok, 0.0)
      if freq <= 0.0:
        continue
      tok_idf = idf.get(q_tok, 0.5)
      denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
      score += tok_idf * ((freq * (k1 + 1.0)) / denom)

    for kw in t_entry.get("keywords", ()):
      kw_low = kw.lower()
      if kw_low in task_low:
        score += 4.5 + 0.8 * len(kw_low.split())

    for p_entry in t_entry.get("paths", ()):
      ref_low = p_entry["ref"].lower()
      if len(ref_low) >= 4 and ref_low in task_low:
        score += 6.0

    tid = t_entry["task_id"]
    if wants_long_tail and tid == "pyaedt_long_tail_controlled_execution":
      score += 22.0
    if wants_inspect_only and tid == "edb_headless_inspect_database":
      score += 22.0
    if (
        effective_board_objects >= 5_000
        and is_board_or_edb_topic
        and tid == "edb_dotnet_full_board_bulk_build"
    ):
      score += 24.0

    task_products: set[str] = set()
    any_unrestricted = False
    for p_entry in t_entry.get("paths", ()):
      prods = p_entry["conditions"].get("products", ())
      if not prods:
        any_unrestricted = True
      else:
        task_products.update(prods)

    if effective_solver:
      if effective_solver in task_products:
        score += 9.0
      elif (
          not any_unrestricted
          and "common" not in task_products
          and not (
              effective_solver in ("hfss3dlayout", "siwave")
              and "edb" in task_products
              and "port" not in task_low
          )
      ):
        score -= 28.0

    if effective_solver == "hfss3dlayout" and tid.startswith("hfss3d_"):
      score -= 40.0
    elif effective_solver == "hfss" and "hfss3dlayout" in tid:
      score -= 25.0

    scored_tasks.append((score, idx))

  scored_tasks.sort(key=lambda item: (-item[0], tasks[item[1]]["task_id"]))
  primary_score, primary_idx = scored_tasks[0]
  primary_task = tasks[primary_idx]

  # Determine active products for platform rule evaluation.
  primary_products: set[str] = set()
  for p_entry in primary_task.get("paths", ()):
    primary_products.update(p_entry["conditions"].get("products", ()))
  active_products = (
      {effective_solver} if effective_solver else set(primary_products)
  )

  top_warnings: list[str] = []
  triggered_rules: list[dict[str, Any]] = []
  for rule in bundle["data"].get("platform_rules", ()):
    r_cond = rule["conditions"]
    r_os = r_cond.get("os", ())
    r_prods = set(r_cond.get("products", ()))
    if r_os and effective_os not in r_os:
      continue
    if r_prods and not (active_products & r_prods):
      continue
    if (
        rule["rule_id"] == "windows_only_win32_printwindow_capture"
        and primary_task["task_id"]
        != "windows_schematic_gui_printwindow_capture"
        and "printwindow" not in task_low
    ):
      continue
    triggered_rules.append(rule)
    if rule["warning"] not in top_warnings:
      top_warnings.append(rule["warning"])

  if effective_board_objects >= 5_000 and (
      is_board_or_edb_topic or "edb" in active_products
  ):
    scale_msg = (
        f"Board object count ({effective_board_objects}) exceeds the ~5,000"
        " high-level PyEDB gRPC threshold; rank `dotnet_edb`"
        " (`Ansys.Ansoft.Edb` `Database.Open`, `Path.Create`,"
        " `Polygon.Create`, `PadstackInstance.Create`) first to avoid"
        " per-object gRPC stalls."
    )
    if scale_msg not in top_warnings:
      top_warnings.append(scale_msg)

  # Collect candidate paths from primary task (and dotnet_edb fallback if large).
  candidate_entries: list[tuple[dict[str, Any], dict[str, Any], int]] = [
      (primary_task, p_entry, i)
      for i, p_entry in enumerate(primary_task.get("paths", ()))
  ]
  if (
      effective_board_objects >= 5_000
      and (is_board_or_edb_topic or "edb" in active_products)
      and not any(p["kind"] == "dotnet_edb" for _, p, _ in candidate_entries)
  ):
    for t_entry in tasks:
      if t_entry["task_id"] == "edb_dotnet_full_board_bulk_build":
        for p_entry in t_entry["paths"]:
          if p_entry["kind"] == "dotnet_edb":
            candidate_entries.insert(0, (t_entry, p_entry, 0))
            break
        break

  linux_mainwin_active = any(
      r["rule_id"] == "linux_mainwin_com_solver_trap" for r in triggered_rules
  )
  q_tok_set = set(q_tokens)

  prelim_paths: list[
      tuple[float, int, dict[str, Any], dict[str, Any], list[str]]
  ] = []
  for owner_task, p_entry, orig_idx in candidate_entries:
    cond = p_entry["conditions"]
    c_os = cond.get("os", ())
    c_prods = cond.get("products", ())

    if effective_os and c_os and effective_os not in c_os:
      continue
    if (
        effective_solver == "hfss3dlayout"
        and "hfss" in c_prods
        and "hfss3dlayout" not in c_prods
    ):
      continue
    if (
        effective_solver
        and effective_solver != "common"
        and c_prods
        and effective_solver not in c_prods
        and "common" not in c_prods
        and not (
            effective_solver in ("hfss3dlayout", "siwave") and "edb" in c_prods
        )
    ):
      continue

    p_score = 100.0 - orig_idx * 4.0
    p_warnings: list[str] = []
    kind = p_entry["kind"]
    ref = p_entry["ref"]
    min_obj = cond.get("min_object_count")
    max_obj = cond.get("max_object_count")

    if effective_board_objects >= 5_000 and (
        is_board_or_edb_topic or "edb" in active_products
    ):
      if kind == "dotnet_edb":
        p_score += 70.0 if effective_board_objects >= 100_000 else 55.0
      if max_obj is not None and effective_board_objects > int(max_obj):
        p_score -= 35.0
        p_warnings.append(
            f"Object count ({effective_board_objects}) exceeds path"
            f" max_object_count ({max_obj}); use dotnet_edb for bulk"
            " creation/edits."
        )
    elif (
        min_obj is not None
        and int(min_obj) >= 5_000
        and owner_task["task_id"] != "edb_dotnet_full_board_bulk_build"
    ):
      p_score -= 24.0

    if linux_mainwin_active:
      mainwin_msg = next(
          r["warning"]
          for r in triggered_rules
          if r["rule_id"] == "linux_mainwin_com_solver_trap"
      )
      p_warnings.append(mainwin_msg)
      if wants_solve or owner_task["category"].startswith("04."):
        if kind == "cli":
          p_score += 68.0
        elif kind == "script":
          p_score += 18.0
        elif kind == "mcp_tool":
          p_score -= 22.0

    if has_live_session:
      if (
          kind == "mcp_tool"
          and not linux_mainwin_active
          and effective_board_objects < 5_000
      ):
        p_score += 28.0
    else:
      if cond.get("requires_live_session") and not wants_mcp:
        p_score -= 14.0

    if wants_long_tail and ref == "execute_pyaedt":
      p_score += 55.0
    if wants_inspect_only and ref == "inspect_edb":
      p_score += 45.0
    if wants_mcp and kind == "mcp_tool" and not linux_mainwin_active:
      p_score += 32.0
    if wants_cli_batch and kind == "cli":
      p_score += 32.0
    if wants_com and kind == "com":
      p_score += 32.0
    if wants_siwave_cmd and kind == "siwave_cmd":
      p_score += 32.0
    if len(ref) >= 4 and ref.lower() in task_low:
      p_score += 18.0
    ref_tokens = set(_tokenize(ref))
    aq_tokens = set(_tokenize(" ".join(p_entry["api_queries"])))
    for tok in q_tok_set & ref_tokens:
      p_score += 4.5 * idf.get(tok, 1.5)
    for tok in (q_tok_set & aq_tokens) - ref_tokens:
      p_score += 1.2 * idf.get(tok, 1.5)

    prelim_paths.append((p_score, orig_idx, owner_task, p_entry, p_warnings))

  # Apply gentle duplicate-kind demotion so top-3 exposes distinct control
  # modalities while keeping all valid paths in the full ordered list.
  prelim_paths.sort(key=lambda it: (-it[0], it[1]))
  seen_kinds: set[str] = set()
  diversified: list[
      tuple[float, int, dict[str, Any], dict[str, Any], list[str]]
  ] = []
  for p_score, orig_idx, owner_task, p_entry, p_warnings in prelim_paths:
    adj_score = p_score
    k_name = p_entry["kind"]
    if k_name in seen_kinds:
      adj_score -= 42.0
    else:
      seen_kinds.add(k_name)
    diversified.append((adj_score, orig_idx, owner_task, p_entry, p_warnings))
  diversified.sort(key=lambda it: (-it[0], it[1]))

  layer_for_kind = {
      "pyaedt": "pyaedt",
      "pyedb": "pyedb",
      "dotnet_edb": "dotnet_edb",
      "com": "com",
      "cli": "cli",
      "siwave_cmd": "siwave_cmd",
  }

  paths_out: list[dict[str, Any]] = []
  for rank_idx, (
      adj_score,
      _,
      owner_task,
      p_entry,
      p_warnings,
  ) in enumerate(diversified, start=1):
    kind = p_entry["kind"]
    sigs = _lookup_catalog_signatures(
        qmod,
        cat_data,
        p_entry["api_queries"],
        layer_hint=layer_for_kind.get(kind, ""),
        solver_hint=effective_solver,
    )
    paths_out.append({
        "rank": rank_idx,
        "kind": kind,
        "ref": p_entry["ref"],
        "task_id": owner_task["task_id"],
        "category": owner_task["category"],
        "requires_live_session": bool(
            p_entry["conditions"]["requires_live_session"]
        ),
        "conditions": dict(p_entry["conditions"]),
        "before": list(p_entry["before"]),
        "after": list(p_entry["after"]),
        "traps": list(p_entry["traps"]),
        "warnings": p_warnings,
        "api_queries": list(p_entry["api_queries"]),
        "catalog_signatures": sigs,
        "source": p_entry["source"],
        "score": round(adj_score, 3),
    })

  matched_tasks_summary = [
      {
          "task_id": tasks[t_idx]["task_id"],
          "vendor": tasks[t_idx]["vendor"],
          "category": tasks[t_idx]["category"],
          "title": tasks[t_idx]["title"],
          "score": round(t_score, 3),
      }
      for t_score, t_idx in scored_tasks[:3]
  ]

  return {
      "ok": True,
      "task": task_clean,
      "matched_task_id": primary_task["task_id"],
      "matched_category": primary_task["category"],
      "matched_title": primary_task["title"],
      "matched_tasks": matched_tasks_summary,
      "conditions_evaluated": {
          "os": effective_os,
          "has_live_session": bool(has_live_session),
          "board_objects": effective_board_objects,
          "solver": effective_solver,
      },
      "requires_live_session": (
          bool(paths_out[0]["requires_live_session"]) if paths_out else False
      ),
      "warnings": top_warnings,
      "recommended_path": paths_out[0] if paths_out else None,
      "paths": paths_out,
      "fallback_score": round(primary_score, 3),
  }


# Canonical MCP tool function aliases.
search_ansys_api = search
recommend_control_path = recommend


def main(argv: Sequence[str] | None = None) -> int:
  import argparse  # pylint: disable=g-import-not-at-top

  parser = argparse.ArgumentParser(
      description=(
          "Search the Ansys API catalog or recommend ranked control paths."
      )
  )
  mode = parser.add_mutually_exclusive_group(required=True)
  mode.add_argument(
      "--recommend",
      default="",
      help="Task description to route via recommend().",
  )
  mode.add_argument(
      "--search",
      default="",
      help="API query to look up via search().",
  )
  parser.add_argument("--os", default="", help="Target OS: linux|windows|macos")
  parser.add_argument(
      "--live-session",
      action="store_true",
      help="Indicate an active AEDT session is already attached.",
  )
  parser.add_argument(
      "--board-objects",
      type=int,
      default=0,
      help="Object/primitive count in .aedb.",
  )
  parser.add_argument("--solver", default="", help="Optional solver filter.")
  parser.add_argument("--layer", default="", help="Optional layer filter.")
  parser.add_argument("--module", default="", help="Optional module filter.")
  parser.add_argument("--limit", type=int, default=15, help="Max search hits.")
  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

  if args.recommend:
    res = recommend(
        args.recommend,
        os=args.os,
        has_live_session=args.live_session,
        board_objects=args.board_objects,
        solver=args.solver,
    )
  else:
    res = search(
        args.search,
        layer=args.layer,
        solver=args.solver,
        module=args.module,
        limit=args.limit,
    )
  print(json.dumps(res, indent=2))
  return 0 if res.get("ok") else 1


if __name__ == "__main__":
  _rc = main()
  sys.stdout.flush()
  sys.stderr.flush()
  _os._exit(_rc)
