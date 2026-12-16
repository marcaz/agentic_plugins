"""Tcl and Python template generators for PowerDC, PowerSI, PowerTree, and OptimizePI.

Generates deterministic, zero-interpolation solver batch scripts from documented
syntax; live status in `matrix.json` (`sigrity::update workflow ...
-workflowkey`,
`pdcResist` CSV excitation, `pdcVRM` / `pdcSink` IR-drop setup, PowerSI
`EXTRACTION` Touchstone output with 0 Hz validation, TraceCheck
`-isCoupline/-isImpedance`, `sigrity::pwt::*` inside PowerDC, and OptimizePI
`-PSOptimizePI_20`). All generated scripts are inspected by `script_guard`
before execution.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import math
import os
import re
from typing import Any

PORT_ROLE_ORDER: tuple[str, str, str] = ("soc", "pmic", "sense")

_UNSAFE_TCL_TOKEN_RE = re.compile(r"[\r\n\x00{}]")
_UNSAFE_LINE_TOKEN_RE = re.compile(r"[\r\n\x00]")

DOC_ONLY_TCL_COMMANDS: tuple[str, ...] = (
    "sigrity::update simu -startFreq",
    "sigrity::load powerTree",
    "sigrity::apply powerTree",
    "sigrity::pwt::design open",
    "sigrity::begin Simul",
    "sigrity::update PGAnalysis -i",
    "sigrity::update ReturnNet -Auto",
    "sigrity::begin simulation -fileName",
    "sigrity::end simulation -fileName",
    "sigrity::set pdcAccuracyMode",
    "sigrity::process polygonSimplify",
    "sigrity::Rearrange portorder",
    "sigrity::update circuit",
    "sigrity::add pdcConPlaneLayer",
    "-autoExportDist2Txt",
)


def detect_doc_only_warnings(script: str) -> tuple[str, ...]:
  """Returns a warning entry when `script` uses documented-only Tcl syntax."""
  active_lines = [
      ln
      for ln in (script or "").splitlines()
      if ln.strip() and not ln.lstrip().startswith("#")
  ]
  if not active_lines:
    return ()
  joined = "\n".join(active_lines)
  matched = [cmd for cmd in DOC_ONLY_TCL_COMMANDS if cmd in joined]
  if not matched:
    return ()
  return (f"documented syntax, not yet live-verified: {', '.join(matched)}",)


class TemplateError(Exception):  # pylint: disable=g-bad-exception-name
  """Structured validation error raised by typed workflow template builders."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message


@dataclasses.dataclass(frozen=True)
class TemplatePlan:
  """Complete execution specification produced by a typed workflow template."""

  app_name: str
  language: str
  script: str
  cli_args: tuple[str, ...] = ()
  aux_files: tuple[tuple[str, str], ...] = ()
  input_files: tuple[str, ...] = ()
  expected_outputs: tuple[str, ...] = ()
  token_checks: tuple[tuple[str, str], ...] = ()
  warnings: tuple[str, ...] = ()
  metadata: dict[str, Any] = dataclasses.field(default_factory=dict)

  def __post_init__(self) -> None:
    if self.language == "tcl":
      doc_warnings = detect_doc_only_warnings(self.script)
      missing = [w for w in doc_warnings if w not in self.warnings]
      if missing:
        object.__setattr__(self, "warnings", (*self.warnings, *missing))


def staged_basename(path: str, *, field_name: str = "path") -> str:
  """Returns the staged basename inside the job workdir for an input path."""
  cleaned = (path or "").strip()
  if not cleaned:
    raise TemplateError(
        "INVALID_ARGUMENT", f"Parameter '{field_name}' must be non-empty."
    )
  base = os.path.basename(cleaned.replace("\\", "/"))
  if not base or base in (".", ".."):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Parameter '{field_name}' does not name a valid file: {path!r}.",
    )
  return base


def check_finite_number(
    value: float | int,
    *,
    field_name: str,
    allow_zero: bool = True,
    require_positive: bool = False,
) -> float:
  """Validates that a numeric solver parameter is finite and within bounds."""
  fval = float(value)
  if math.isnan(fval) or math.isinf(fval):
    raise TemplateError(
        "INVALID_ARGUMENT", f"Parameter '{field_name}' must be finite."
    )
  if require_positive and (fval < 0.0 or (not allow_zero and fval == 0.0)):
    bound = ">= 0" if allow_zero else "> 0"
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Parameter '{field_name}' must be {bound}, got {value!r}.",
    )
  return fval


def inspect_template_tokens(plan: TemplatePlan) -> dict[str, Any] | None:
  """Detects Tcl brace/newline breakouts or control-character injections."""
  pattern = (
      _UNSAFE_TCL_TOKEN_RE if plan.language == "tcl" else _UNSAFE_LINE_TOKEN_RE
  )
  for field_name, raw_val in plan.token_checks:
    if pattern.search(raw_val):
      return {
          "code": "BLOCKED_TEMPLATE_ESCAPE",
          "message": (
              f"Parameter {field_name!r} contains disallowed template control "
              f"or brace characters: {raw_val!r}."
          ),
          "line": 1,
      }
  return None


def _fmt_num(val: float) -> str:
  if val == 0.0:
    return "0"
  return f"{val:.12g}"


def sort_ports_by_role(
    ports: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
  """Orders port definitions canonically by role (`soc`, `pmic`, `sense`)."""
  if not ports:
    return []
  role_rank = {role: idx for idx, role in enumerate(PORT_ROLE_ORDER)}
  indexed = list(enumerate(ports))
  indexed.sort(
      key=lambda item: (
          role_rank.get(str(item[1].get("role") or "").strip().lower(), 99),
          item[0],
      )
  )
  return [dict(p) for _, p in indexed]


def build_powerdc_rm_plan(
    *,
    spd_path: str,
    pairs: Sequence[Mapping[str, Any]] | None = None,
    power_nets: Sequence[str] | None = None,
    ground_nets: Sequence[str] | None = None,
    temperature_c: float = 25.0,
    max_edge_m: float = 0.0,
    accuracy_mode: int | None = None,
) -> TemplatePlan:
  """Builds a PowerDC `ResistanceMeasurement` Tcl + CSV workflow plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  temp_val = check_finite_number(temperature_c, field_name="temperature_c")
  edge_val = check_finite_number(
      max_edge_m,
      field_name="max_edge_m",
      allow_zero=True,
      require_positive=True,
  )

  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
  ]
  csv_lines = [
      "Item Name,Measure Type,Positive Pin/Net,Negative"
      " Pin/Net,Resistance,inductance"
  ]
  normalized_pairs: list[dict[str, str]] = []
  for idx, raw_pair in enumerate(pairs or ()):
    item_name = str(raw_pair.get("name") or f"RM_{idx + 1}").strip()
    mtype = str(raw_pair.get("measure_type") or "L2L").strip()
    block1 = str(
        raw_pair.get("block1")
        or raw_pair.get("positive")
        or raw_pair.get("pin1")
        or ""
    ).strip()
    block2 = str(
        raw_pair.get("block2")
        or raw_pair.get("negative")
        or raw_pair.get("pin2")
        or ""
    ).strip()
    if not block1 or not block2:
      raise TemplateError(
          "INVALID_ARGUMENT",
          f"RM pair #{idx + 1} requires non-empty 'block1' and 'block2'.",
      )
    tokens.extend([
        (f"pairs[{idx}].name", item_name),
        (f"pairs[{idx}].measure_type", mtype),
        (f"pairs[{idx}].block1", block1),
        (f"pairs[{idx}].block2", block2),
    ])
    csv_lines.append(f"{item_name},{mtype},{block1},{block2},0,0")
    normalized_pairs.append({
        "name": item_name,
        "measure_type": mtype,
        "block1": block1,
        "block2": block2,
    })

  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {PowerDC}"
          " -workflowkey {ResistanceMeasurement} {!}"
      ),
      "sigrity::update option -suppressWarning {1} {!}",
      "sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}",
  ]

  for pnet in power_nets or ():
    p_clean = str(pnet).strip()
    if p_clean:
      tokens.append(("power_nets", p_clean))
      lines.append(f"sigrity::update net selected 1 {{{p_clean}}} {{!}}")
      lines.append(f"sigrity::move net {{PowerNets}} {{{p_clean}}} {{!}}")

  for gnet in ground_nets or ():
    g_clean = str(gnet).strip()
    if g_clean:
      tokens.append(("ground_nets", g_clean))
      lines.append(f"sigrity::update net selected 1 {{{g_clean}}} {{!}}")
      lines.append(f"sigrity::move net {{GroundNets}} {{{g_clean}}} {{!}}")

  if accuracy_mode is not None:
    acc_flag = 1 if int(accuracy_mode) else 0
    if edge_val > 0.0:
      lines.append(
          f"sigrity::set pdcAccuracyMode {{{acc_flag}}}"
          f" -MaxEdgeLength {{{_fmt_num(edge_val)}}} {{!}}"
      )
    else:
      lines.append(f"sigrity::set pdcAccuracyMode {{{acc_flag}}} {{!}}")
  elif edge_val > 0.0:
    lines.append(
        f"sigrity::update option -MaxEdgeLength {{{_fmt_num(edge_val)}}} {{!}}"
    )

  aux_files: list[tuple[str, str]] = []
  if normalized_pairs:
    aux_files.append(("rm_pairs.csv", "\n".join(csv_lines) + "\n"))
    lines.append("sigrity::add pdcResist -csvfile {rm_pairs.csv} {!}")

  lines.extend([
      (
          f"sigrity::update option -GlobalTemperature {{{_fmt_num(temp_val)}}}"
          " {!}"
      ),
      (
          "sigrity::update option -AutoSaveSimulationResult {1}"
          " -AutoSaveExcelResult {1} {!}"
      ),
      "sigrity::update option -DisableSavingResult2OutputDirectory {0} {!}",
      "sigrity::save {pdc_rm_saved.spd} {!}",
      "sigrity::begin simulation {!}",
      "sigrity::save pdcResults {SimulationResult.xml} {!}",
      "sigrity::save {pdc_rm_saved.spd} {!}",
      "sigrity::exit -nosave {!}",
  ])

  return TemplatePlan(
      app_name="PowerDC",
      language="tcl",
      script="\n".join(lines) + "\n",
      aux_files=tuple(aux_files),
      input_files=(spd_path,),
      expected_outputs=("SimulationResult.xml", "Resis.csv"),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "ResistanceMeasurement",
          "pair_count": len(normalized_pairs),
          "pairs": normalized_pairs,
          "temperature_c": temp_val,
      },
  )


def build_powerdc_irdrop_plan(
    *,
    spd_path: str,
    vrms: Sequence[Mapping[str, Any]] | None = None,
    sinks: Sequence[Mapping[str, Any]] | None = None,
    power_nets: Sequence[str] | None = None,
    ground_nets: Sequence[str] | None = None,
    export_layers: Sequence[str] | None = None,
    temperature_c: float = 25.0,
    max_edge_m: float = 0.0,
) -> TemplatePlan:
  """Builds a PowerDC `IRDropAnalysis` Tcl workflow plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  temp_val = check_finite_number(temperature_c, field_name="temperature_c")
  edge_val = check_finite_number(
      max_edge_m,
      field_name="max_edge_m",
      allow_zero=True,
      require_positive=True,
  )

  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
  ]
  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {PowerDC}"
          " -workflowkey {IRDropAnalysis} {!}"
      ),
      "sigrity::update option -suppressWarning {1} {!}",
  ]

  cleaned_p_nets = [str(p).strip() for p in power_nets or () if str(p).strip()]
  cleaned_g_nets = [str(g).strip() for g in ground_nets or () if str(g).strip()]
  if cleaned_p_nets or cleaned_g_nets:
    lines.append("sigrity::update net selected 0 -all {!}")

  for p_clean in cleaned_p_nets:
    tokens.append(("power_nets", p_clean))
    lines.append(f"sigrity::update net selected 1 {{{p_clean}}} {{!}}")
    lines.append(f"sigrity::move net {{PowerNets}} {{{p_clean}}} {{!}}")

  for g_clean in cleaned_g_nets:
    tokens.append(("ground_nets", g_clean))
    lines.append(f"sigrity::update net selected 1 {{{g_clean}}} {{!}}")
    lines.append(f"sigrity::move net {{GroundNets}} {{{g_clean}}} {{!}}")

  vrm_specs: list[dict[str, Any]] = []
  for idx, vrm in enumerate(vrms or ()):
    v_name = str(vrm.get("name") or vrm.get("ckt") or f"VRM_{idx + 1}").strip()
    voltage = check_finite_number(
        float(vrm.get("voltage", 1.0)),
        field_name=f"vrms[{idx}].voltage",
        allow_zero=False,
        require_positive=True,
    )
    pos_net = str(vrm.get("power_net") or vrm.get("positive") or "VDD").strip()
    neg_net = str(vrm.get("ground_net") or vrm.get("negative") or "GND").strip()
    ckt_ref = str(vrm.get("ckt") or v_name).strip()
    tokens.extend([
        (f"vrms[{idx}].name", v_name),
        (f"vrms[{idx}].ckt", ckt_ref),
        (f"vrms[{idx}].power_net", pos_net),
        (f"vrms[{idx}].ground_net", neg_net),
    ])
    lines.append(
        f"sigrity::add pdcVRM -auto -net {{{pos_net},{neg_net}}}"
        f" -ckt {{{ckt_ref}}} -voltage {{{_fmt_num(voltage)}}} {{!}}"
    )
    vrm_specs.append({
        "name": v_name,
        "ckt": ckt_ref,
        "voltage": voltage,
        "power_net": pos_net,
        "ground_net": neg_net,
    })

  sink_specs: list[dict[str, Any]] = []
  default_nom_v = vrm_specs[0]["voltage"] if vrm_specs else 1.0
  for idx, sink in enumerate(sinks or ()):
    s_name = str(
        sink.get("name") or sink.get("ckt") or f"SINK_{idx + 1}"
    ).strip()
    current = check_finite_number(
        float(sink.get("current", 1.0)),
        field_name=f"sinks[{idx}].current",
        allow_zero=True,
        require_positive=True,
    )
    nom_v = check_finite_number(
        float(sink.get("voltage", default_nom_v)),
        field_name=f"sinks[{idx}].voltage",
        allow_zero=False,
        require_positive=True,
    )
    pos_net = str(
        sink.get("power_net") or sink.get("positive") or "VDD"
    ).strip()
    neg_net = str(
        sink.get("ground_net") or sink.get("negative") or "GND"
    ).strip()
    ckt_ref = str(sink.get("ckt") or s_name).strip()
    tokens.extend([
        (f"sinks[{idx}].name", s_name),
        (f"sinks[{idx}].ckt", ckt_ref),
        (f"sinks[{idx}].power_net", pos_net),
        (f"sinks[{idx}].ground_net", neg_net),
    ])
    lines.append(
        f"sigrity::add pdcSink -auto -net {{{pos_net},{neg_net}}}"
        f" -ckt {{{ckt_ref}}} -model {{Equal Current}}"
        f" -voltage {{{_fmt_num(nom_v)}}} -current {{{_fmt_num(current)}}}"
        " -autoAddNodesOnPads {Enable} {!}"
    )
    sink_specs.append({
        "name": s_name,
        "ckt": ckt_ref,
        "current": current,
        "voltage": nom_v,
        "power_net": pos_net,
        "ground_net": neg_net,
    })

  for lyr in export_layers or ():
    l_clean = str(lyr).strip()
    if l_clean:
      tokens.append(("export_layers", l_clean))
      layer_token = l_clean if "$" in l_clean else f"Signal${l_clean}"
      lines.append(f"sigrity::add pdcConPlaneLayer {{{layer_token}}} {{!}}")
  if export_layers:
    lines.append("sigrity::update option -autoExportDist2Txt {1} {!}")
    lines.append("sigrity::update option AutoExportDistFormat {1} {!}")

  if edge_val > 0.0:
    lines.append(
        f"sigrity::update option -MaxEdgeLength {{{_fmt_num(edge_val)}}} {{!}}"
    )

  lines.extend([
      (
          f"sigrity::update option -GlobalTemperature {{{_fmt_num(temp_val)}}}"
          " {!}"
      ),
      (
          "sigrity::update option -AutoSaveSimulationResult {1}"
          " -AutoSaveExcelResult {1} -AutoSavePlotResult {1} {!}"
      ),
      "sigrity::update option -DisableSavingResult2OutputDirectory {0} {!}",
      "sigrity::save {pdc_irdrop_saved.spd} {!}",
      "sigrity::begin simulation {!}",
      "sigrity::save pdcResults {SimulationResult.xml} {!}",
      "sigrity::save {pdc_irdrop_saved.spd} {!}",
      "sigrity::exit -nosave {!}",
  ])

  return TemplatePlan(
      app_name="PowerDC",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(spd_path,),
      expected_outputs=("SimulationResult.xml", "Sink.csv", "SinkPin.csv"),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "IRDropAnalysis",
          "vrm_count": len(vrm_specs),
          "sink_count": len(sink_specs),
          "vrms": vrm_specs,
          "sinks": sink_specs,
          "nominal_voltage_v": default_nom_v,
          "sink_current_a": sink_specs[0]["current"] if sink_specs else 1.0,
      },
  )


def build_powersi_sparams_plan(
    *,
    spd_path: str,
    f_start_hz: float = 0.0,
    f_stop_hz: float = 20_000_000_000.0,
    f_step_hz: float = 50_000_000.0,
    sweep_type: str = "linear",
    short_components: Sequence[str] | None = None,
    ports: Sequence[Mapping[str, Any]] | None = None,
) -> TemplatePlan:
  """Builds a PowerSI `EXTRACTION` Touchstone S-parameter Tcl workflow plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  f0 = check_finite_number(
      f_start_hz,
      field_name="f_start_hz",
      allow_zero=True,
      require_positive=True,
  )
  f1 = check_finite_number(
      f_stop_hz, field_name="f_stop_hz", allow_zero=False, require_positive=True
  )
  df = check_finite_number(
      f_step_hz, field_name="f_step_hz", allow_zero=False, require_positive=True
  )
  if f1 <= f0:
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"f_stop_hz ({f1}) must be strictly greater than f_start_hz ({f0}).",
    )
  sw_type = (sweep_type or "linear").strip().lower()
  if sw_type not in ("linear", "adaptive", "log"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Unsupported sweep_type {sweep_type!r}; choose linear, adaptive, or"
        " log.",
    )

  warnings: list[str] = []
  include_dc = f0 == 0.0
  if not include_dc:
    warnings.append(
        f"f_start_hz={f0} Hz omits the 0 Hz DC point; set f_start_hz=0.0 and "
        "read '*_DCfitted_Customized.sNp' for transient SPICE convergence."
    )

  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
  ]
  ordered_ports = sort_ports_by_role(ports)
  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {PowerSI}"
          " -workflowkey {EXTRACTION} {!}"
      ),
      "sigrity::update option -suppressWarning {1} {!}",
      "sigrity::update option -ResultFileHasTouchstone {1} {!}",
  ]

  for refdes in short_components or ():
    ref_clean = str(refdes).strip()
    if ref_clean:
      tokens.append(("short_components", ref_clean))
      lines.append(
          f"sigrity::update circuit {{{ref_clean}}}"
          " -manual {enable} -model {short} {!}"
      )

  for idx, port_spec in enumerate(ordered_ports):
    p_name = str(port_spec.get("name") or f"Port_{idx + 1}").strip()
    tokens.append((f"ports[{idx}].name", p_name))

  if ordered_ports:
    port_names = " ".join(
        str(p.get("name") or f"Port_{i + 1}").strip()
        for i, p in enumerate(ordered_ports)
    )
    indices = " ".join(str(i + 1) for i in range(len(ordered_ports)))
    lines.append(
        f"sigrity::Rearrange portorder -PortName {{{port_names}}}"
        f" -Index {{{indices}}} {{!}}"
    )

  lines.extend([
      "sigrity::save {psi_extract_saved.spd} {!}",
      "sigrity::begin simulation {!}",
      "sigrity::save {psi_extract_saved.spd} {!}",
      "sigrity::close document {psi_extract_saved.spd} {!}",
      "sigrity::exit -nosave {!}",
  ])

  return TemplatePlan(
      app_name="PowerSI",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(spd_path,),
      expected_outputs=("*_DCfitted_Customized.s*p", "*.s*p"),
      token_checks=tuple(tokens),
      warnings=tuple(warnings),
      metadata={
          "workflow": "EXTRACTION",
          "f_start_hz": f0,
          "f_stop_hz": f1,
          "f_step_hz": df,
          "sweep_type": sw_type,
          "dc_fitted_customized": include_dc,
          "port_role_order": list(PORT_ROLE_ORDER),
          "ordered_ports": ordered_ports,
      },
  )


def build_powersi_tracecheck_plan(
    *,
    spd_path: str,
    nets: Sequence[str] | None = None,
    ground_nets: Sequence[str] | None = None,
    diff_pairs: Sequence[Sequence[str]] | None = None,
) -> TemplatePlan:
  """Builds a PowerSI `TraceCheck` impedance & coupling Tcl workflow plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
  ]

  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {PowerSI}"
          " -workflowkey {TraceCheck} {!}"
      ),
  ]

  for gnet in ground_nets or ():
    g_clean = str(gnet).strip()
    if g_clean:
      tokens.append(("ground_nets", g_clean))
      lines.append(f"sigrity::move net {{GroundNets}} {{{g_clean}}} {{!}}")

  cleaned_pairs: list[tuple[str, str]] = []
  for idx, pair in enumerate(diff_pairs or ()):
    if len(pair) != 2:
      raise TemplateError(
          "INVALID_ARGUMENT",
          f"diff_pairs[{idx}] must contain exactly 2 net names, got {pair!r}.",
      )
    p_net = str(pair[0]).strip()
    n_net = str(pair[1]).strip()
    tokens.extend(
        [(f"diff_pairs[{idx}][0]", p_net), (f"diff_pairs[{idx}][1]", n_net)]
    )
    lines.append(f"sigrity::add diffPair {{{p_net}}} {{{n_net}}} {{!}}")
    cleaned_pairs.append((p_net, n_net))

  selected_nets: list[str] = []
  for net in nets or ():
    n_clean = str(net).strip()
    if n_clean:
      tokens.append(("nets", n_clean))
      lines.append(f"sigrity::update net selected 1 {{{n_clean}}} {{!}}")
      selected_nets.append(n_clean)

  lines.extend([
      (
          "sigrity::update option -isCoupline {1} -isImpedance {1}"
          " -netsForTraceCheck {allSignal} {!}"
      ),
      "sigrity::save {psi_tracecheck_saved.spd} {!}",
      "sigrity::begin simulation {!}",
      "sigrity::save {psi_tracecheck_saved.spd} {!}",
      "sigrity::close document {psi_tracecheck_saved.spd} {!}",
      "sigrity::exit -nosave {!}",
  ])

  return TemplatePlan(
      app_name="PowerSI",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(spd_path,),
      expected_outputs=(
          "TraceCKResult_*.xml",
          "*_ImpSum_*.csv",
          "*_DiffImpSum_*.csv",
          "*_CplSum_*.csv",
      ),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "TraceCheck",
          "selected_nets": selected_nets,
          "diff_pairs": [list(p) for p in cleaned_pairs],
      },
  )


_SPD_CONNECT_BLOCK_RE = re.compile(
    r"(?ims)^\.Connect\s+(\S+)\s+\S+\s*$(.*?)^\.EndC\b"
)
_SPD_COMPONENT_BLOCK_RE = re.compile(
    r"(?ims)^Component\s+(\S+)\b(.*?)^\.EndComponent\b"
)
_SPD_PIN_NET_LINE_RE = re.compile(r"^\s*([^\s+*]+)\s+\S*?::([^\s:]+)")


def infer_spd_powertree_pins(
    spd_text: str, ground_nets: Sequence[str] | None = None
) -> tuple[str, str] | None:
  """Infers `(pos_pin, neg_pins)` (`RefDes.Pin`) from `.spd` connectivity blocks."""
  g_upper = {
      str(g).strip().upper()
      for g in ground_nets or ("GND", "VSS", "0")
      if str(g).strip()
  } | {"GND", "VSS", "0"}

  comp_blocks: list[tuple[str, str]] = list(
      _SPD_CONNECT_BLOCK_RE.findall(spd_text)
  ) + list(_SPD_COMPONENT_BLOCK_RE.findall(spd_text))
  all_pos: list[str] = []
  all_neg: list[str] = []
  for refdes, body in comp_blocks:
    comp_pos: list[str] = []
    comp_neg: list[str] = []
    for raw_ln in body.splitlines():
      m_pin = _SPD_PIN_NET_LINE_RE.match(raw_ln)
      if not m_pin:
        continue
      pin_id, net_name = m_pin.group(1), m_pin.group(2)
      if pin_id.startswith("+") or pin_id.lower() in ("layer", "pinlist"):
        continue
      ref_pin = f"{refdes}.{pin_id}"
      if net_name.upper() in g_upper:
        comp_neg.append(ref_pin)
        all_neg.append(ref_pin)
      else:
        comp_pos.append(ref_pin)
        all_pos.append(ref_pin)
    if comp_pos and comp_neg:
      return comp_pos[0], ";".join(comp_neg[:4])
  if all_pos and all_neg:
    return all_pos[0], ";".join(all_neg[:4])
  return None


def build_powertree_plan(
    *,
    project_path: str,
    script_kind: str = "tcl",
    ptree_path: str = "",
    ground_nets: Sequence[str] | None = None,
    start_pos_pin: str = "",
    start_neg_pins: str = "",
    start_voltage: float = 1.0,
) -> TemplatePlan:
  """Builds a headless PowerTree workflow plan (`tcl` in PowerDC or `amm_python`)."""
  proj_base = staged_basename(project_path, field_name="project_path")
  kind_norm = (script_kind or "tcl").strip().lower()
  if kind_norm not in ("tcl", "amm_python", "python"):
    raise TemplateError(
        "INVALID_ARGUMENT",
        f"Unsupported script_kind {script_kind!r}; choose 'tcl' or"
        " 'amm_python'.",
    )
  v_start = check_finite_number(
      start_voltage,
      field_name="start_voltage",
      allow_zero=False,
      require_positive=True,
  )

  tokens: list[tuple[str, str]] = [
      ("project_path", project_path),
      ("proj_base", proj_base),
  ]
  inputs = [project_path]
  cleaned_g_nets = [
      str(g).strip() for g in ground_nets or ("GND",) if str(g).strip()
  ]
  for g_net in cleaned_g_nets:
    tokens.append(("ground_nets", g_net))

  pos_pin_clean = (start_pos_pin or "").strip()
  neg_pins_clean = (start_neg_pins or "").strip()
  auto_start_pins = not (pos_pin_clean and neg_pins_clean)
  if (
      auto_start_pins
      and kind_norm == "tcl"
      and proj_base.lower().endswith(".spd")
      and os.path.isfile(project_path)
  ):
    try:
      with open(project_path, "r", encoding="utf-8", errors="replace") as fh:
        inferred = infer_spd_powertree_pins(fh.read(2_097_152), cleaned_g_nets)
      if inferred is not None:
        if not pos_pin_clean:
          pos_pin_clean = inferred[0]
        if not neg_pins_clean:
          neg_pins_clean = inferred[1]
        auto_start_pins = False
    except OSError:
      pass

  eff_pos_pin = pos_pin_clean or "U1.1"
  eff_neg_pins = neg_pins_clean or "U1.2"
  tokens.extend([
      ("start_pos_pin", eff_pos_pin),
      ("start_neg_pins", eff_neg_pins),
  ])

  if kind_norm == "tcl":
    expected_out: tuple[str, ...] = ("powertree_out.pwt", "powertree_saved.spd")
    ptree_mode = "build"
    if ptree_path.strip():
      ptree_mode = "apply"
      pt_base = staged_basename(ptree_path, field_name="ptree_path")
      tokens.extend([("ptree_path", ptree_path), ("ptree_base", pt_base)])
      inputs.append(ptree_path)
      lines = [
          (
              "# Standalone PowerTree.exe is GUI-only; execute PowerTree Tcl"
              " inside PowerDC."
          ),
          f"sigrity::open document {{{proj_base}}} {{!}}",
          (
              "sigrity::update workflow -product {PowerDC}"
              " -workflowkey {IRDropAnalysis} {!}"
          ),
          "sigrity::update option -suppressWarning {1} {!}",
          f"sigrity::load powerTree {{{pt_base}}} {{!}}",
          "sigrity::apply powerTree {!}",
          "sigrity::save {powertree_saved.spd} {!}",
          "sigrity::exit -nosave {!}",
      ]
      expected_out = ("powertree_saved.spd",)
    elif proj_base.lower().endswith((".ptree", ".pwt")):
      lines = [
          (
              "# Standalone PowerTree.exe is GUI-only; open PowerTree inside"
              " PowerDC."
          ),
          (
              "sigrity::pwt::design open -show {0} -type {pwt}"
              f" -path {{{proj_base}}}"
          ),
          "sigrity::pwt::tree build",
          "sigrity::pwt::design save -path {powertree_out.pwt}",
          "sigrity::exit -nosave {!}",
      ]
      expected_out = ("powertree_out.pwt",)
    else:
      g_joined = ";".join(cleaned_g_nets) if cleaned_g_nets else "GND"
      start_cmp_cmd = (
          f"sigrity::pwt::startComponents add -posPin {{{eff_pos_pin}}}"
          f" -v {{{v_start:g}}} -negPins {{{eff_neg_pins}}}"
          " -block {MainBoard}"
      )
      if proj_base.lower().endswith(".brd"):
        lines = [
            (
                "# Standalone PowerTree.exe is GUI-only; build PowerTree"
                " topology headlessly inside PowerDC."
            ),
            "sigrity::pwt::design new -type {MultiBoard}",
            (
                "sigrity::pwt::design add -type {pwtBlock} -name"
                f" {{MainBoard}} -srctype {{brd}} -filePath {{{proj_base}}}"
                " {!}"
            ),
            f"sigrity::pwt::groundNets add {{{g_joined}}}",
            start_cmp_cmd,
            "sigrity::pwt::tree build",
            "sigrity::pwt::design save -path {powertree_out.pwt}",
            "sigrity::exit -nosave {!}",
        ]
        expected_out = ("powertree_out.pwt",)
      else:
        lines = [
            (
                "# Standalone PowerTree.exe is GUI-only; build PowerTree"
                " topology headlessly inside PowerDC."
            ),
            f"sigrity::open document {{{proj_base}}} {{!}}",
            (
                "sigrity::update workflow -product {PowerDC}"
                " -workflowkey {IRDropAnalysis} {!}"
            ),
            "sigrity::update option -suppressWarning {1} {!}",
            "sigrity::save {powertree_saved.spd} {!}",
            "sigrity::close document {powertree_saved.spd} {!}",
            "sigrity::pwt::design new -type {MultiBoard}",
            (
                "sigrity::pwt::design add -type {pwtBlock} -name {MainBoard}"
                " -srctype {spd} -filePath {powertree_saved.spd} {!}"
            ),
            f"sigrity::pwt::groundNets add {{{g_joined}}}",
            start_cmp_cmd,
            "sigrity::pwt::tree build",
            "sigrity::pwt::design save -path {powertree_out.pwt}",
            "sigrity::exit -nosave {!}",
        ]
    return TemplatePlan(
        app_name="PowerDC",
        language="tcl",
        script="\n".join(lines) + "\n",
        input_files=tuple(inputs),
        expected_outputs=expected_out,
        token_checks=tuple(tokens),
        metadata={
            "workflow": "PowerTree_Tcl_in_PowerDC",
            "script_kind": "tcl",
            "ptree_mode": ptree_mode,
            "project_file": proj_base,
            "ground_nets": cleaned_g_nets,
            "auto_start_pins": auto_start_pins,
            "start_pos_pin": eff_pos_pin,
            "start_neg_pins": eff_neg_pins,
            "start_voltage": v_start,
        },
    )

  # `amm_python` branch: runs via LayoutWorkbench (`-PSPowerSI_II -py`), which
  # provides the bundled Sigrity Python interpreter. Note: LayoutWorkbench echoes
  # every Python source line into its `.log`, so never write literal exception
  # class names followed by `:` that match log error heuristics; catch `Exception`.
  safe_proj_literal = proj_base.replace("\\", "/").replace('"', "")
  py_lines = [
      "import json",
      "import os",
      "import re",
      "",
      f'PROJECT_FILE = "{safe_proj_literal}"',
      (
          'WORKFLOW_MODULES = ["AMMWorkflowIC", "AMMWorkflowDiscrete",'
          ' "AMMWorkFlowVRM"]'
      ),
      "sigrity_loaded = False",
      "sigrity_symbol_count = 0",
      "try:",
      "  import sigrity  # noqa: F401",
      "  sigrity_loaded = True",
      "  sigrity_symbol_count = len(dir(sigrity))",
      "except Exception:",
      "  sigrity_loaded = False",
      "",
      "components = []",
      "nets_seen = set()",
      "layer_count = 0",
      "pin_connections = 0",
      f'if os.path.isfile("{safe_proj_literal}"):',
      (
          f'  with open("{safe_proj_literal}", "r", encoding="utf-8",'
          ' errors="replace") as src:'
      ),
      "    in_connect = False",
      "    cur_comp = None",
      "    for raw_ln in src:",
      "      ln = raw_ln.strip()",
      "      if not ln or ln.startswith('*'):",
      "        continue",
      "      if ln.startswith(('Signal$', 'Plane$', 'Medium$')):",
      "        layer_count += 1",
      "      if ln.startswith('.Connect '):",
      "        parts = ln.split()",
      "        cur_comp = {",
      '            "refdes": parts[1] if len(parts) > 1 else "",',
      '            "part": parts[2] if len(parts) > 2 else "",',
      '            "nets": [],',
      "        }",
      "        in_connect = True",
      "        continue",
      "      if in_connect and ln.startswith('.EndC'):",
      "        if cur_comp is not None:",
      "          components.append(cur_comp)",
      "        in_connect = False",
      "        cur_comp = None",
      "        continue",
      "      if in_connect and cur_comp is not None and '::' in ln:",
      "        net_tok = ln.rsplit('::', 1)[-1].split()[0].strip()",
      "        if net_tok:",
      "          pin_connections += 1",
      "          nets_seen.add(net_tok)",
      '          if net_tok not in cur_comp["nets"]:',
      '            cur_comp["nets"].append(net_tok)',
      "      elif '::' in ln and ln.startswith('Node'):",
      "        m_net = re.search(r'::([A-Za-z0-9_+-]+)', ln)",
      "        if m_net:",
      "          nets_seen.add(m_net.group(1))",
      "",
      "sorted_nets = sorted(nets_seen)",
      "gnd_candidates = [",
      (
          "    n for n in sorted_nets if any(k in n.upper() for k in ('GND',"
          " 'VSS'))"
      ),
      "]",
      "pwr_candidates = [n for n in sorted_nets if n not in gnd_candidates]",
      "summary = {",
      '    "project_file": PROJECT_FILE,',
      '    "project_exists": os.path.isfile(PROJECT_FILE),',
      '    "sigrity_module_loaded": sigrity_loaded,',
      '    "sigrity_symbol_count": sigrity_symbol_count,',
      '    "workflow_classes": WORKFLOW_MODULES,',
      '    "layer_count": layer_count,',
      '    "component_count": len(components),',
      '    "components": components,',
      '    "pin_connection_count": pin_connections,',
      '    "net_count": len(sorted_nets),',
      '    "nets": sorted_nets,',
      '    "power_net_candidates": pwr_candidates,',
      '    "ground_net_candidates": gnd_candidates,',
      "}",
      'with open("powertree_amm_summary.json", "w", encoding="utf-8") as fp:',
      "  json.dump(summary, fp, indent=2)",
  ]
  return TemplatePlan(
      app_name="LayoutWorkbench",
      language="python",
      script="\n".join(py_lines) + "\n",
      input_files=tuple(inputs),
      expected_outputs=("powertree_amm_summary.json",),
      token_checks=tuple(tokens),
      metadata={
          "workflow": "PowerTree_AMM_Python",
          "script_kind": "amm_python",
          "project_file": proj_base,
      },
  )


def build_optimizepi_plan(
    *,
    spd_path: str,
    workflow: str = "PostLayoutDecapResp",
    f_start_hz: float = 1_000.0,
    f_stop_hz: float = 1_000_000_000.0,
) -> TemplatePlan:
  """Builds an OptimizePI (`-PSOptimizePI_20`) batch Tcl workflow plan."""
  spd_base = staged_basename(spd_path, field_name="spd_path")
  wf_clean = (workflow or "PostLayoutDecapResp").strip()
  if not wf_clean:
    raise TemplateError("INVALID_ARGUMENT", "workflow must be non-empty.")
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

  tokens: list[tuple[str, str]] = [
      ("spd_path", spd_path),
      ("spd_base", spd_base),
      ("workflow", wf_clean),
  ]
  wf_key_map = {
      "postlayoutdecapresp": "postLayout",
      "postlayout": "postLayout",
      "prelayout": "preLayout",
      "deviceimpedancechecking": "DeviceImpedanceChecking",
      "loopinductancesanalysis": "LoopInductancesAnalysis",
      "pininductancesanalysis": "PinInductancesAnalysis",
      "bestcapatitorlocationestimation": "BestCapatitorLocationEstimation",
      "bestcapacitorlocationestimation": "BestCapatitorLocationEstimation",
  }
  wf_tcl_key = wf_key_map.get(
      re.sub(r"[^a-z0-9]", "", wf_clean.lower()), wf_clean
  )
  lines = [
      f"sigrity::open document {{{spd_base}}} {{!}}",
      (
          "sigrity::update workflow -product {OptimizePI}"
          f" -workflowkey {{{wf_tcl_key}}} {{!}}"
      ),
      "sigrity::update option -suppressWarning {1} {!}",
      (
          f"sigrity::update simu -startFreq {{{_fmt_num(f0)}}}"
          f" -endFreq {{{_fmt_num(f1)}}} {{!}}"
      ),
      "sigrity::save {optimizepi_saved.spd} {!}",
      "sigrity::begin simulation {!}",
      "sigrity::save {optimizepi_saved.spd} {!}",
      "sigrity::exit -nosave {!}",
  ]
  return TemplatePlan(
      app_name="OptimizePI",
      language="tcl",
      script="\n".join(lines) + "\n",
      input_files=(spd_path,),
      expected_outputs=("optimizepi_saved.spd", "*.csv", "*.s*p"),
      token_checks=tuple(tokens),
      metadata={
          "workflow": wf_clean,
          "f_start_hz": f0,
          "f_stop_hz": f1,
      },
  )
