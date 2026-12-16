"""Tcl, JSON, and CLI template generators for Clarity 3D, Celsius, XtractIM, BBS, Translators, Extracta, and PSpice (documented syntax; live status in matrix.json)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
import re
import sys
from typing import Any

_USED_PACKAGE_IMPORTS = False
try:
  from templates import power_and_si  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

TemplateError = power_and_si.TemplateError
TemplatePlan = power_and_si.TemplatePlan
check_finite_number = power_and_si.check_finite_number
staged_basename = power_and_si.staged_basename

VALID_TRANSLATORS: dict[str, str] = {
    "dsn2spd": "Dsn2Spd",
    "03_dsn2spd": "Dsn2Spd",
    "dsntospd": "Dsn2Spd",
    "gds2spd": "Gds2Spd",
    "04_gds2spd": "Gds2Spd",
    "gdstospd": "Gds2Spd",
    "ndd2spd": "Ndd2Spd",
    "05_ndd2spd": "Ndd2Spd",
    "nddtospd": "Ndd2Spd",
    "oasis2spd": "Oasis2Spd",
    "06_oasis2spd": "Oasis2Spd",
    "oasistospd": "Oasis2Spd",
    "pads2spd": "Pads2Spd",
    "07_pads2spd": "Pads2Spd",
    "padstospd": "Pads2Spd",
    "rif2spd": "Rif2Spd",
    "08_rif2spd": "Rif2Spd",
    "riftospd": "Rif2Spd",
    "spdlinks": "SPDLinks",
    "09_spdlinks": "SPDLinks",
}

_SPDLINKS_EXT_FLAGS: dict[str, str] = {
    ".brd": "-brd",
    ".mcm": "-mcm",
    ".sip": "-sip",
    ".pcf": "-pcf",
    ".ftf": "-ftf",
}

_EXTRACTA_PRESET_VIEWS: dict[str, tuple[str, tuple[str, ...]]] = {
    "NET": ("NET", ("NET_NAME", "NET_SORT_NAME", "NET_ETCH_LENGTH")),
    "COMP": (
        "COMP_DEVICE_TYPE",
        ("REFDES", "COMP_PACKAGE", "COMP_CLASS", "SYM_X", "SYM_Y"),
    ),
    "SYM": ("SYM", ("SYM_NAME", "REFDES", "SYM_X", "SYM_Y", "SYM_MIRROR")),
    "PIN": (
        "PIN",
        (
            "REFDES",
            "PIN_NUMBER",
            "NET_NAME",
            "PIN_X",
            "PIN_Y",
            "PAD_STACK_NAME",
        ),
    ),
    "VIA": (
        "VIA",
        (
            "NET_NAME",
            "VIA_X",
            "VIA_Y",
            "PAD_STACK_NAME",
            "START_LAYER_NAME",
            "END_LAYER_NAME",
        ),
    ),
    "STACKUP": (
        "LAYER",
        (
            "LAYER_SORT",
            "SUBCLASS_NAME",
            "LAYER_TYPE",
            "LAYER_THICKNESS",
            "LAYER_DIELECTRIC_CONSTANT",
        ),
    ),
}

_PSPICE_UNBRACKETED_NODE_RE = re.compile(
    r"\bV(?:M|P|R|I|DB)?\(\s*([A-Za-z][A-Za-z0-9_$]*)\s*\)",
    re.IGNORECASE,
)


def _fmt_num(val: float) -> str:
  if val == 0.0:
    return "0"
  return f"{val:.12g}"


def _norm_key(raw: str) -> str:
  return re.sub(r"[\s_\-]+", "", (raw or "").strip().lower())


def build_clarity3d_workbench_plan(
    *,
    spd_path: str = "",
    f_start_hz: float = 100_000_000.0,
    f_stop_hz: float = 40_000_000_000.0,
    cpus: int = 8,
    f_step_hz: float = 0.0,
    solve: bool = True,
) -> TemplatePlan:
  """Builds a Clarity 3D Workbench (`-b -n tcl`, `sigrity::close exe`) FEM plan."""
  f0 = check_finite_number(
      f_start_hz,
      field_name="f_start_hz",
      allow_zero=True,
      require_positive=True,
  )
  f1 = check_finite_number(
      f_stop_hz, field_name="f_stop_hz", allow_zero=False, require_positive=True
  )
  if f1 <= f0:
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"f_stop_hz ({f1}) must be greater than f_start_hz ({f0}).",
    )
  ncpus = max(1, int(cpus))
  df = (
      check_finite_number(
          f_step_hz,
          field_name="f_step_hz",
          allow_zero=False,
          require_positive=True,
      )
      if f_step_hz > 0.0
      else max((f1 - f0) / 100.0, 1.0)
  )

  tokens: list[tuple[str, str]] = []
  inputs: list[str] = []
  lines: list[str] = []

  if spd_path.strip():
    in_base = staged_basename(spd_path, field_name="spd_path")
    tokens.extend([("spd_path", spd_path), ("in_base", in_base)])
    inputs.append(spd_path)
    stem, _ = os.path.splitext(in_base)
    target_3dem = f"{stem}_wb.3dem"
    if in_base.lower().endswith(".3dem"):
      lines.append(f"sigrity::open file -file {{{in_base}}}")
      lines.append(f"sigrity::saveAs file -file {{{target_3dem}}}")
    else:
      lines.append("sigrity::new file")
      lines.append(f"sigrity::import file -file {{{in_base}}}")
      lines.append(f"sigrity::saveAs file -file {{{target_3dem}}}")
  else:
    target_3dem = "clarity_wb_project.3dem"
    lines.append("sigrity::new file")
    lines.append(f"sigrity::saveAs file -file {{{target_3dem}}}")

  lines.extend([
      (
          "sigrity::update simulationSolverOption"
          " -wave3DSettingmetalType {2}"
          " -wave3DSettingmaxmeshTolerance {0.02}"
          " -wave3DSettingminimumConvergedIterations {1}"
          " -wave3DSettingmaxMeshIteration {10}"
          " -wave3DSettingWaveportOnly {0}"
      ),
      (
          "sigrity::update simulationFrequencySettingOption"
          f" -wave3DSettingsolutionfreq {{{_fmt_num(f1)}}} -freqBand {{{{linear"
          f" {_fmt_num(f0)} {_fmt_num(f1)} {_fmt_num(df)}}}}}"
      ),
      "sigrity::update simulationBasicOptions -enableOutputTouchstone1 {1}",
      (
          "sigrity::update DynamicClarity3dResource"
          f" -smt {{0}} -local -cn {{localhost}} -cpus {{{ncpus}}}"
      ),
  ])

  if solve:
    lines.append(f"sigrity::begin simulation -fileName {{{target_3dem}}}")
    lines.append(f"sigrity::end simulation -fileName {{{target_3dem}}}")

  lines.extend([
      f"sigrity::save file -file {{{target_3dem}}}",
      "sigrity::close exe",
  ])

  cfg_name = os.path.splitext(target_3dem)[0] + ".config"
  return TemplatePlan(
      app_name="Clarity 3D Workbench",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=tuple(inputs),
      expected_outputs=(target_3dem, cfg_name, "*.runlog", "*.s*p"),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "Clarity3DWorkbench_FEM",
          "project_3dem": target_3dem,
          "config_file": cfg_name,
          "f_start_hz": f0,
          "f_stop_hz": f1,
          "f_step_hz": df,
          "cpus": ncpus,
          "solve": bool(solve),
      },
  )


def build_clarity3d_layout_plan(
    *,
    spd_path: str,
    mode: str = "fem",
    f_stop_hz: float = 20_000_000_000.0,
    cpus: int = 4,
    solve: bool = True,
) -> TemplatePlan:
  """Builds a Clarity 3D Layout (`3DFEMExtraction`) or Transient batch plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  mode_norm = (mode or "fem").strip().lower()
  if mode_norm not in ("fem", "3dfem", "transient", "fdtd"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Unsupported Clarity 3D Layout mode {mode!r}; choose 'fem' or"
        " 'transient'.",
    )
  f1 = check_finite_number(
      f_stop_hz, field_name="f_stop_hz", allow_zero=False, require_positive=True
  )
  ncpus = max(1, int(cpus))
  df = max(f1 / 200.0, 1.0)
  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
  ]

  if mode_norm in ("transient", "fdtd"):
    lines: list[str] = []
    if spd_base.lower().endswith(".3dem"):
      lines.append(f"sigrity::open file -file {{{spd_base}}}")
    else:
      lines.append("sigrity::new file")
      lines.append(f"sigrity::import file -file {{{spd_base}}}")
    lines.extend([
        "sigrity::saveAs file -file {clarity_transient_run.3dem}",
        (
            "sigrity::update DynamicClarity3dResource"
            f" -smt {{0}} -local -cn {{localhost}} -cpus {{{ncpus}}}"
        ),
    ])
    if solve:
      lines.append(
          "sigrity::begin simulation -fileName {clarity_transient_run.3dem}"
      )
      lines.append(
          "sigrity::end simulation -fileName {clarity_transient_run.3dem}"
      )
    lines.extend([
        "sigrity::save file -file {clarity_transient_run.3dem}",
        "sigrity::close exe",
    ])
    return TemplatePlan(
        app_name="Clarity 3D Transient Solver",
        language="tcl",
        script="\n".join(lines) + "\n",
        input_files=(spd_path,),
        expected_outputs=(
            "clarity_transient_run.3dem",
            "clarity_transient_run.config",
            "*.runlog",
            "*.s*p",
        ),
        token_checks=tuple(tokens),
        metadata={
            "workflow": "Clarity3DTransient",
            "mode": "transient",
            "f_stop_hz": f1,
            "cpus": ncpus,
        },
    )

  # `Clarity 3D Layout` (`3DFEMExtraction`):
  # - Never pass `-PSPowerSI_II` (enforced via `sigrity_apps.json`).
  # - Never run `sigrity::process polygonSimplify` on routed copper.
  # - Always run `sigrity::process shape {!}` immediately before `sigrity::save`.
  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {Clarity 3D Layout}"
          " -workflowkey {3DFEMExtraction} {!}"
      ),
      (
          "sigrity::update option"
          f" -Wave3DSettingsolutionfreq {{{_fmt_num(f1)}}}"
          " -Wave3DSettingmaxMeshIteration {10}"
          " -Wave3DSettingminimumAdaptiveIterations {2}"
          " -Wave3DSettingminimumConvergedIterations {1}"
          " -Wave3DSettingmaxmeshTolerance {0.02}"
          " -Wave3DSettingLowFreqSolution {1}"
          f" -Wave3DFreqBand {{{{{{0 {_fmt_num(f1)} linear {_fmt_num(df)}}}}}}}"
          " -Wave3DRefleshFList {1}"
          " -EnforceCausality {1}"
          " -DispersiveType {2} {!}"
      ),
      "sigrity::process shape {!}",
      "sigrity::save {clarity_layout_saved.spd} {!}",
      (
          "sigrity::update DynamicClarity3dResource"
          f" -smt {{0}} -local -cn {{localhost}} -cpus {{{ncpus}}} {{!}}"
      ),
  ]
  if solve:
    lines.append("sigrity::begin simulation {!}")
    lines.append("sigrity::save {clarity_layout_saved.spd} {!}")
  lines.append("sigrity::exit -nosave {!}")

  return TemplatePlan(
      app_name="Clarity 3D Layout",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(spd_path,),
      expected_outputs=(
          "clarity_layout_saved.spd",
          "*_table_summary.log",
          "*_FIT.S*P",
          "*.s*p",
      ),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "3DFEMExtraction",
          "mode": "fem",
          "f_stop_hz": f1,
          "cpus": ncpus,
          "process_shape_before_save": True,
      },
  )


def build_celsius_plan(
    *,
    project_path: str,
    solver_variant: str = "CelsiusStudio",
    ambient_temp_c: float = 25.0,
    solve: bool = True,
) -> TemplatePlan:
  """Builds a Celsius Studio (`-b -n tcl`), EC Commander JSON, or PowerDC CoSim plan."""
  proj_base = staged_basename(project_path, field_name="project_path")
  amb_c = check_finite_number(ambient_temp_c, field_name="ambient_temp_c")
  vkey = _norm_key(solver_variant or "CelsiusStudio")
  tokens: list[tuple[str, str]] = [
      ("project_path", project_path),
      ("proj_base", proj_base),
      ("solver_variant", solver_variant),
  ]

  if vkey in ("celsiusecsolver", "celsiusec", "commander", "ec"):
    cmd_payload: list[dict[str, Any]] = [
        {"name": "Select Model", "options": {"modelFilename": proj_base}},
    ]
    if solve:
      cmd_payload.append(
          {"name": "Solve Model", "options": {"modelFilename": proj_base}}
      )
    cmd_payload.append({
        "name": "Export Summary",
        "options": {
            "modelFilename": proj_base,
            "csvFilename": "celsius_ec_summary.csv",
        },
    })
    return TemplatePlan(
        app_name="Celsius EC Solver",
        language="json",
        script=json.dumps(cmd_payload, indent=2) + "\n",
        input_files=(project_path,),
        expected_outputs=("celsius_ec_summary.csv", "*.log"),
        token_checks=tuple(tokens),
        metadata={
            "workflow": "CelsiusEC_Commander",
            "solver_variant": "CelsiusECSolver",
            "ambient_temp_c": amb_c,
        },
    )

  if vkey in ("powerdccosim", "electrothermal", "powerdc"):
    lines = [
        f"sigrity::open document {{{proj_base}}} {{!}}",
        (
            "sigrity::update workflow -product {PowerDC}"
            " -workflowkey {ElectroThermal} {!}"
        ),
        (
            f"sigrity::update option -GlobalTemperature {{{_fmt_num(amb_c)}}}"
            " {!}"
        ),
        "sigrity::save {celsius_cosim_saved.spd} {!}",
        *(["sigrity::begin simulation {!}"] if solve else []),
        "sigrity::save pdcResults {SimulationResult.xml} {!}",
        "sigrity::exit -nosave {!}",
    ]
    return TemplatePlan(
        app_name="PowerDC",
        language="tcl",
        script="\n".join(lines) + "\n",
        input_files=(project_path,),
        expected_outputs=("SimulationResult.xml", "celsius_cosim_saved.spd"),
        token_checks=tuple(tokens),
        metadata={
            "workflow": "PowerDC_ElectroThermal",
            "solver_variant": "PowerDCCoSim",
            "ambient_temp_c": amb_c,
        },
    )

  if vkey not in ("celsiusstudio", "celsius3d", "celsiuscfd", "3d", "cfd"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        (
            f"Unsupported Celsius solver_variant {solver_variant!r}; choose"
            " CelsiusStudio, Celsius3D, CelsiusCFD, CelsiusECSolver, or"
            " PowerDCCoSim."
        ),
    )

  proj_low = proj_base.lower()
  odb_exts = (".zip", ".tgz", ".gz", ".tar", ".7z")
  cad_import_exts = (
      ".spd",
      ".spdx",
      ".psix",
      ".brd",
      ".mcm",
      ".sip",
      ".stp",
      ".step",
      ".sat",
      ".sab",
      ".igs",
      ".iges",
      ".dxf",
      ".dwg",
      ".ecxml",
      ".obj",
      ".gds",
  )
  if proj_low.endswith(".3dem"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        (
            f"Project {proj_base!r} is a Clarity 3D EM '.3dem' file; pass a"
            " Celsius '.3dth' thermal project, ODB++ archive, or '.spd' layout."
        ),
    )
  if not (
      proj_low.endswith(".3dth")
      or proj_low.endswith(odb_exts)
      or proj_low.endswith(cad_import_exts)
  ):
    raise TemplateError(
        "INVALID_ARGUMENT",
        (
            f"Unsupported Celsius 3D input format {proj_base!r}; expected"
            " '.3dth', ODB++ '.zip', or '.spd'/'.brd'/'.mcm'/'.step'."
        ),
    )

  lines = []
  target_file = "celsius_thermal_run.3dth"
  if proj_low.endswith(".3dth"):
    lines.append(f"sigrity::open file -file {{{proj_base}}}")
    lines.append(f"sigrity::saveAs file -file {{{target_file}}}")
  elif proj_low.endswith(odb_exts):
    lines.append("sigrity::new file")
    lines.append(
        f"sigrity::import file -file {{{proj_base}}} -stepName {{pcb}}"
    )
    lines.append(f"sigrity::saveAs file -file {{{target_file}}}")
  else:
    lines.append("sigrity::new file")
    lines.append(f"sigrity::import file -file {{{proj_base}}}")
    lines.append(f"sigrity::saveAs file -file {{{target_file}}}")
  lines.append(
      "sigrity::update simulationSolverOptions"
      " -UniformMesh {1} -UniformMeshEdgeLength {0.5}"
  )
  if solve:
    lines.append(f"sigrity::begin simulation -fileName {{{target_file}}}")
    lines.append(f"sigrity::end simulation -fileName {{{target_file}}}")
  lines.extend([
      f"sigrity::save file -file {{{target_file}}}",
      "sigrity::close exe",
  ])
  return TemplatePlan(
      app_name="Celsius Studio",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(project_path,),
      expected_outputs=(
          target_file,
          "celsius_thermal_run.config",
          "*.runlog",
      ),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "Celsius3D_Tcl",
          "solver_variant": solver_variant,
          "project_file": proj_base,
          "ambient_temp_c": amb_c,
      },
  )


_XIM_CONNECT_RE = re.compile(r"(?im)^\.Connect\s+(\S+)\s+\S+")
_XIM_COMPONENT_RE = re.compile(r"(?im)^Component\s+(\S+)\b")
_XIM_NET_RE = re.compile(r"::([A-Za-z0-9_.$+-]+)")
_XIM_BUMP_BALL_RE = re.compile(
    r"(?im)(?:\b(?:Bump|Ball)\$|\bLayer\s*=\s*(?:Bump|Ball)\b|^\.XtractIM\b)"
)


def infer_spd_xtractim_setup(spd_text: str) -> dict[str, Any]:
  """Infers package components, ground/power nets, and bump/ball state from `.spd`."""
  has_bump_or_ball = bool(_XIM_BUMP_BALL_RE.search(spd_text))
  comps: list[str] = []
  for ref in _XIM_CONNECT_RE.findall(spd_text) + _XIM_COMPONENT_RE.findall(
      spd_text
  ):
    if ref not in comps:
      comps.append(ref)

  nets: list[str] = []
  for net in _XIM_NET_RE.findall(spd_text):
    if net not in nets:
      nets.append(net)

  g_nets = [
      n
      for n in nets
      if n.upper() in ("GND", "VSS", "AGND", "DGND", "0")
      or n.upper().startswith(("GND", "VSS"))
  ]
  p_nets = [
      n
      for n in nets
      if n.upper() in ("VDD", "VCC")
      or n.upper().startswith(("VDD", "VCC", "PWR"))
  ]

  die_ckt = ""
  bga_ckt = ""
  if len(comps) >= 2:
    for c in comps:
      cu = c.upper()
      if not die_ckt and cu.startswith(("U", "DIE", "IC")):
        die_ckt = c
      elif not bga_ckt and cu.startswith(("BGA", "PKG", "J", "PCB")):
        bga_ckt = c
    if not die_ckt:
      die_ckt = comps[0]
    if not bga_ckt:
      for c in comps:
        if c != die_ckt:
          bga_ckt = c
          break

  return {
      "has_bump_or_ball": has_bump_or_ball,
      "components": comps,
      "ground_nets": g_nets,
      "power_nets": p_nets,
      "die_component": die_ckt,
      "bga_component": bga_ckt,
  }


def build_xtractim_plan(
    *,
    project_path: str,
    ground_nets: Sequence[str] | None = None,
    power_nets: Sequence[str] | None = None,
    die_component: str = "",
    bga_component: str = "",
    mode: str = "Extraction",
    add_bump_ball_layers: bool | None = None,
    solve: bool = True,
) -> TemplatePlan:
  """Builds an XtractIM (`-PSXtractIM_20`) package IBIS/RLC or EPA Tcl plan."""
  proj_base = staged_basename(project_path, field_name="project_path")
  mode_clean = (mode or "Extraction").strip()
  mode_low = mode_clean.lower()
  if mode_low not in ("extraction", "epa"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Unsupported XtractIM mode {mode!r}; choose 'Extraction' or 'EPA'.",
    )
  mode_canonical = "EPA" if mode_low == "epa" else "Extraction"

  tokens: list[tuple[str, str]] = [
      ("project_path", project_path),
      ("proj_base", proj_base),
  ]
  cleaned_g_nets = [str(g).strip() for g in ground_nets or () if str(g).strip()]
  cleaned_p_nets = [str(p).strip() for p in power_nets or () if str(p).strip()]
  die_clean = (die_component or "").strip()
  bga_clean = (bga_component or "").strip()

  inferred: dict[str, Any] | None = None
  local_inspected = False
  if proj_base.lower().endswith(".spd") and os.path.isfile(project_path):
    try:
      with open(project_path, "r", encoding="utf-8", errors="replace") as fh:
        inferred = infer_spd_xtractim_setup(fh.read(2_097_152))
      local_inspected = True
    except OSError:
      inferred = None

  if inferred is not None:
    if not cleaned_g_nets and inferred["ground_nets"]:
      cleaned_g_nets = list(inferred["ground_nets"])
    if not cleaned_p_nets and inferred["power_nets"]:
      cleaned_p_nets = list(inferred["power_nets"])
    if (
        not die_clean
        and not bga_clean
        and not inferred["has_bump_or_ball"]
        and inferred["die_component"]
        and inferred["bga_component"]
    ):
      die_clean = str(inferred["die_component"])
      bga_clean = str(inferred["bga_component"])

  if add_bump_ball_layers is not None:
    should_add_layers = bool(add_bump_ball_layers)
  elif inferred is not None:
    should_add_layers = bool(
        die_clean and bga_clean and not inferred["has_bump_or_ball"]
    )
  else:
    should_add_layers = bool(die_clean and bga_clean)

  auto_inspect_spd = not local_inspected and not (
      cleaned_g_nets and (die_clean or bga_clean or mode_canonical == "EPA")
  )

  lines = [
      f"sigrity::open document {{{proj_base}}} {{!}}",
      "sigrity::update option -suppressWarning {1} {!}",
      f"sigrity::update Mode {{{mode_canonical}}}",
  ]

  if die_clean:
    tokens.append(("die_component", die_clean))
  if bga_clean:
    tokens.append(("bga_component", bga_clean))

  if die_clean and bga_clean and should_add_layers:
    lines.extend([
        (
            "sigrity::update PackageType -dieType {0} -bgaType {0}"
            " -attachType {1} {!}"
        ),
        (
            f"sigrity::update Circuits -dieCkts {{{die_clean}}}"
            f" -boardCkts {{{bga_clean}}} {{!}}"
        ),
        f"sigrity::add Layer {{bump}} -above -circuit {{{die_clean}}} {{!}}",
        f"sigrity::add Layer {{ball}} -under -circuit {{{bga_clean}}} {{!}}",
        (
            f"sigrity::update Attributes -circuit {{{die_clean}}}"
            " -Dmax {0.1e-3} -D1 {0.08e-3} -D2 {0.08e-3}"
            " -HT {0.1e-3} -conductivity {5.0e+7}"
        ),
        (
            f"sigrity::update Attributes -circuit {{{bga_clean}}}"
            " -Dmax {0.4e-3} -D1 {0.3e-3} -D2 {0.3e-3}"
            " -HT {0.3e-3} -conductivity {5.0e+7}"
        ),
    ])
  elif die_clean or bga_clean:
    ckt_args: list[str] = []
    if die_clean:
      ckt_args.append(f"-dieCkts {{{die_clean}}}")
    if bga_clean:
      ckt_args.append(f"-boardCkts {{{bga_clean}}}")
    lines.append(f"sigrity::update Circuits {' '.join(ckt_args)} {{!}}")

  if mode_canonical == "Extraction":
    lines.extend([
        "sigrity::update ExtractionFreq {100}",
        "sigrity::update cpline -risetime {100} -percent {3} -all",
        "sigrity::update ExtractorModuleType {0} {!}",
        "sigrity::update SimType {Net-based} {!}",
        (
            "sigrity::update option -AutoGenXIMReport {1}"
            " -ExportLCMatrices {1} {!}"
        ),
        "sigrity::update net selected 1 -all {!}",
    ])
    for g_net in cleaned_g_nets:
      tokens.append(("ground_nets", g_net))
      lines.append(f"sigrity::move net {{GroundNets}} {{{g_net}}} {{!}}")
    for p_net in cleaned_p_nets:
      tokens.append(("power_nets", p_net))
      lines.append(f"sigrity::move net {{PowerNets}} {{{p_net}}} {{!}}")
    if cleaned_g_nets:
      lines.append(f"sigrity::update RefNet {{{cleaned_g_nets[0]}}}")
  else:
    lines.append("sigrity::update net selected 1 -all {!}")
    for g_net in cleaned_g_nets:
      tokens.append(("ground_nets", g_net))
      lines.append(f"sigrity::move net {{GroundNets}} {{{g_net}}} {{!}}")
    for p_net in cleaned_p_nets:
      tokens.append(("power_nets", p_net))
      lines.append(f"sigrity::move net {{PowerNets}} {{{p_net}}} {{!}}")
    lines.extend([
        (
            "sigrity::update PGAnalysis -i {1} -b {0} -freq {1.0} -g {0}"
            " -d {1} -l {0} -p {0} -all {!}"
        ),
        "sigrity::update ReturnNet -Auto {!}",
        "sigrity::update option -AutoGenXIMReport {1} {!}",
    ])

  lines.append("sigrity::save {xtractim_saved.spd} {!}")
  if solve:
    lines.append("sigrity::begin Simul {!}")
    lines.append("sigrity::save {xtractim_saved.spd} {!}")
  lines.append("sigrity::exit -nosave {!}")
  return TemplatePlan(
      app_name="XtractIM",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(project_path,),
      expected_outputs=(
          "xtractim_saved.spd",
          "*.ibs",
          "*.ckt",
          "*.pkg",
          "*.csv",
          "*.htm",
      ),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "XtractIM_PackageModel",
          "mode": mode_canonical,
          "project_file": proj_base,
          "ground_nets": cleaned_g_nets,
          "power_nets": cleaned_p_nets,
          "die_component": die_clean,
          "bga_component": bga_clean,
          "add_bump_ball_layers": add_bump_ball_layers,
          "auto_inspect_spd": auto_inspect_spd,
          "solve": bool(solve),
      },
  )


def build_broadband_spice_plan(
    *,
    touchstone_path: str,
    output_subckt: str = "channel_fit.cir",
    engine: str = "Broadband SPICE",
) -> TemplatePlan:
  """Builds a Broadband SPICE passive macromodel fit plan (`BbsCon.exe -b -Checking`)."""
  snp_base = staged_basename(touchstone_path, field_name="touchstone_path")
  subckt_base = staged_basename(output_subckt, field_name="output_subckt")
  eng_key = _norm_key(engine or "Broadband SPICE")

  warnings: list[str] = []
  if os.path.isfile(touchstone_path):
    dc_check = typed_parsers.parse_touchstone_dcfitted(
        touchstone_path, require_dc=False
    )
    if dc_check.get("ok") and not dc_check.get("has_dc_point"):
      warnings.append(
          f"Input Touchstone {snp_base!r} starts at "
          f"f0={dc_check.get('freq_start_hz')} Hz without a 0 Hz DC point; "
          "pass '*_DCfitted_Customized.sNp' for DC-accurate SPICE macromodels."
      )

  tokens: list[tuple[str, str]] = [
      ("touchstone_path", touchstone_path),
      ("snp_base", snp_base),
      ("output_subckt", output_subckt),
      ("subckt_base", subckt_base),
  ]

  if eng_key not in ("broadbandspice", "02broadbandspice", "bbs", "bbscon"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Unsupported Broadband SPICE engine {engine!r}; choose 'Broadband"
        " SPICE'.",
    )

  # `BbsCon.exe -b -PSBroadbandSPICE -Checking <snp_base>` verifies passivity,
  # causality, and reciprocity on the staged `.sNp` without `-i/-o` CLI traps.
  return TemplatePlan(
      app_name="Broadband SPICE",
      language="cli",
      script="",
      cli_args=("-Checking", snp_base),
      input_files=(touchstone_path,),
      expected_outputs=(subckt_base, "*.ckt", "*.cir", "*BBSckt.txt", "*.log"),
      token_checks=tuple(tokens),
      warnings=tuple(warnings),
      metadata={
          "workflow": "BroadbandSPICE_BbsCon",
          "input_touchstone": snp_base,
          "output_subckt": subckt_base,
      },
  )


def build_translator_plan(
    *,
    translator: str,
    input_path: str,
    output_spd: str = "board.spd",
    layer_map_path: str = "",
    tech_path: str = "",
    spdlinks_format: str = "",
) -> TemplatePlan:
  """Builds a headless `*Con.exe -b` CAD-to-`.spd` layout translation plan."""
  t_key = _norm_key(translator)
  canonical = VALID_TRANSLATORS.get(t_key)
  if canonical is None:
    valid_names = sorted(set(VALID_TRANSLATORS.values()))
    raise TemplateError(
        "UNKNOWN_TRANSLATOR",
        (
            f"Unknown CAD translator {translator!r}. Choose one of the 7 "
            f"registered '*Con.exe' translators: {', '.join(valid_names)}."
        ),
    )

  in_base = staged_basename(input_path, field_name="input_path")
  out_base = staged_basename(output_spd, field_name="output_spd")
  tokens: list[tuple[str, str]] = [
      ("translator", translator),
      ("input_path", input_path),
      ("in_base", in_base),
      ("output_spd", output_spd),
      ("out_base", out_base),
  ]
  inputs = [input_path]

  if canonical in ("Gds2Spd", "Oasis2Spd"):
    src_flag = "-gds" if canonical == "Gds2Spd" else "-oasis"
    cli_list = [src_flag, in_base]
    if layer_map_path.strip():
      map_base = staged_basename(layer_map_path, field_name="layer_map_path")
      tokens.extend(
          [("layer_map_path", layer_map_path), ("map_base", map_base)]
      )
      inputs.append(layer_map_path)
      cli_list.extend(["-map", map_base])
    if tech_path.strip():
      tech_base = staged_basename(tech_path, field_name="tech_path")
      tokens.extend([("tech_path", tech_path), ("tech_base", tech_base)])
      inputs.append(tech_path)
      cli_list.extend(["-tech", tech_base])
    cli_list.extend(["-spd", out_base, "-log", "translation.log"])
  elif canonical == "SPDLinks":
    ext = os.path.splitext(in_base)[1].lower()
    fmt_raw = spdlinks_format.strip().lower().lstrip("-")
    if fmt_raw:
      fmt_flag = f"-{fmt_raw}"
      if fmt_flag not in _SPDLINKS_EXT_FLAGS.values():
        raise TemplateError(
            "INVALID_ARGUMENT",
            f"Unsupported SPDLinks format {spdlinks_format!r}; choose brd, mcm,"
            " sip, pcf, or ftf.",
        )
    else:
      fmt_flag = _SPDLINKS_EXT_FLAGS.get(ext, "-brd")
    cli_list = [fmt_flag, in_base, out_base]
  else:
    cli_list = [in_base, out_base, "-log", "translation.log"]

  return TemplatePlan(
      app_name=canonical,
      language="cli",
      script="",
      cli_args=tuple(cli_list),
      input_files=tuple(inputs),
      expected_outputs=(out_base, "translation.log"),
      token_checks=tuple(tokens),
      metadata={
          "workflow": f"{canonical}_Translate",
          "translator": canonical,
          "input_file": in_base,
          "output_spd": out_base,
      },
  )


def build_extracta_plan(
    *,
    brd_path: str,
    views: Sequence[str] | None = None,
) -> TemplatePlan:
  """Builds an Allegro `extracta.exe -q -s -k` ASCII database dump plan."""
  brd_base = staged_basename(brd_path, field_name="brd_path")
  tokens: list[tuple[str, str]] = [
      ("brd_path", brd_path),
      ("brd_base", brd_base),
  ]

  requested_views = [
      str(v).strip() for v in views or ("NET",) if str(v).strip()
  ]
  if not requested_views:
    requested_views = ["NET"]

  cmd_blocks: list[str] = []
  resolved_view_names: list[str] = []
  resolved_view_fields: list[list[str]] = []
  for idx, v_raw in enumerate(requested_views):
    tokens.append((f"views[{idx}]", v_raw))
    upper = v_raw.upper()
    if upper in _EXTRACTA_PRESET_VIEWS:
      table_name, fields = _EXTRACTA_PRESET_VIEWS[upper]
      block = "\n".join([table_name, *fields, "END"])
      cmd_blocks.append(block)
      resolved_view_names.append(table_name)
      resolved_view_fields.append(list(fields))
    elif "\n" in v_raw:
      # Caller passed a multi-line view block; token check above catches raw \n
      # unless normalized, so reject multi-line injection and require view names
      # or `TABLE:FIELD1,FIELD2` specs.
      cmd_blocks.append(v_raw)
      raw_lines = [ln.strip() for ln in v_raw.splitlines() if ln.strip()]
      resolved_view_names.append(raw_lines[0].upper() if raw_lines else upper)
      resolved_view_fields.append(
          [ln for ln in raw_lines[1:] if ln.upper() != "END"]
      )
    elif ":" in v_raw:
      tbl, rhs = v_raw.split(":", 1)
      flds = [f.strip() for f in rhs.split(",") if f.strip()]
      if not tbl.strip() or not flds:
        raise TemplateError(
            "INVALID_ARGUMENT",
            f"Invalid custom extracta view spec {v_raw!r}; use"
            " 'TABLE:FIELD1,FIELD2'.",
        )
      cmd_blocks.append("\n".join([tbl.strip(), *flds, "END"]))
      resolved_view_names.append(tbl.strip())
      resolved_view_fields.append(flds)
    else:
      cmd_blocks.append("\n".join([upper, f"{upper}_NAME", "END"]))
      resolved_view_names.append(upper)
      resolved_view_fields.append([f"{upper}_NAME"])

  view_file_text = "\n\n".join(cmd_blocks) + "\n"
  return TemplatePlan(
      app_name="Extracta",
      language="cli",
      script="",
      cli_args=(
          "-q",
          "-s",
          "-k",
          brd_base,
          "extracta_views.txt",
          "extracta_dump.txt",
      ),
      aux_files=(("extracta_views.txt", view_file_text),),
      input_files=(brd_path,),
      expected_outputs=("extracta_dump.txt",),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "Allegro_Extracta",
          "brd_file": brd_base,
          "views": resolved_view_names,
          "view_fields": resolved_view_fields,
          "view_command_file": "extracta_views.txt",
          "output_file": "extracta_dump.txt",
      },
  )


def build_pspice_plan(
    *,
    netlist_path: str,
) -> TemplatePlan:
  """Builds a Cadence PSpice (`psp_cmd.exe <deck.cir>`) batch simulation plan."""
  cir_base = staged_basename(netlist_path, field_name="netlist_path")
  stem, _ = os.path.splitext(cir_base)
  out_name = f"{stem}.out"
  tokens: list[tuple[str, str]] = [
      ("netlist_path", netlist_path),
      ("cir_base", cir_base),
  ]

  warnings: list[str] = []
  if os.path.isfile(netlist_path):
    try:
      with open(netlist_path, "r", encoding="utf-8", errors="replace") as fp:
        deck_text = fp.read(65_536)
      for raw_line in deck_text.splitlines():
        stripped = raw_line.strip()
        if stripped.upper().startswith((".PRINT", ".FOUR")):
          bad_nodes = _PSPICE_UNBRACKETED_NODE_RE.findall(stripped)
          if bad_nodes:
            warnings.append(
                f"PSpice directive {stripped!r} uses unbracketed alphanumeric "
                f"node(s) {bad_nodes}; wrap node names in brackets such as "
                f"V([{bad_nodes[0]}]) to avoid ORPSIM-15090 / ORPSIM-16306."
            )
      if ".FOUR" in deck_text.upper() and "NUMDGT" not in deck_text.upper():
        warnings.append(
            "Netlist uses .FOUR without '.OPTIONS NUMDGT=8'; add NUMDGT=8 for "
            "9-digit harmonic precision."
        )
    except OSError:
      pass

  return TemplatePlan(
      app_name="PSpice",
      language="cli",
      script="",
      cli_args=(cir_base,),
      input_files=(netlist_path,),
      expected_outputs=(out_name, f"{stem}.csd", f"{stem}.dat"),
      token_checks=tuple(tokens),
      warnings=tuple(warnings),
      metadata={
          "workflow": "PSpice_Batch",
          "netlist_file": cir_base,
          "output_file": out_name,
      },
  )
