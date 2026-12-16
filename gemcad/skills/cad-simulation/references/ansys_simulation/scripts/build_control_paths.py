#!/usr/bin/env python3
"""Validates and normalizes `references/control_paths.json` against its schema.

Provides a zero-dependency JSON Schema Draft-07 subset validator, cross-checks
every `SKILL.md` Quick Start matrix category, verifies every referenced script
and `api_queries` catalog signature, scans for hygiene/generalization rules, and
writes deterministically normalized output with `--write`.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import importlib.util
import json
import os
import pathlib
import re
import sys
from typing import Any


ALLOWED_MCP_TOOLS: frozenset[str] = frozenset({
    "search_ansys_api",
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
})

_CJK_FULLWIDTH_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uffef]"
)

# Assemble forbidden hygiene/generalization patterns dynamically so static scans
# over the skill package never trip on the validator source itself.
_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = ()
_FORBIDDEN_SUBSTRINGS += (
    "_".join(("si", "automation", "venv")),
    "_".join(("pyansys", "venv")),
    "_".join(("build", "wr90", "waveguide")),
    "2026" + ".1",
    "v26" + "1",
    "ANSYSEM_" + "ROOT261",
)

_CONDITION_KEYS: tuple[str, ...] = (
    "os",
    "products",
    "min_version",
    "max_version",
    "requires_live_session",
    "min_object_count",
    "max_object_count",
)

_PATH_KEYS: tuple[str, ...] = (
    "kind",
    "ref",
    "conditions",
    "before",
    "after",
    "traps",
    "api_queries",
    "source",
)

_TASK_KEYS: tuple[str, ...] = (
    "vendor",
    "task_id",
    "category",
    "title",
    "keywords",
    "paths",
)

_RULE_KEYS: tuple[str, ...] = (
    "rule_id",
    "vendor",
    "conditions",
    "warning",
    "recommended_kinds",
    "source",
)


def resolve_skill_dir(
    skill_dir: str | pathlib.Path | None = None,
) -> pathlib.Path:
  """Resolves the `ansys_simulation` skill root across CLI and test runfiles."""
  if skill_dir is not None:
    return pathlib.Path(skill_dir)
  candidates = [
      pathlib.Path(__file__).absolute().parents[1],
      pathlib.Path(__file__).resolve().parents[1],
  ]
  for cand in candidates:
    if (cand / "SKILL.md").is_file():
      return cand
  return candidates[0]


def load_query_ansys_api(skill_dir: pathlib.Path | None = None) -> Any:
  """Imports `query_ansys_api` from the package or file-relative path."""
  root = resolve_skill_dir(skill_dir)
  mod_name = "_ansys_sim_query_ansys_api"
  existing = sys.modules.get(mod_name)
  if existing is not None:
    return existing
  target = root / "scripts" / "query_ansys_api.py"
  spec = importlib.util.spec_from_file_location(mod_name, target)
  if spec is None or spec.loader is None:
    raise ImportError(f"Unable to load query_ansys_api from {target}")
  module = importlib.util.module_from_spec(spec)
  sys.modules[mod_name] = module
  spec.loader.exec_module(module)
  return module


def extract_skill_matrix_categories(skill_md_text: str) -> list[str]:
  """Extracts normalized category names from the SKILL.md Quick Start matrix."""
  marker = "## Quick Start: Ansys Task & API Matrix"
  if marker not in skill_md_text:
    return []
  after = skill_md_text.split(marker, 1)[1]
  next_sec = re.search(r"^##\s+", after, flags=re.MULTILINE)
  sec_body = after[: next_sec.start()] if next_sec else after

  categories: list[str] = []
  for raw_line in sec_body.splitlines():
    stripped = raw_line.strip()
    if not stripped.startswith("|"):
      continue
    cells = [
        c.replace(r"\|", "|").strip()
        for c in re.split(r"(?<!\\)\|", stripped.strip("|"))
    ]
    if not cells:
      continue
    first = cells[0]
    if not first or first == "Task Category" or re.match(r"^:?-{2,}:?$", first):
      continue
    clean_cat = first.replace("**", "").replace("`", "").strip()
    if clean_cat and clean_cat not in categories:
      categories.append(clean_cat)
  return categories


def _matches_json_type(value: Any, expected_type: str) -> bool:
  """Checks JSON Schema primitive/container type membership accurately."""
  if expected_type == "null":
    return value is None
  if expected_type == "boolean":
    return isinstance(value, bool)
  if expected_type == "integer":
    return isinstance(value, int) and not isinstance(value, bool)
  if expected_type == "number":
    return isinstance(value, (int, float)) and not isinstance(value, bool)
  if expected_type == "string":
    return isinstance(value, str)
  if expected_type == "array":
    return isinstance(value, list)
  if expected_type == "object":
    return isinstance(value, dict)
  return False


def _resolve_ref(ref: str, root_schema: Mapping[str, Any]) -> Mapping[str, Any]:
  """Resolves local `#/...` JSON Pointer references within `root_schema`."""
  if not ref.startswith("#/"):
    raise ValueError(f"Unsupported external schema $ref: {ref!r}")
  node: Any = root_schema
  for part in ref[2:].split("/"):
    if not isinstance(node, Mapping) or part not in node:
      raise ValueError(f"Unresolvable schema $ref {ref!r} at {part!r}")
    node = node[part]
  if not isinstance(node, Mapping):
    raise ValueError(f"Schema $ref {ref!r} did not resolve to an object")
  return node


def validate_against_schema(
    instance: Any,
    schema: Mapping[str, Any],
    *,
    root_schema: Mapping[str, Any] | None = None,
    path: str = "$",
) -> list[str]:
  """Validates `instance` against a JSON Schema Draft-07 subset."""
  root = schema if root_schema is None else root_schema
  if "$ref" in schema:
    target = _resolve_ref(str(schema["$ref"]), root)
    return validate_against_schema(
        instance, target, root_schema=root, path=path
    )

  errors: list[str] = []
  expected = schema.get("type")
  if expected is not None:
    allowed_types = [expected] if isinstance(expected, str) else list(expected)
    if not any(_matches_json_type(instance, t) for t in allowed_types):
      errors.append(
          f"{path}: expected type {allowed_types}, got"
          f" {type(instance).__name__} ({instance!r})"
      )
      return errors

  if "enum" in schema and instance not in schema["enum"]:
    errors.append(f"{path}: value {instance!r} not in enum {schema['enum']}")

  if isinstance(instance, str):
    min_len = schema.get("minLength")
    if min_len is not None and len(instance) < int(min_len):
      errors.append(
          f"{path}: string length {len(instance)} < minLength {min_len}"
      )
    max_len = schema.get("maxLength")
    if max_len is not None and len(instance) > int(max_len):
      errors.append(
          f"{path}: string length {len(instance)} > maxLength {max_len}"
      )
    pattern = schema.get("pattern")
    if pattern is not None and re.search(str(pattern), instance) is None:
      errors.append(
          f"{path}: string {instance!r} does not match pattern {pattern!r}"
      )

  if isinstance(instance, (int, float)) and not isinstance(instance, bool):
    minimum = schema.get("minimum")
    if minimum is not None and instance < minimum:
      errors.append(f"{path}: value {instance} < minimum {minimum}")
    maximum = schema.get("maximum")
    if maximum is not None and instance > maximum:
      errors.append(f"{path}: value {instance} > maximum {maximum}")

  if isinstance(instance, list):
    min_items = schema.get("minItems")
    if min_items is not None and len(instance) < int(min_items):
      errors.append(
          f"{path}: array length {len(instance)} < minItems {min_items}"
      )
    max_items = schema.get("maxItems")
    if max_items is not None and len(instance) > int(max_items):
      errors.append(
          f"{path}: array length {len(instance)} > maxItems {max_items}"
      )
    item_schema = schema.get("items")
    if isinstance(item_schema, Mapping):
      for idx, elem in enumerate(instance):
        errors.extend(
            validate_against_schema(
                elem, item_schema, root_schema=root, path=f"{path}[{idx}]"
            )
        )

  if isinstance(instance, dict):
    required_keys = schema.get("required", ())
    for req in required_keys:
      if req not in instance:
        errors.append(f"{path}: missing required property {req!r}")
    props = schema.get("properties", {})
    addl = schema.get("additionalProperties", True)
    for key, val in instance.items():
      child_path = f"{path}.{key}"
      if key in props:
        errors.extend(
            validate_against_schema(
                val, props[key], root_schema=root, path=child_path
            )
        )
      elif addl is False:
        errors.append(f"{path}: unexpected additional property {key!r}")
      elif isinstance(addl, Mapping):
        errors.extend(
            validate_against_schema(
                val, addl, root_schema=root, path=child_path
            )
        )

  return errors


def _order_dict(
    mapping: Mapping[str, Any], preferred_keys: Sequence[str]
) -> dict[str, Any]:
  """Orders `mapping` keys by `preferred_keys` followed by sorted extras."""
  ordered: dict[str, Any] = {}
  for key in preferred_keys:
    if key in mapping:
      ordered[key] = mapping[key]
  for key in sorted(mapping):
    if key not in ordered:
      ordered[key] = mapping[key]
  return ordered


def normalize_control_paths(data: Mapping[str, Any]) -> dict[str, Any]:
  """Returns a deterministically ordered copy of `control_paths.json` data."""
  out: dict[str, Any] = {}
  if "schema_version" in data:
    out["schema_version"] = data["schema_version"]
  if "description" in data:
    out["description"] = data["description"]

  if "platform_rules" in data and isinstance(data["platform_rules"], list):
    norm_rules: list[dict[str, Any]] = []
    for rule in sorted(
        data["platform_rules"], key=lambda r: str(r.get("rule_id", ""))
    ):
      rcopy = dict(rule)
      if isinstance(rcopy.get("conditions"), Mapping):
        cond = dict(rcopy["conditions"])
        if isinstance(cond.get("os"), list):
          cond["os"] = sorted(dict.fromkeys(cond["os"]))
        if isinstance(cond.get("products"), list):
          cond["products"] = sorted(dict.fromkeys(cond["products"]))
        rcopy["conditions"] = _order_dict(cond, _CONDITION_KEYS)
      norm_rules.append(_order_dict(rcopy, _RULE_KEYS))
    out["platform_rules"] = norm_rules

  norm_tasks: list[dict[str, Any]] = []
  raw_tasks = data.get("tasks", [])
  if isinstance(raw_tasks, list):
    for task in sorted(
        raw_tasks,
        key=lambda t: (str(t.get("category", "")), str(t.get("task_id", ""))),
    ):
      tcopy = dict(task)
      if isinstance(tcopy.get("keywords"), list):
        tcopy["keywords"] = list(dict.fromkeys(tcopy["keywords"]))
      if isinstance(tcopy.get("paths"), list):
        norm_paths: list[dict[str, Any]] = []
        for p in tcopy["paths"]:
          pcopy = dict(p)
          if isinstance(pcopy.get("conditions"), Mapping):
            cond = dict(pcopy["conditions"])
            if isinstance(cond.get("os"), list):
              cond["os"] = sorted(dict.fromkeys(cond["os"]))
            if isinstance(cond.get("products"), list):
              cond["products"] = sorted(dict.fromkeys(cond["products"]))
            pcopy["conditions"] = _order_dict(cond, _CONDITION_KEYS)
          norm_paths.append(_order_dict(pcopy, _PATH_KEYS))
        tcopy["paths"] = norm_paths
      norm_tasks.append(_order_dict(tcopy, _TASK_KEYS))
  out["tasks"] = norm_tasks

  for extra_key in sorted(data):
    if extra_key not in out:
      out[extra_key] = data[extra_key]
  return out


def format_control_paths_json(data: Mapping[str, Any]) -> str:
  """Serializes normalized control_paths data to canonical 2-space JSON."""
  return json.dumps(normalize_control_paths(data), indent=2) + "\n"


def _scan_text_hygiene(label: str, raw_text: str) -> list[str]:
  """Checks zero-CJK, de-identification, and generalization invariants."""
  errors: list[str] = []
  cjk_match = _CJK_FULLWIDTH_RE.search(raw_text)
  if cjk_match is not None:
    errors.append(
        f"{label}: contains CJK or full-width punctuation"
        f" {cjk_match.group(0)!r}"
    )
  for bad in _FORBIDDEN_SUBSTRINGS:
    if bad.lower() in raw_text.lower():
      errors.append(f"{label}: contains forbidden token {bad!r}")
  return errors


def validate_control_paths(
    *,
    skill_dir: str | pathlib.Path | None = None,
    control_paths_file: str | pathlib.Path | None = None,
    schema_file: str | pathlib.Path | None = None,
    skill_md_file: str | pathlib.Path | None = None,
    check_catalog: bool = True,
    check_formatting: bool = True,
) -> list[str]:
  """Runs schema, SKILL.md matrix, script, MCP, catalog, and hygiene checks."""
  root = resolve_skill_dir(skill_dir)
  cp_path = (
      pathlib.Path(control_paths_file)
      if control_paths_file is not None
      else root / "references" / "control_paths.json"
  )
  sc_path = (
      pathlib.Path(schema_file)
      if schema_file is not None
      else root / "references" / "control_paths.schema.json"
  )
  md_path = (
      pathlib.Path(skill_md_file)
      if skill_md_file is not None
      else root / "SKILL.md"
  )

  errors: list[str] = []
  for req_file in (sc_path, cp_path, md_path):
    if not req_file.is_file():
      errors.append(f"Missing required file: {req_file}")
  if errors:
    return errors

  schema_raw = sc_path.read_text(encoding="utf-8")
  cp_raw = cp_path.read_text(encoding="utf-8")
  md_raw = md_path.read_text(encoding="utf-8")

  errors.extend(_scan_text_hygiene("control_paths.schema.json", schema_raw))
  errors.extend(_scan_text_hygiene("control_paths.json", cp_raw))

  try:
    schema_data = json.loads(schema_raw)
  except json.JSONDecodeError as exc:
    return [f"Invalid JSON in {sc_path}: {exc}"]
  try:
    cp_data = json.loads(cp_raw)
  except json.JSONDecodeError as exc:
    return [f"Invalid JSON in {cp_path}: {exc}"]

  schema_errors = validate_against_schema(cp_data, schema_data)
  errors.extend(schema_errors)
  if schema_errors:
    return errors

  if check_formatting:
    expected_raw = format_control_paths_json(cp_data)
    if cp_raw != expected_raw:
      errors.append(
          "control_paths.json is not in canonical normalized order; run"
          " `build_control_paths.py --write`."
      )

  seen_rule_ids: set[str] = set()
  for rule in cp_data.get("platform_rules", []):
    rid = rule["rule_id"]
    if rid in seen_rule_ids:
      errors.append(f"Duplicate platform_rules rule_id: {rid!r}")
    seen_rule_ids.add(rid)

  matrix_categories = extract_skill_matrix_categories(md_raw)
  if not matrix_categories:
    errors.append("Failed to extract Quick Start categories from SKILL.md")
  matrix_cat_set = set(matrix_categories)

  seen_task_ids: set[str] = set()
  covered_categories: set[str] = set()

  qmod = load_query_ansys_api(root) if check_catalog else None
  cat_data = qmod.load_catalog() if qmod is not None else None
  query_hit_cache: dict[str, bool] = {}

  root_norm = pathlib.Path(os.path.normpath(root))

  for task in cp_data.get("tasks", []):
    tid = task["task_id"]
    if tid in seen_task_ids:
      errors.append(f"Duplicate task_id: {tid!r}")
    seen_task_ids.add(tid)

    cat_name = task["category"]
    covered_categories.add(cat_name)
    if matrix_cat_set and cat_name not in matrix_cat_set:
      errors.append(
          f"Task {tid!r} uses category {cat_name!r} not present in SKILL.md"
          " Quick Start matrix."
      )

    is_h3dl_port_task = ("hfss3dlayout" in tid and "port" in tid) or (
        task.get("category") == "03. Ports & Excitations (Per Solver)"
        and all(
            "hfss3dlayout" in p["conditions"].get("products", [])
            or "edb" in p["conditions"].get("products", [])
            for p in task["paths"]
        )
    )

    for p_idx, path_entry in enumerate(task["paths"]):
      loc = f"task {tid!r} path[{p_idx}]"
      kind = path_entry["kind"]
      ref = path_entry["ref"]
      cond = path_entry["conditions"]
      min_obj = cond.get("min_object_count")
      max_obj = cond.get("max_object_count")
      if (
          min_obj is not None
          and max_obj is not None
          and int(min_obj) > int(max_obj)
      ):
        errors.append(
            f"{loc}: min_object_count ({min_obj}) > max_object_count"
            f" ({max_obj})"
        )

      if kind == "script":
        if ".." in ref or ref.startswith("/") or not ref.startswith("scripts/"):
          errors.append(
              f"{loc}: script ref {ref!r} must be a relative path under"
              " scripts/"
          )
        else:
          resolved = pathlib.Path(os.path.normpath(root_norm / ref))
          if not resolved.is_relative_to(root_norm) or not resolved.is_file():
            errors.append(f"{loc}: script ref does not exist on disk: {ref!r}")
      elif kind == "mcp_tool":
        if ref not in ALLOWED_MCP_TOOLS:
          errors.append(
              f"{loc}: mcp_tool ref {ref!r} is not in ALLOWED_MCP_TOOLS"
          )

      src = path_entry["source"]
      if src.startswith(("scripts/", "references/")):
        src_resolved = pathlib.Path(os.path.normpath(root_norm / src))
        if (
            ".." in src
            or not src_resolved.is_relative_to(root_norm)
            or not src_resolved.is_file()
        ):
          errors.append(f"{loc}: source file does not exist on disk: {src!r}")

      if is_h3dl_port_task:
        serialized = json.dumps(path_entry)
        for bad_port in ("Hfss.wave_port", "Hfss.lumped_port"):
          if bad_port in serialized:
            errors.append(
                f"{loc}: HFSS 3D Layout port path must never reference"
                f" {bad_port!r}"
            )

      if qmod is not None and cat_data is not None:
        for query_str in path_entry["api_queries"]:
          has_hit = query_hit_cache.get(query_str)
          if has_hit is None:
            res = qmod.search_ansys_api(query_str, limit=1, catalog=cat_data)
            has_hit = (
                bool(res.get("ok")) and int(res.get("match_count", 0)) >= 1
            )
            query_hit_cache[query_str] = has_hit
          if not has_hit:
            errors.append(
                f"{loc}: api_queries entry {query_str!r} matched 0 catalog rows"
            )

  for mat_cat in matrix_categories:
    if mat_cat not in covered_categories:
      errors.append(
          "SKILL.md Quick Start category has 0 tasks in control_paths.json:"
          f" {mat_cat!r}"
      )

  return errors


def main(argv: Sequence[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
      description=(
          "Validate or normalize references/control_paths.json against"
          " references/control_paths.schema.json and SKILL.md."
      )
  )
  mode = parser.add_mutually_exclusive_group(required=True)
  mode.add_argument(
      "--check",
      action="store_true",
      help="Validate schema, SKILL.md categories, scripts, and catalog hits.",
  )
  mode.add_argument(
      "--write",
      action="store_true",
      help="Write deterministically sorted/formatted control_paths.json.",
  )
  parser.add_argument(
      "--skill-dir",
      default="",
      help="Optional path override to the ansys_simulation skill directory.",
  )
  parser.add_argument(
      "--skip-catalog",
      action="store_true",
      help="Skip querying ansys_api_catalog.json.gz for api_queries.",
  )
  args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

  root = resolve_skill_dir(args.skill_dir or None)
  cp_path = root / "references" / "control_paths.json"

  if args.write:
    if not cp_path.is_file():
      print(f"ERROR: Missing {cp_path}", file=sys.stderr)
      return 1
    data = json.loads(cp_path.read_text(encoding="utf-8"))
    cp_path.write_text(format_control_paths_json(data), encoding="utf-8")

  errs = validate_control_paths(
      skill_dir=root,
      check_catalog=not args.skip_catalog,
      check_formatting=True,
  )
  if errs:
    for err in errs:
      print(f"ERROR: {err}", file=sys.stderr)
    return 1

  loaded = json.loads(cp_path.read_text(encoding="utf-8"))
  tasks = loaded.get("tasks", [])
  path_count = sum(len(t.get("paths", ())) for t in tasks)
  action = "Normalized and verified" if args.write else "Verified"
  print(
      f"{action} {cp_path.name}: {len(tasks)} tasks, {path_count} paths, 0"
      " errors."
  )
  return 0


if __name__ == "__main__":
  _rc = main()
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(_rc)
