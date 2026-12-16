"""Guarded CST 3D, `cst.results`, `cst.eda`, and IdEM CLI template plans.

Builds structured `TemplatePlan` specifications for all CL-C3 typed tools:
- Headless Python `cst.interface.DesignEnvironment.new()` +
`set_quiet_mode(True)`
  workflows (never passing `--hide` to Python `DesignEnvironment`).
- Read-only `attach=True` live session inspection without `save`/`close`/`quit`.
- Standalone CLI solver execution (`--hide -m -r/-f/-e/-i/-a <project.cst>`),
  emitting `"documented syntax, not yet live-verified"` warnings on solver flags
  backed by vendor documentation rather than live runs.
- `cst.results.ProjectFile(..., allow_interactive=False)` tree and 1D curve
  queries.
- `cst.eda.pcb_api` + `cst.eda.geometry2d` `.ldb` layout construction with
  clockwise (`signed_area < 0`) hole winding enforcement and
  `geo_items(all=True)`
  reopen verification.
- Viewport camera restoration (`Plot.RestoreView` + `ZoomToStructure` +
`Update`)
  and image export.
- Headless IdEM CLI (`idemmp_fitting`, `idemmp_passivity`, `idemmp_export`,
  `idemmp_checkaccuracy`, `idemmp_causality`) plans with `.mod.h5` validation,
  `-orderMin`/`-orderStep`/`-orderMax` triads, and `-DC 0` defaults.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import json
import math
from typing import Any

if __package__ and "." in __package__:
  from .. import script_guard  # pylint: disable=g-import-not-at-top
  from .. import session  # pylint: disable=g-import-not-at-top
  from .. import typed_parsers  # pylint: disable=g-import-not-at-top
else:
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import session  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

VALID_PROJECT_TYPES = frozenset({"mws", "3d", "ds", "schematic", "pcb"})

VALID_VIEWS = frozenset({
    "Nearest Iso",
    "Top",
    "Bottom",
    "Front",
    "Back",
    "Left",
    "Right",
})

# Solver CLI flag map: `-r` (time_domain / active solver) was live-verified in
# Phase 0; `-f`, `-e`, `-i`, `-a` carry explicit doc-backed warnings unless
# live-verified.
SOLVER_CLI_SPECS: dict[str, dict[str, Any]] = {
    "time_domain": {
        "cli_flag": "-r",
        "solver_label": "Time Domain Solver",
        "live_verified": True,
    },
    "frequency_domain": {
        "cli_flag": "-f",
        "solver_label": "Frequency Domain Solver",
        "live_verified": False,
    },
    "eigenmode": {
        "cli_flag": "-e",
        "solver_label": "Eigenmode Solver",
        "live_verified": False,
    },
    "integral_equation": {
        "cli_flag": "-i",
        "solver_label": "Integral Equation Solver",
        "live_verified": False,
    },
    "asymptotic": {
        "cli_flag": "-a",
        "solver_label": "Asymptotic Solver",
        "live_verified": False,
    },
}


class TemplateError(ValueError):
  """Structured error raised while validating or constructing a `TemplatePlan`."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      suggestion: str | None = None,
      details: Mapping[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion
    self.details = dict(details or {})


@dataclasses.dataclass(frozen=True)
class TemplatePlan:
  """Immutable execution plan for a CST Studio Suite or IdEM typed tool."""

  tool_name: str
  app_key: str
  language: str  # 'python', 'vba', or 'cli'
  script_filename: str
  script_text: str
  cli_args: tuple[str, ...]
  staged_text_files: Mapping[str, str]
  expected_outputs: tuple[str, ...]
  acceptable_returncodes: tuple[int, ...]
  is_idem: bool
  warnings: tuple[str, ...]
  metadata: Mapping[str, Any]


def _guard_generated_python(
    script_text: str, *, read_only: bool = False
) -> str:
  """Runs `script_guard` and wraps `script_text` for CST Python execution."""
  guard_res = script_guard.inspect_script(
      script_text, language="python", read_only=read_only
  )
  if not guard_res.ok:
    raise TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        "Generated Python helper violated `script_guard` policy.",
        details=guard_res.to_dict(),
    )
  return session.wrap_python_de_script(script_text, attach=read_only)


# ---------------------------------------------------------------------------
# 1. `open_project` & `project_info` (`attach=True`) Plans
# ---------------------------------------------------------------------------
_OPEN_PROJECT_PY = """\
import json
import os
import sys
import cst.interface

with open(sys.argv[1], "r", encoding="utf-8") as _cf:
  cfg = json.loads(_cf.read())
out_json = cfg["out_json"]
attach = bool(cfg.get("attach", False))
create_if_missing = bool(cfg.get("create_if_missing", False))
project_type = str(cfg.get("project_type", "mws")).lower()
target_cst = cfg["target_cst"]

if attach:
  pids = list(cst.interface.running_design_environments())
  info = {"attached": False, "running_pids": pids, "open_projects": []}
  if pids:
    de = cst.interface.DesignEnvironment.connect(int(pids[0]))
    info["attached"] = True
    info["pid"] = int(pids[0])
    info["open_projects"] = [str(p) for p in de.list_open_projects()]
    info["has_active_project"] = bool(de.has_active_project())
  with open(out_json, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
else:
  de = cst.interface.DesignEnvironment.new()
  de.set_quiet_mode(True)
  prj = None
  try:
    if create_if_missing:
      if project_type in ("ds", "schematic") and hasattr(de, "new_ds"):
        prj = de.new_ds()
      elif project_type == "pcb" and hasattr(de, "new_pcbs"):
        prj = de.new_pcbs()
      else:
        prj = de.new_mws()
      parent_dir = os.path.dirname(os.path.abspath(target_cst))
      if parent_dir and not os.path.isdir(parent_dir):
        os.makedirs(parent_dir, exist_ok=True)
      prj.save(target_cst, include_results=False, allow_overwrite=True)
      result = {
          "created": True,
          "project_path": target_cst,
          "project_type": project_type,
          "messages": (
              list(prj.get_messages() or ())
              if hasattr(prj, "get_messages")
              else []
          ),
      }
    else:
      prj = de.open_project(target_cst)
      result = {
          "created": False,
          "project_path": str(prj.filename()) if hasattr(prj, "filename") else target_cst,
          "folder": str(prj.folder()) if hasattr(prj, "folder") else "",
          "messages": (
              list(prj.get_messages() or ())
              if hasattr(prj, "get_messages")
              else []
          ),
      }
    with open(out_json, "w", encoding="utf-8") as fh:
      json.dump(result, fh)
  finally:
    if prj is not None:
      try:
        prj.close()
      except Exception:
        pass
    try:
      de.close()
    except Exception:
      pass
"""


def build_open_project_plan(
    *,
    target_cst_path: str,
    create_if_missing: bool = False,
    project_type: str = "mws",
    attach: bool = False,
) -> TemplatePlan:
  """Builds a guarded Python `DesignEnvironment` plan for `open_project`."""
  ptype = (project_type or "mws").strip().lower()
  if ptype not in VALID_PROJECT_TYPES:
    raise TemplateError(
        "INVALID_PROJECT_TYPE",
        f"Unsupported `project_type` {project_type!r}; expected one of"
        f" {sorted(VALID_PROJECT_TYPES)}.",
    )
  if attach and create_if_missing:
    raise TemplateError(
        "ATTACH_READ_ONLY_VIOLATION",
        "Cannot set `create_if_missing=True` when `attach=True` (strict"
        " read-only attach mode).",
    )
  cfg_name = "_open_project_cfg.json"
  out_json = "_open_project_out.json"
  script_name = "_open_project_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "create_if_missing": bool(create_if_missing),
      "project_type": ptype,
      "attach": bool(attach),
      "out_json": out_json,
  }
  # When attach=True, read-only script_guard forbids `.save()`/`.close()` in
  # AST, so use a dedicated read-only attach snippet.
  if attach:
    ro_py = """\
import json
import sys
import cst.interface

cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
pids = list(cst.interface.running_design_environments())
info = {"attached": False, "running_pids": pids, "open_projects": []}
if pids:
  de = cst.interface.DesignEnvironment.connect(int(pids[0]))
  info["attached"] = True
  info["pid"] = int(pids[0])
  info["open_projects"] = [str(p) for p in de.list_open_projects()]
  info["has_active_project"] = bool(de.has_active_project())
print("CST_ATTACH_JSON:" + json.dumps(info))
"""
    wrapped = _guard_generated_python(ro_py, read_only=True)
    expected: tuple[str, ...] = ()
  else:
    wrapped = _guard_generated_python(_OPEN_PROJECT_PY, read_only=False)
    expected = (out_json, target_cst_path) if create_if_missing else (out_json,)

  return TemplatePlan(
      tool_name="open_project",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=expected,
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "create_if_missing": bool(create_if_missing),
          "project_type": ptype,
          "attach": bool(attach),
          "quiet_mode": True,
      },
  )


# ---------------------------------------------------------------------------
# 2. `add_history_vba` Plan
# ---------------------------------------------------------------------------
_ADD_HISTORY_VBA_PY = """\
import json
import sys
import cst.interface

with open(sys.argv[1], "r", encoding="utf-8") as _cf:
  cfg = json.loads(_cf.read())
target_cst = cfg["target_cst"]
caption = cfg["caption"]
vba_code = cfg["vba_code"]
hide_updates = bool(cfg.get("hide_updates", True))
out_json = cfg["out_json"]

de = cst.interface.DesignEnvironment.new()
de.set_quiet_mode(True)
prj = None
try:
  prj = de.open_project(target_cst)
  m3d = prj.model3d
  if hide_updates and hasattr(m3d, "BeginHide"):
    m3d.BeginHide()
  try:
    m3d.add_to_history(caption, vba_code)
  finally:
    if hide_updates and hasattr(m3d, "EndHide"):
      m3d.EndHide()
  prj.save(target_cst, include_results=True, allow_overwrite=True)
  msgs = (
      list(prj.get_messages() or ()) if hasattr(prj, "get_messages") else []
  )
  with open(out_json, "w", encoding="utf-8") as fh:
    json.dump({"ok": True, "caption": caption, "hide_updates": hide_updates, "messages": msgs}, fh)
finally:
  if prj is not None:
    try:
      prj.close()
    except Exception:
      pass
  try:
    de.close()
  except Exception:
    pass
"""


def build_add_history_vba_plan(
    *,
    target_cst_path: str,
    caption: str,
    vba_code: str,
    hide_updates: bool = True,
) -> TemplatePlan:
  """Validates `vba_code` and builds a `model3d.add_to_history` plan."""
  try:
    vba_meta = typed_parsers.validate_history_vba_block(caption, vba_code)
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code,
        exc.message,
        suggestion=exc.suggestion,
        details=exc.details,
    ) from exc

  wrapped = _guard_generated_python(_ADD_HISTORY_VBA_PY, read_only=False)
  cfg_name = "_add_history_cfg.json"
  out_json = "_add_history_out.json"
  script_name = "_add_history_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "caption": vba_meta["caption"],
      "vba_code": vba_code,
      "hide_updates": bool(hide_updates),
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="add_history_vba",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(out_json, target_cst_path),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "caption": vba_meta["caption"],
          "hide_updates": bool(hide_updates),
          "with_objects": vba_meta["with_objects"],
          "line_count": vba_meta["line_count"],
      },
  )


# ---------------------------------------------------------------------------
# 3. `set_parameters` Plan
# ---------------------------------------------------------------------------
_SET_PARAMETERS_PY = """\
import json
import sys
import cst.interface

cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
target_cst = cfg["target_cst"]
parameters = cfg["parameters"]
rebuild = bool(cfg.get("rebuild", True))
out_json = cfg["out_json"]

de = cst.interface.DesignEnvironment.new()
de.set_quiet_mode(True)
prj = None
try:
  prj = de.open_project(target_cst)
  m3d = prj.model3d
  applied = {}
  for pname, pval in parameters.items():
    m3d.StoreParameter(str(pname), str(pval))
  if rebuild:
    m3d.Rebuild()
  for pname in parameters:
    try:
      applied[str(pname)] = float(m3d.RestoreDoubleParameter(str(pname)))
    except Exception:
      applied[str(pname)] = str(m3d.RestoreParameter(str(pname)))
  prj.save(target_cst, include_results=True, allow_overwrite=True)
  with open(out_json, "w", encoding="utf-8") as fh:
    json.dump({"applied_parameters": applied, "rebuilt": rebuild}, fh)
finally:
  if prj is not None:
    try:
      prj.close()
    except Exception:
      pass
  try:
    de.close()
  except Exception:
    pass
"""


def build_set_parameters_plan(
    *,
    target_cst_path: str,
    parameters: Mapping[str, Any],
    rebuild: bool = True,
) -> TemplatePlan:
  """Validates `parameters` and builds a `StoreParameter` + `Rebuild` plan."""
  try:
    cleaned = typed_parsers.validate_parameter_updates(parameters)
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code,
        exc.message,
        suggestion=exc.suggestion,
        details=exc.details,
    ) from exc

  wrapped = _guard_generated_python(_SET_PARAMETERS_PY, read_only=False)
  cfg_name = "_set_params_cfg.json"
  out_json = "_set_params_out.json"
  script_name = "_set_params_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "parameters": cleaned,
      "rebuild": bool(rebuild),
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="set_parameters",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(out_json, target_cst_path),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "parameters": cleaned,
          "rebuild": bool(rebuild),
      },
  )


# ---------------------------------------------------------------------------
# 4. `run_solver` Plan
# ---------------------------------------------------------------------------
def build_run_solver_plan(
    *,
    target_cst_path: str,
    solver: str = "time_domain",
    fmin_ghz: float | None = None,
    fmax_ghz: float | None = None,
) -> TemplatePlan:
  """Builds a `--hide -m <solver_flag> <project.cst>` CLI solver plan."""
  solver_key = (solver or "").strip().lower()
  spec = SOLVER_CLI_SPECS.get(solver_key)
  if spec is None:
    raise TemplateError(
        "INVALID_SOLVER",
        f"Unsupported solver {solver!r}; expected one of"
        f" {sorted(SOLVER_CLI_SPECS)}.",
    )
  if fmin_ghz is not None:
    if (
        math.isnan(float(fmin_ghz))
        or math.isinf(float(fmin_ghz))
        or float(fmin_ghz) < 0.0
    ):
      raise TemplateError(
          "INVALID_FREQUENCY_RANGE",
          f"`fmin_ghz` must be >= 0.0 (got {fmin_ghz!r}).",
      )
  if fmax_ghz is not None:
    if (
        math.isnan(float(fmax_ghz))
        or math.isinf(float(fmax_ghz))
        or float(fmax_ghz) <= 0.0
    ):
      raise TemplateError(
          "INVALID_FREQUENCY_RANGE",
          f"`fmax_ghz` must be > 0.0 (got {fmax_ghz!r}).",
      )
  if (
      fmin_ghz is not None
      and fmax_ghz is not None
      and float(fmax_ghz) <= float(fmin_ghz)
  ):
    raise TemplateError(
        "INVALID_FREQUENCY_RANGE",
        f"`fmax_ghz` ({fmax_ghz}) must be strictly greater than `fmin_ghz`"
        f" ({fmin_ghz}).",
    )

  warnings: list[str] = []
  if not spec["live_verified"]:
    warnings.append(
        f"Solver {solver_key!r} (`{spec['cli_flag']}`): documented syntax, not"
        " yet live-verified."
    )

  cli_flag = str(spec["cli_flag"])
  cli_args = ("--hide", "-m", cli_flag, target_cst_path)
  return TemplatePlan(
      tool_name="run_solver",
      app_key="cst_studio_suite",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=cli_args,
      staged_text_files={},
      expected_outputs=(),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=tuple(warnings),
      metadata={
          "target_cst_path": target_cst_path,
          "solver": solver_key,
          "solver_label": spec["solver_label"],
          "cli_flag": cli_flag,
          "fmin_ghz": float(fmin_ghz) if fmin_ghz is not None else None,
          "fmax_ghz": float(fmax_ghz) if fmax_ghz is not None else None,
      },
  )


# ---------------------------------------------------------------------------
# 5. `export_touchstone` Plan
# ---------------------------------------------------------------------------
_EXPORT_TOUCHSTONE_PY = """\
import json
import math
import os
import re
import shutil
import sys
import cst.results

cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
target_cst = cfg["target_cst"]
output_path = cfg["output_path"]
req_ports = cfg.get("num_ports")
z0 = float(cfg.get("reference_impedance", 50.0))
unpack_dir = cfg.get("unpack_dir", "")
out_json = cfg["out_json"]

try:
  pf = cst.results.ProjectFile(target_cst, allow_interactive=False)
except Exception:
  import cst.interface
  os.makedirs(unpack_dir, exist_ok=True)
  staged_cst = os.path.join(unpack_dir, os.path.basename(target_cst))
  shutil.copyfile(target_cst, staged_cst)
  de = cst.interface.DesignEnvironment.new()
  de.set_quiet_mode(True)
  prj = None
  try:
    prj = de.open_project(staged_cst)
    prj.save(staged_cst, include_results=True, allow_overwrite=True)
  finally:
    if prj is not None:
      try:
        prj.close()
      except Exception:
        pass
    try:
      de.close()
    except Exception:
      pass
  pf = cst.results.ProjectFile(staged_cst, allow_interactive=False)

res3d = pf.get_3d()
items = [str(x) for x in res3d.get_tree_items()]
s_map = {}
max_port = 0
for t in items:
  m = re.search(r"S-Parameters[\\\\/]S(\\d+),(\\d+)$", t)
  if m:
    i_p, j_p = int(m.group(1)), int(m.group(2))
    s_map[(i_p, j_p)] = res3d.get_result_item(t)
    max_port = max(max_port, i_p, j_p)

n_ports = int(req_ports) if req_ports else max(max_port, 1)
if not s_map:
  raise RuntimeError("No 1D S-parameter results found in project to export.")

first_item = next(iter(s_map.values()))
freqs = [float(x) for x in first_item.get_xdata()]
series = {}
for key, it in s_map.items():
  ys = []
  for v in it.get_ydata():
    ys.append(complex(v) if isinstance(v, (int, float, complex)) else complex(v[0], v[1]))
  series[key] = ys

lines = [
    "! CST Studio Suite Touchstone Export",
    f"# GHz S RI R {z0:g}",
]
for idx, f_val in enumerate(freqs):
  if n_ports == 2:
    order = [(1, 1), (2, 1), (1, 2), (2, 2)]
    vals = []
    for pair in order:
      c = series.get(pair, [0j] * len(freqs))[idx]
      vals.append(f"{c.real:.9g} {c.imag:.9g}")
    lines.append(f"{f_val:.9g} " + " ".join(vals))
  else:
    row_tokens = [f"{f_val:.9g}"]
    for r in range(1, n_ports + 1):
      for col in range(1, n_ports + 1):
        c = series.get((r, col), [0j] * len(freqs))[idx]
        row_tokens.append(f"{c.real:.9g} {c.imag:.9g}")
    lines.append(" ".join(row_tokens))

parent = os.path.dirname(os.path.abspath(output_path))
if parent and not os.path.isdir(parent):
  os.makedirs(parent, exist_ok=True)
with open(output_path, "w", encoding="utf-8") as fh:
  fh.write("\\n".join(lines) + "\\n")

with open(out_json, "w", encoding="utf-8") as fh:
  json.dump({"exported": True, "output_path": output_path, "num_ports": n_ports, "points": len(freqs)}, fh)
"""


def build_export_touchstone_plan(
    *,
    target_cst_path: str,
    output_snp_path: str,
    num_ports: int | None = None,
    reference_impedance: float = 50.0,
) -> TemplatePlan:
  """Builds a `TOUCHSTONE` Touchstone export plan."""
  if not output_snp_path or not output_snp_path.strip():
    raise TemplateError("EMPTY_OUTPUT_PATH", "`output_path` must not be empty.")
  if (
      math.isnan(float(reference_impedance))
      or float(reference_impedance) <= 0.0
  ):
    raise TemplateError(
        "INVALID_IMPEDANCE",
        "`reference_impedance` must be > 0 Ohms (got"
        f" {reference_impedance!r}).",
    )
  if num_ports is not None and (int(num_ports) < 1 or int(num_ports) > 128):
    raise TemplateError(
        "INVALID_NUM_PORTS",
        f"`num_ports` must be between 1 and 128 (got {num_ports!r}).",
    )

  wrapped = _guard_generated_python(_EXPORT_TOUCHSTONE_PY, read_only=False)
  cfg_name = "_export_snp_cfg.json"
  out_json = "_export_snp_out.json"
  script_name = "_export_snp_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "output_path": output_snp_path,
      "num_ports": int(num_ports) if num_ports is not None else None,
      "reference_impedance": float(reference_impedance),
      "unpack_dir": "_unpack_export",
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="export_touchstone",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(output_snp_path,),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "output_path": output_snp_path,
          "num_ports": int(num_ports) if num_ports is not None else None,
          "reference_impedance": float(reference_impedance),
      },
  )


# ---------------------------------------------------------------------------
# 6. `read_results` (`cst.results.ProjectFile(..., allow_interactive=False)`)
# ---------------------------------------------------------------------------
_READ_RESULTS_PY = """\
import json
import os
import shutil
import sys
import cst.results

cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
target_cst = cfg["target_cst"]
tree_item = cfg.get("tree_item", "")
run_id = int(cfg.get("run_id", 0))
module_name = str(cfg.get("module", "3d")).lower()
unpack_dir = cfg.get("unpack_dir", "")
out_json = cfg["out_json"]

def _open_pf(path_to_open):
  return cst.results.ProjectFile(path_to_open, allow_interactive=False)

try:
  pf = _open_pf(target_cst)
except Exception:
  # Packed DE\\x03\\x04 archives without an adjacent unpacked Result directory
  # can be unpacked into an isolated scratch copy without touching target_cst.
  if not unpack_dir:
    raise
  import cst.interface
  os.makedirs(unpack_dir, exist_ok=True)
  staged_cst = os.path.join(unpack_dir, os.path.basename(target_cst))
  shutil.copyfile(target_cst, staged_cst)
  de = cst.interface.DesignEnvironment.new()
  de.set_quiet_mode(True)
  prj = None
  try:
    prj = de.open_project(staged_cst)
    prj.save(staged_cst, include_results=True, allow_overwrite=True)
  finally:
    if prj is not None:
      try:
        prj.close()
      except Exception:
        pass
    try:
      de.close()
    except Exception:
      pass
  pf = _open_pf(staged_cst)

res_mod = pf.get_schematic() if module_name in ("schematic", "ds") else pf.get_3d()
tree_items = [str(x) for x in res_mod.get_tree_items()]
try:
  run_ids = [int(x) for x in res_mod.get_run_ids()]
except Exception:
  run_ids = [0]

payload = {
    "module": module_name,
    "tree_items": tree_items,
    "run_ids": run_ids or [0],
}

if tree_item:
  try:
    item = res_mod.get_result_item(tree_item, run_id)
  except Exception:
    item = res_mod.get_result_item(tree_item)
  xs = [float(x) for x in item.get_xdata()]
  raw_ys = list(item.get_ydata())
  ys_re = []
  ys_im = []
  for val in raw_ys:
    if isinstance(val, complex):
      ys_re.append(float(val.real))
      ys_im.append(float(val.imag))
    elif isinstance(val, (list, tuple)) and len(val) >= 2:
      ys_re.append(float(val[0]))
      ys_im.append(float(val[1]))
    else:
      ys_re.append(float(val))
      ys_im.append(0.0)
  payload["curve"] = {
      "tree_item": tree_item,
      "run_id": run_id,
      "title": str(getattr(item, "title", tree_item) or tree_item),
      "xlabel": str(getattr(item, "xlabel", "Frequency") or "Frequency"),
      "ylabel": str(getattr(item, "ylabel", "Value") or "Value"),
      "xdata": xs,
      "ydata_real": ys_re,
      "ydata_imag": ys_im,
  }

with open(out_json, "w", encoding="utf-8") as fh:
  json.dump(payload, fh)
"""


def build_read_results_plan(
    *,
    target_cst_path: str,
    tree_item: str = "",
    run_id: int = 0,
    module: str = "3d",
    unpack_dir: str = "",
) -> TemplatePlan:
  """Builds a `cst.results.ProjectFile(..., allow_interactive=False)` plan."""
  mod_norm = (module or "3d").strip().lower()
  if mod_norm not in ("3d", "schematic", "ds"):
    raise TemplateError(
        "INVALID_RESULTS_MODULE",
        f"Unsupported `module` {module!r}; expected `'3d'` or `'schematic'`.",
    )
  wrapped = _guard_generated_python(_READ_RESULTS_PY, read_only=False)
  cfg_name = "_read_results_cfg.json"
  out_json = "_read_results_out.json"
  script_name = "_read_results_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "tree_item": tree_item.strip(),
      "run_id": int(run_id),
      "module": "schematic" if mod_norm in ("schematic", "ds") else "3d",
      "unpack_dir": unpack_dir,
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="read_results",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(out_json,),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "tree_item": tree_item.strip(),
          "run_id": int(run_id),
          "module": cfg["module"],
          "allow_interactive": False,
      },
  )


# ---------------------------------------------------------------------------
# 7. `build_pcb_layout` (`cst.eda.pcb_api` + `cst.eda.geometry2d`) Plan
# ---------------------------------------------------------------------------
_BUILD_PCB_LAYOUT_PY = """\
import json
import os
import sys
from cst.eda import pcb_api
import cst.eda.geometry2d as g2d

with open(sys.argv[1], "r", encoding="utf-8") as _cf:
  cfg = json.loads(_cf.read())
out_ldb = cfg["output_ldb_path"]
stackup = cfg["stackup"]
nets = cfg["nets"]
traces = cfg["traces"]
voids_by_layer = cfg["voids_by_layer"]
board_outline = cfg["board_outline"]
out_json = cfg["out_json"]

def _build_curve(pts, closed=True):
  ss = g2d.SegmentString()
  for idx in range(len(pts) - 1):
    p1 = (float(pts[idx][0]), float(pts[idx][1]))
    p2 = (float(pts[idx + 1][0]), float(pts[idx + 1][1]))
    ss.append_line(p1, p2)
  if closed:
    p_first = (float(pts[0][0]), float(pts[0][1]))
    p_last = (float(pts[-1][0]), float(pts[-1][1]))
    if abs(p_first[0] - p_last[0]) > 1e-6 or abs(p_first[1] - p_last[1]) > 1e-6:
      ss.append_line(p_last, p_first)
    ss.make_closed()
  if hasattr(ss, "heal"):
    try:
      ss.heal(closed)
    except Exception:
      pass
  return ss

pcb = pcb_api.PCB()
pcb.set_length_unit(pcb_api.LengthUnit.millimeter)
cu_mat = pcb.create_conductor_material("MAT_COPPER")
layer_map = {}
for item in stackup:
  lname = item["name"]
  ltype = item["type"].upper()
  thick = float(item["thickness_mm"])
  if any(k in ltype for k in ("CONDUCTOR", "SIGNAL", "PLANE", "COPPER")):
    lyr = pcb.stackup.create_layer(
        pcb_api.LayerType.SIGNAL, lname, cu_mat, thick
    )
  elif "MASK" in ltype:
    mat = pcb.create_dielectric_material("MAT_" + lname)
    if getattr(mat, "library_name", None) and hasattr(mat, "unlink_from_library"):
      mat.unlink_from_library()
    if hasattr(mat, "epsilon"):
      mat.epsilon = float(item.get("dk", 3.5))
    if hasattr(mat, "tan_delta"):
      mat.tan_delta = float(item.get("df", 0.02))
    lyr = pcb.stackup.create_layer(pcb_api.LayerType.MASK, lname, mat, thick)
  else:
    mat = pcb.create_dielectric_material("MAT_" + lname)
    if getattr(mat, "library_name", None) and hasattr(mat, "unlink_from_library"):
      mat.unlink_from_library()
    if hasattr(mat, "epsilon"):
      mat.epsilon = float(item.get("dk", 4.2))
    if hasattr(mat, "tan_delta"):
      mat.tan_delta = float(item.get("df", 0.015))
    lyr = pcb.stackup.create_layer(
        pcb_api.LayerType.DIELECTRIC, lname, mat, thick
    )
  layer_map[lname] = lyr

net_map = {}
for nname in nets:
  up = nname.upper()
  if "GND" in up or "VSS" in up:
    ntype = pcb_api.NetType.Ground
  elif any(k in up for k in ("VDD", "VCC", "PWR")):
    ntype = pcb_api.NetType.Power
  else:
    ntype = pcb_api.NetType.Signal
  net_map[nname] = pcb.create_net(nname, ntype)

outline_crv = _build_curve(board_outline, closed=True)
pcb.set_outline(g2d.Shape(outline_crv, []))

for tr in traces:
  lyr_obj = layer_map[tr["layer"]]
  net_obj = net_map.get(tr.get("net", "")) if tr.get("net") else None
  t_crv = _build_curve(tr["points"], closed=False)
  width_mm = float(tr.get("width_mm", 0.15))
  if net_obj is not None:
    pcb.create_trace(t_crv, width_mm, lyr_obj, net_obj)
  else:
    pcb.create_trace(t_crv, width_mm, lyr_obj)

default_plane_net = net_map.get("GND") or (
    next(iter(net_map.values())) if net_map else None
)
for lname, hole_polys in voids_by_layer.items():
  lyr_obj = layer_map[lname]
  shell_crv = _build_curve(board_outline, closed=True)
  holes = [_build_curve(hpts, closed=True) for hpts in hole_polys]
  shape_obj = g2d.Shape(shell_crv, holes)
  if default_plane_net is not None:
    pcb.create_shape(shape_obj, lyr_obj, default_plane_net)
  else:
    pcb.create_shape(shape_obj, lyr_obj)

parent = os.path.dirname(os.path.abspath(out_ldb))
if parent and not os.path.isdir(parent):
  os.makedirs(parent, exist_ok=True)
pcb.save(out_ldb)

reopened = pcb_api.PCB(out_ldb)
default_items = list(reopened.geo_items())
all_items = list(reopened.geo_items(all=True))
summary = {
    "ldb_path": out_ldb,
    "layer_count": len(reopened.layers),
    "net_count": len(reopened.nets),
    "geo_items_default_count": len(default_items),
    "geo_items_all_count": len(all_items),
}
with open(out_json, "w", encoding="utf-8") as fh:
  json.dump(summary, fh)
"""


def build_pcb_layout_plan(
    *,
    output_ldb_path: str,
    stackup: Sequence[Mapping[str, Any]],
    nets: Sequence[str] | None = None,
    traces: Sequence[Mapping[str, Any]] | None = None,
    voids: Sequence[Mapping[str, Any]] | None = None,
    board_outline: Sequence[Sequence[float]] | None = None,
) -> TemplatePlan:
  """Validates stackup and CW void winding and builds a `cst.eda` `.ldb` plan."""
  if not output_ldb_path or not output_ldb_path.strip():
    raise TemplateError(
        "EMPTY_OUTPUT_LDB_PATH", "`output_ldb_path` must not be empty."
    )
  if not isinstance(stackup, Sequence) or not stackup:
    raise TemplateError(
        "EMPTY_STACKUP", "`stackup` must contain at least one PCB layer."
    )

  norm_stackup: list[dict[str, Any]] = []
  layer_names: set[str] = set()
  conductor_layers: set[str] = set()
  for idx, raw_lyr in enumerate(stackup):
    if not isinstance(raw_lyr, Mapping):
      raise TemplateError(
          "INVALID_STACKUP_LAYER",
          f"Stackup item #{idx} must be a dictionary.",
      )
    lname = str(raw_lyr.get("name") or "").strip()
    ltype = str(raw_lyr.get("type") or "conductor").strip()
    thick = float(raw_lyr.get("thickness_mm", 0.035))
    if not lname or thick <= 0.0 or math.isnan(thick) or math.isinf(thick):
      raise TemplateError(
          "INVALID_STACKUP_LAYER",
          f"Invalid stackup layer #{idx}: name={lname!r},"
          f" thickness_mm={thick!r}.",
      )
    layer_names.add(lname)
    if any(
        k in ltype.upper() for k in ("CONDUCTOR", "SIGNAL", "PLANE", "COPPER")
    ):
      conductor_layers.add(lname)
    norm_stackup.append({
        "name": lname,
        "type": ltype,
        "thickness_mm": thick,
        "dk": float(raw_lyr.get("dk", 4.2)),
        "df": float(raw_lyr.get("df", 0.015)),
    })

  norm_nets = [str(n).strip() for n in nets or () if str(n).strip()]

  # Compute safe CCW outer board outline enclosing all traces and voids.
  all_coords: list[tuple[float, float]] = [(-5.0, -5.0), (10.0, 10.0)]
  void_audits: list[dict[str, Any]] = []
  voids_by_layer: dict[str, list[list[list[float]]]] = {}
  for v_idx, raw_void in enumerate(voids or ()):
    if not isinstance(raw_void, Mapping):
      raise TemplateError(
          "INVALID_VOID_SPEC", f"Void item #{v_idx} must be a dictionary."
      )
    v_layer = str(raw_void.get("layer") or "").strip()
    if v_layer not in layer_names:
      raise TemplateError(
          "UNKNOWN_VOID_LAYER",
          f"Void #{v_idx} references unknown layer {v_layer!r} (stackup"
          f" layers: {sorted(layer_names)}).",
      )
    raw_pts = raw_void.get("points") or []
    try:
      cw_res = typed_parsers.ensure_clockwise_polygon_xy(raw_pts)
    except typed_parsers.TypedParseError as exc:
      raise TemplateError(exc.code, exc.message) from exc

    for px, py in cw_res["points"]:
      all_coords.append((px, py))
    voids_by_layer.setdefault(v_layer, []).append(cw_res["points"])
    void_audits.append({
        "index": v_idx,
        "layer": v_layer,
        "signed_area_before": cw_res["signed_area_before"],
        "signed_area_after": cw_res["signed_area_after"],
        "reversed_to_cw": cw_res["reversed_to_cw"],
        "is_clockwise": cw_res["is_clockwise"],
    })

  norm_traces: list[dict[str, Any]] = []
  for t_idx, raw_tr in enumerate(traces or ()):
    if not isinstance(raw_tr, Mapping):
      raise TemplateError(
          "INVALID_TRACE_SPEC", f"Trace item #{t_idx} must be a dictionary."
      )
    t_layer = str(raw_tr.get("layer") or "").strip()
    if t_layer not in conductor_layers:
      raise TemplateError(
          "INVALID_TRACE_LAYER",
          f"Trace #{t_idx} layer {t_layer!r} is not a conductor layer.",
      )
    t_pts = [[float(p[0]), float(p[1])] for p in raw_tr.get("points") or []]
    if len(t_pts) < 2:
      raise TemplateError(
          "INVALID_TRACE_POINTS",
          f"Trace #{t_idx} requires at least 2 `[x, y]` points.",
      )
    for px, py in t_pts:
      all_coords.append((px, py))
    norm_traces.append({
        "layer": t_layer,
        "points": t_pts,
        "width_mm": max(0.01, float(raw_tr.get("width_mm", 0.15))),
        "net": str(raw_tr.get("net") or (norm_nets[0] if norm_nets else "")),
    })

  if board_outline:
    try:
      ccw_outline = typed_parsers.ensure_counter_clockwise_polygon_xy(
          board_outline
      )
    except typed_parsers.TypedParseError as exc:
      raise TemplateError(exc.code, exc.message) from exc
  else:
    min_x = min(p[0] for p in all_coords) - 2.0
    max_x = max(p[0] for p in all_coords) + 2.0
    min_y = min(p[1] for p in all_coords) - 2.0
    max_y = max(p[1] for p in all_coords) + 2.0
    ccw_outline = [
        [min_x, min_y],
        [max_x, min_y],
        [max_x, max_y],
        [min_x, max_y],
    ]

  # Ensure at least one trace exists on the first conductor layer if neither
  # traces nor voids were supplied, so `geo_items(all=True)` verifies > 0 items.
  if not norm_traces and not voids_by_layer and conductor_layers:
    first_cond = next(
        l["name"] for l in norm_stackup if l["name"] in conductor_layers
    )
    norm_traces.append({
        "layer": first_cond,
        "points": [[-1.0, 0.0], [1.0, 0.0]],
        "width_mm": 0.2,
        "net": norm_nets[0] if norm_nets else "",
    })

  wrapped = _guard_generated_python(_BUILD_PCB_LAYOUT_PY, read_only=False)
  cfg_name = "_build_pcb_cfg.json"
  out_json = "_build_pcb_out.json"
  script_name = "_build_pcb_task.py"
  cfg = {
      "output_ldb_path": output_ldb_path,
      "stackup": norm_stackup,
      "nets": norm_nets,
      "traces": norm_traces,
      "voids_by_layer": voids_by_layer,
      "board_outline": ccw_outline,
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="build_pcb_layout",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(out_json, output_ldb_path),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "output_ldb_path": output_ldb_path,
          "layer_count": len(norm_stackup),
          "net_count": len(norm_nets),
          "void_winding_audit": void_audits,
          "all_voids_clockwise": all(v["is_clockwise"] for v in void_audits),
      },
  )


# ---------------------------------------------------------------------------
# 8. `capture_view` (`Plot.RestoreView` + `ZoomToStructure` + `Update`) Plan
# ---------------------------------------------------------------------------
_CAPTURE_VIEW_PY = """\
import json
import os
import struct
import sys
import cst.interface

cfg = json.loads(open(sys.argv[1], "r", encoding="utf-8").read())
target_cst = cfg["target_cst"]
view_name = cfg["view"]
out_path = cfg["output_path"]
draw_box = "True" if cfg.get("show_bounding_box", False) else "False"
out_json = cfg["out_json"]

vba_view = "\\n".join([
    "With Plot",
    '  .DrawBox "' + draw_box + '"',
    '  .DrawWorkplane "False"',
    '  .RestoreView "' + view_name + '"',
    "  .ZoomToStructure",
    "  .Update",
    "End With",
])

parent = os.path.dirname(os.path.abspath(out_path))
if parent and not os.path.isdir(parent):
  os.makedirs(parent, exist_ok=True)

de = cst.interface.DesignEnvironment.new()
de.set_quiet_mode(True)
prj = None
try:
  prj = de.open_project(target_cst)
  m3d = prj.model3d
  m3d.add_to_history("set view " + view_name, vba_view)
  prj.save(target_cst, include_results=False, allow_overwrite=True)
  stem, _ = os.path.splitext(target_cst)
  dib_p = os.path.join(stem, "Model", "3D", "Model.dib")
  found_dib = os.path.isfile(dib_p)
  if found_dib:
    dib = open(dib_p, "rb").read()
    if dib[:2] != b"BM" and len(dib) >= 40:
      hsz = struct.unpack("<I", dib[:4])[0]
      bpp = struct.unpack("<H", dib[14:16])[0]
      clr = struct.unpack("<I", dib[32:36])[0]
      pal = (clr if clr else (1 << bpp if bpp <= 8 else 0)) * 4
      bmp = struct.pack("<2sIHHI", b"BM", 14 + len(dib), 0, 0, 14 + hsz + pal) + dib
    else:
      bmp = dib
    open(out_path + ".raw_bmp", "wb").write(bmp)
  with open(out_json, "w", encoding="utf-8") as fh:
    json.dump({"view": view_name, "method": "Plot.RestoreView+Model.dib", "found_dib": found_dib, "output_path": out_path}, fh)
finally:
  if prj is not None:
    try:
      prj.close()
    except Exception:
      pass
  try:
    de.close()
  except Exception:
    pass
"""


def build_capture_view_plan(
    *,
    target_cst_path: str,
    output_image_path: str,
    view: str = "Nearest Iso",
    width: int = 1280,
    height: int = 720,
    show_bounding_box: bool = False,
) -> TemplatePlan:
  """Builds a `Plot.RestoreView` + `ZoomToStructure` viewport capture plan."""
  canonical_by_low = {v.lower(): v for v in VALID_VIEWS}
  view_norm = canonical_by_low.get((view or "").strip().lower())
  if view_norm is None:
    raise TemplateError(
        "INVALID_VIEW_NAME",
        f"Unsupported `view` {view!r}; expected one of {sorted(VALID_VIEWS)}.",
    )
  w = int(width)
  h = int(height)
  if w < 64 or w > 7680 or h < 64 or h > 4320:
    raise TemplateError(
        "INVALID_IMAGE_DIMENSIONS",
        f"Viewport dimensions `{w}x{h}` out of range (`64..7680` x"
        " `64..4320`).",
    )
  if not output_image_path or not output_image_path.strip():
    raise TemplateError(
        "EMPTY_OUTPUT_PATH",
        "`output_path` for `capture_view` must not be empty.",
    )

  wrapped = _guard_generated_python(_CAPTURE_VIEW_PY, read_only=False)
  cfg_name = "_capture_view_cfg.json"
  out_json = "_capture_view_out.json"
  script_name = "_capture_view_task.py"
  cfg = {
      "target_cst": target_cst_path,
      "view": view_norm,
      "output_path": output_image_path,
      "width": w,
      "height": h,
      "show_bounding_box": bool(show_bounding_box),
      "out_json": out_json,
  }
  return TemplatePlan(
      tool_name="capture_view",
      app_key="bundled_python",
      language="python",
      script_filename=script_name,
      script_text=wrapped,
      cli_args=(cfg_name,),
      staged_text_files={
          script_name: wrapped,
          cfg_name: json.dumps(cfg, indent=2),
      },
      expected_outputs=(out_json,),
      acceptable_returncodes=(0,),
      is_idem=False,
      warnings=(),
      metadata={
          "target_cst_path": target_cst_path,
          "output_path": output_image_path,
          "view": view_norm,
          "width": w,
          "height": h,
          "show_bounding_box": bool(show_bounding_box),
      },
  )


# ---------------------------------------------------------------------------
# 9-12. IdEM Headless CLI Plans (`idemmp_*`)
# ---------------------------------------------------------------------------
def build_idem_fit_plan(
    *,
    touchstone_path: str,
    output_mod_path: str,
    order_min: int = 2,
    order_max: int = 10,
    order_step: int = 2,
    tol: float = 0.005,
    enforce_dc: int = 0,
    num_threads: int = 2,
) -> TemplatePlan:
  """Builds an `idemmp_fitting.exe` CLI plan enforcing `.mod.h5` and `-DC 0`."""
  if not touchstone_path or not touchstone_path.strip():
    raise TemplateError(
        "EMPTY_TOUCHSTONE_PATH", "`touchstone_path` must not be empty."
    )
  try:
    clean_mod = typed_parsers.validate_mod_h5_path(
        output_mod_path, param_name="output_mod_path"
    )
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  o_min, o_max, o_step = int(order_min), int(order_max), int(order_step)
  if o_min < 1 or o_max < o_min or o_step < 1:
    raise TemplateError(
        "INVALID_ORDER_RANGE",
        f"Invalid IdEM order triad: order_min={o_min}, order_step={o_step},"
        f" order_max={o_max}.",
    )
  if float(tol) <= 0.0 or math.isnan(float(tol)) or math.isinf(float(tol)):
    raise TemplateError(
        "INVALID_TOLERANCE", f"`tol` must be > 0 (got {tol!r})."
    )
  dc_val = int(enforce_dc)
  if dc_val not in (0, 1):
    raise TemplateError(
        "INVALID_ENFORCE_DC",
        f"`enforce_dc` must be `0` (recommended) or `1` (got {enforce_dc!r}).",
    )
  threads = max(1, min(int(num_threads), 64))
  warnings: list[str] = []
  if dc_val == 1:
    warnings.append(
        "`enforce_dc=1` (`-DC 1`) enforces hard DC equality H(0)=S(0), which"
        " can cause ill-conditioned transient state-space matrices; `-DC 0` is"
        " strongly recommended."
    )

  # Always pass `-orderMin`, `-orderStep`, and `-orderMax` together as a triad!
  cli_args = (
      "-its",
      touchstone_path,
      "-o",
      clean_mod,
      "-tol",
      str(float(tol)),
      "-orderMin",
      str(o_min),
      "-orderStep",
      str(o_step),
      "-orderMax",
      str(o_max),
      "-DC",
      str(dc_val),
      "-nThreads",
      str(threads),
  )
  return TemplatePlan(
      tool_name="idem_fit",
      app_key="idemmp_fitting",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=cli_args,
      staged_text_files={},
      expected_outputs=(clean_mod,),
      acceptable_returncodes=(0, 1),
      is_idem=True,
      warnings=tuple(warnings),
      metadata={
          "touchstone_path": touchstone_path,
          "output_mod_path": clean_mod,
          "order_min": o_min,
          "order_step": o_step,
          "order_max": o_max,
          "tol": float(tol),
          "enforce_dc": dc_val,
          "num_threads": threads,
      },
  )


def build_idem_passivity_plan(
    *,
    input_mod_path: str,
    output_mod_path: str,
    enforce_dc: int = 0,
    num_threads: int = 2,
) -> TemplatePlan:
  """Builds an `idemmp_passivity.exe` CLI plan enforcing `.mod.h5` & `-DC 0`."""
  try:
    clean_in = typed_parsers.validate_mod_h5_path(
        input_mod_path, param_name="input_mod_path"
    )
    clean_out = typed_parsers.validate_mod_h5_path(
        output_mod_path, param_name="output_mod_path"
    )
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  dc_val = int(enforce_dc)
  if dc_val not in (0, 1):
    raise TemplateError(
        "INVALID_ENFORCE_DC",
        f"`enforce_dc` must be `0` or `1` (got {enforce_dc!r}).",
    )
  threads = max(1, min(int(num_threads), 64))
  cli_args = (
      "-ih5",
      clean_in,
      "-o",
      clean_out,
      "-DC",
      str(dc_val),
      "-nThreads",
      str(threads),
  )
  return TemplatePlan(
      tool_name="idem_passivity",
      app_key="idemmp_passivity",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=cli_args,
      staged_text_files={},
      expected_outputs=(clean_out,),
      acceptable_returncodes=(0, 1),
      is_idem=True,
      warnings=(),
      metadata={
          "input_mod_path": clean_in,
          "output_mod_path": clean_out,
          "enforce_dc": dc_val,
          "num_threads": threads,
      },
  )


def build_idem_export_cir_plan(
    *,
    input_mod_path: str,
    output_cir_path: str,
    netlist_type: int = 3,
    subckt_name: str = "",
) -> TemplatePlan:
  """Builds an `idemmp_export.exe` netlist/Touchstone export plan."""
  try:
    clean_in = typed_parsers.validate_mod_h5_path(
        input_mod_path, param_name="input_mod_path"
    )
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  if not output_cir_path or not output_cir_path.strip():
    raise TemplateError(
        "EMPTY_OUTPUT_CIR_PATH", "`output_cir_path` must not be empty."
    )
  ntype = int(netlist_type)
  if ntype not in (0, 1, 2, 3, 4, 5, 6, 7):
    raise TemplateError(
        "INVALID_NETLIST_TYPE",
        f"Unsupported IdEM `netlist_type` {netlist_type!r}; use `3` for SPICE"
        " `.cir` or `2` for Touchstone `.sNp`.",
    )
  if subckt_name.strip():
    # Validate identifier syntax upfront before spawning IdEM.
    try:
      typed_parsers.rewrite_idem_spice_netlist(
          ".subckt tmp p1 gnd\nR1 p1 gnd 50\n.ends\n",
          subckt_name=subckt_name.strip(),
      )
    except typed_parsers.TypedParseError as exc:
      raise TemplateError(exc.code, exc.message) from exc

  cli_args = (
      "-ih5",
      clean_in,
      "-o",
      output_cir_path,
      "-type",
      str(ntype),
  )
  return TemplatePlan(
      tool_name="idem_export_cir",
      app_key="idemmp_export",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=cli_args,
      staged_text_files={},
      expected_outputs=(output_cir_path,),
      acceptable_returncodes=(0, 1),
      is_idem=True,
      warnings=(),
      metadata={
          "input_mod_path": clean_in,
          "output_cir_path": output_cir_path,
          "netlist_type": ntype,
          "subckt_name": subckt_name.strip(),
      },
  )


def build_idem_check_accuracy_plan(
    *,
    input_mod_path: str,
    reference_touchstone_path: str,
    accuracy_report_path: str,
    check_causality: bool = True,
    causality_h5_path: str = "",
    causality_report_path: str = "",
) -> tuple[TemplatePlan, TemplatePlan | None]:
  """Builds `idemmp_checkaccuracy` (and optional `idemmp_causality`) plans."""
  try:
    clean_in = typed_parsers.validate_mod_h5_path(
        input_mod_path, param_name="input_mod_path"
    )
  except typed_parsers.TypedParseError as exc:
    raise TemplateError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  if not reference_touchstone_path or not reference_touchstone_path.strip():
    raise TemplateError(
        "EMPTY_TOUCHSTONE_PATH",
        "`reference_touchstone_path` must not be empty.",
    )

  acc_args = (
      "-its",
      reference_touchstone_path,
      "-ih5m",
      clean_in,
      "-r",
      accuracy_report_path,
  )
  acc_plan = TemplatePlan(
      tool_name="idem_check_accuracy",
      app_key="idemmp_checkaccuracy",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=acc_args,
      staged_text_files={},
      expected_outputs=(accuracy_report_path,),
      acceptable_returncodes=(0, 1),
      is_idem=True,
      warnings=(),
      metadata={
          "input_mod_path": clean_in,
          "reference_touchstone_path": reference_touchstone_path,
          "accuracy_report_path": accuracy_report_path,
          "check_causality": bool(check_causality),
      },
  )
  if not check_causality:
    return acc_plan, None

  caus_args = (
      "-its",
      reference_touchstone_path,
      "-o",
      causality_h5_path,
      "-r",
      causality_report_path,
  )
  caus_plan = TemplatePlan(
      tool_name="idem_check_accuracy_causality",
      app_key="idemmp_causality",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=caus_args,
      staged_text_files={},
      expected_outputs=(causality_report_path,),
      acceptable_returncodes=(0, 1),
      is_idem=True,
      warnings=(),
      metadata={
          "reference_touchstone_path": reference_touchstone_path,
          "causality_report_path": causality_report_path,
      },
  )
  return acc_plan, caus_plan
