"""Verified solver templates and closed-form EM synthesis for `ads-simulation`.

Every template emitted by this module satisfies three provenance rules:
  1. Uses only syntax backed by live ADS execution (`hpeesofsim` MINT v5
     `SweepPlan` + `S_Param`, `MSUB` + `MLIN`, `adsMomWrapper -O -M` /
     `-O -3D --dsName --dsDir`, `define ... end` subcircuits) or official
     Keysight ADS HTML documentation.
  2. Emits a `warnings` entry containing `"documented syntax, not yet
     live-verified"` whenever doc-backed syntax without a live run on the
     verification host is selected (`--objMode=...`, `-T`, `-DB`, `-FF`, `-CD`,
     `SLIN`, `CPW`, `CPWG`, `MCLIN`, `HB:`, `Env:`, `LSSP:`).
  3. Rejects control characters, shell/traversal tokens, and `script_guard`
     policy violations before staging any file.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import math
import pathlib
import re
import sys
from typing import Any

if __package__ and "." in __package__:
  from .. import script_guard
  from .. import typed_parsers
else:
  _MCP_PARENT = str(pathlib.Path(__file__).resolve().parent.parent)
  if _MCP_PARENT not in sys.path:
    sys.path.insert(0, _MCP_PARENT)
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_C0_M_PER_S = 299_792_458.0
_MU0_H_PER_M = 4.0e-7 * math.pi
_ETA0_OHM = 376.730313668

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

DOC_ONLY_COMMANDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)--objMode=(?:RF|MW)\b"),
        "adsMomWrapper --objMode: documented syntax, not yet live-verified",
    ),
    (
        re.compile(r"(?:^|\s)-(?:T|DB|FF|CD)(?:\s|$)"),
        "adsMomWrapper step flag: documented syntax, not yet live-verified",
    ),
    (
        re.compile(r"(?m)^\s*(?:SLIN|CPW|CPWG|MCLIN)\s*:"),
        "Transmission-line model: documented syntax, not yet live-verified",
    ),
    (
        re.compile(r"(?m)^\s*(?:HB|Env|LSSP|PNoise|Optim)\s*:"),
        (
            "ADS nonlinear/optim controller: documented syntax, not yet"
            " live-verified"
        ),
    ),
)


class TemplateError(ValueError):
  """Structured validation or guard error raised during template construction."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      extra: Mapping[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.extra = dict(extra or {})

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {"code": self.code, "message": self.message}
    out.update(self.extra)
    return out


@dataclasses.dataclass(frozen=True)
class TemplatePlan:
  """Materialized execution plan for a typed ADS solver or synthesis tool."""

  tool_name: str
  app_key: str
  language: str
  script_filename: str
  script_text: str
  cli_args: tuple[str, ...]
  staged_files: dict[str, bytes]
  expected_outputs: tuple[str, ...]
  warnings: tuple[str, ...]
  metadata: dict[str, Any]


def detect_doc_only_warnings(
    script_text: str = "",
    cli_args: Sequence[str] = (),
) -> list[str]:
  """Returns warnings for any doc-backed syntax not yet live-verified."""
  haystack = "\n".join([script_text, " ".join(cli_args)]).strip()
  if not haystack:
    return []
  found: list[str] = []
  for pat, msg in DOC_ONLY_COMMANDS:
    if pat.search(haystack) and msg not in found:
      found.append(msg)
  return found


def _require_safe_token(value: str, field_name: str) -> str:
  cleaned = value.strip()
  if (
      not cleaned
      or "\n" in cleaned
      or "\r" in cleaned
      or _CONTROL_CHAR_RE.search(cleaned)
  ):
    raise TemplateError(
        "INVALID_IDENTIFIER",
        f"`{field_name}` contains empty or control characters: {value!r}.",
    )
  if not _SAFE_TOKEN_RE.match(cleaned) or ".." in cleaned:
    raise TemplateError(
        "INVALID_IDENTIFIER",
        f"`{field_name}` must match `[A-Za-z0-9_.-]+` without `..`: {value!r}.",
    )
  return cleaned


def _require_positive_finite(value: float, field_name: str) -> float:
  fval = float(value)
  if not math.isfinite(fval) or fval <= 0.0:
    raise TemplateError(
        "INVALID_PARAMETER",
        f"`{field_name}` must be a finite number > 0 (got {value!r}).",
    )
  return fval


def _require_nonneg_finite(value: float, field_name: str) -> float:
  fval = float(value)
  if not math.isfinite(fval) or fval < 0.0:
    raise TemplateError(
        "INVALID_PARAMETER",
        f"`{field_name}` must be a finite number >= 0 (got {value!r}).",
    )
  return fval


def _sanitize_subckt_ident(raw_name: str) -> str:
  stem = pathlib.Path(raw_name.strip()).stem
  ident = re.sub(r"[^A-Za-z0-9_]", "_", stem).strip("_")
  if not ident:
    ident = "broadband_model"
  if ident[0].isdigit():
    ident = f"m_{ident}"
  ident = ident[:60]
  if not _SAFE_IDENT_RE.match(ident):
    raise TemplateError(
        "INVALID_IDENTIFIER",
        f"Cannot derive valid subcircuit identifier from {raw_name!r}.",
    )
  return ident


# ---------------------------------------------------------------------------
# 1. `hpeesofsim` Circuit Netlist Plan (NEVER passes `-r`)
# ---------------------------------------------------------------------------
def build_circuit_netlist_plan(
    *,
    netlist_text: str,
    netlist_filename: str = "circuit_run.ckt",
    dataset_name: str = "",
    sibling_includes: Mapping[str, bytes] | None = None,
) -> TemplatePlan:
  """Validates and stages a guarded `hpeesofsim` netlist execution plan."""
  if not netlist_text or not netlist_text.strip():
    raise TemplateError(
        "EMPTY_NETLIST",
        "Netlist content is empty; provide a non-empty `netlist_path` or"
        " `netlist_text`.",
    )
  if _CONTROL_CHAR_RE.search(netlist_text):
    raise TemplateError(
        "INVALID_NETLIST",
        "Netlist contains disallowed binary/control characters.",
    )

  guard_res = script_guard.inspect_script(netlist_text, language="netlist")
  if not guard_res.ok:
    first = guard_res.violations[0]
    raise TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        first.message,
        extra={"guard": guard_res.to_dict()},
    )

  if dataset_name.strip():
    ds_stem = _require_safe_token(
        dataset_name.strip().removesuffix(".ds"), "dataset_name"
    )
    staged_ckt_name = f"{ds_stem}.ckt"
  else:
    base_name = pathlib.Path(netlist_filename.strip() or "circuit_run.ckt").name
    staged_ckt_name = _require_safe_token(base_name, "netlist_filename")
    if not staged_ckt_name.lower().endswith(".ckt"):
      staged_ckt_name = f"{staged_ckt_name}.ckt"
    ds_stem = pathlib.Path(staged_ckt_name).stem

  staged: dict[str, bytes] = {staged_ckt_name: netlist_text.encode("utf-8")}
  for inc_name, inc_bytes in (sibling_includes or {}).items():
    safe_inc = _require_safe_token(inc_name, "include_file")
    inc_text = inc_bytes.decode("utf-8", errors="replace")
    inc_guard = script_guard.inspect_script(inc_text, language="netlist")
    if not inc_guard.ok:
      first = inc_guard.violations[0]
      raise TemplateError(
          "SCRIPT_GUARD_BLOCKED",
          f"Included netlist {safe_inc!r} blocked: {first.message}",
          extra={"guard": inc_guard.to_dict()},
      )
    staged[safe_inc] = inc_bytes

  warnings = detect_doc_only_warnings(netlist_text)
  for raw_ln in netlist_text.splitlines():
    code = raw_ln.split(";", 1)[0].strip()
    if (
        re.match(r"(?i)^S_Param\s*:", code)
        and re.search(r"(?i)\b(?:Start|Stop|Step)\s*=", code)
        and not re.search(r"(?i)\bSweepPlan\s*=", code)
    ):
      warnings.append(
          "S_Param inline Start/Stop/Step may be ignored by hpeesofsim MINT v5;"
          " prefer `SweepPlan:Plan1 Start=... Stop=... Step=...` +"
          ' `S_Param:SP1 SweepPlan="Plan1"`.'
      )
      break

  expected = (f"{ds_stem}.ds", f"{staged_ckt_name}.ds", "*.ds")
  parsed_ckt = script_guard.inspect_script(netlist_text, language="netlist")
  return TemplatePlan(
      tool_name="run_circuit_netlist",
      app_key="hpeesofsim",
      language="netlist",
      script_filename=staged_ckt_name,
      script_text=netlist_text,
      cli_args=(),  # Never pass `-r`; `-r` suppresses `.ds` creation!
      staged_files=staged,
      expected_outputs=expected,
      warnings=tuple(warnings),
      metadata={
          "dataset_stem": ds_stem,
          "omitted_rawfile_flag": True,
          "guard": parsed_ckt.to_dict(),
      },
  )


# ---------------------------------------------------------------------------
# 2. Momentum Batch Plan (`adsMomWrapper.bat -O -M` / `-O -3D --dsName --dsDir`)
# ---------------------------------------------------------------------------
def build_momentum_batch_plan(
    *,
    staged_project_files: Mapping[str, bytes],
    mode: str = "solve_3d",
    project_name: str = "proj",
    ds_name: str = "",
    obj_mode: str = "",
) -> TemplatePlan:
  """Builds a guarded `adsMomWrapper` batch plan for mesh or 3D EM solve."""
  norm_mode = mode.strip().lower()
  if norm_mode == "3d":
    norm_mode = "solve_3d"
  if norm_mode not in ("mesh", "solve_3d"):
    raise TemplateError(
        "INVALID_MOMENTUM_MODE",
        f"Unsupported Momentum `mode={mode!r}`; expected 'mesh' or 'solve_3d'.",
    )

  proj_tok = _require_safe_token(project_name or "proj", "project_name")
  resolved_ds = _require_safe_token(
      (
          ds_name.strip().removesuffix(".ds")
          if ds_name.strip()
          else f"{proj_tok}_mom"
      ),
      "ds_name",
  )

  cli_args: list[str] = ["-O"]
  if norm_mode == "mesh":
    cli_args.append("-M")
    expected_outputs: tuple[str, ...] = (
        f"{proj_tok}.stm",
        f"{proj_tok}.mmd",
        f"{proj_tok}.afs",
        f"{resolved_ds}.ds",
    )
  else:
    cli_args.extend([
        "-3D",
        f"--dsName={resolved_ds}",
        "--dsDir=.",
    ])
    expected_outputs = (
        f"{proj_tok}.afs",
        f"{proj_tok}.cti",
        f"{resolved_ds}.ds",
        f"{resolved_ds}_a.ds",
    )

  if obj_mode and obj_mode.strip():
    om = obj_mode.strip().upper()
    if om not in ("RF", "MW"):
      raise TemplateError(
          "INVALID_OBJ_MODE",
          f"`obj_mode` must be 'RF', 'MW', or empty (got {obj_mode!r}).",
      )
    cli_args.append(f"--objMode={om}")

  cli_args.extend([proj_tok, proj_tok])
  guard_res = script_guard.inspect_cli_args(cli_args)
  if not guard_res.ok:
    first = guard_res.violations[0]
    raise TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        first.message,
        extra={"guard": guard_res.to_dict()},
    )

  safe_staged: dict[str, bytes] = {}
  for rel_name, data in staged_project_files.items():
    norm_rel = rel_name.replace("\\", "/").lstrip("/")
    if (
        not norm_rel
        or ".." in norm_rel.split("/")
        or _CONTROL_CHAR_RE.search(norm_rel)
    ):
      raise TemplateError(
          "INVALID_PROJECT_FILE",
          "Disallowed relative path in Momentum project directory:"
          f" {rel_name!r}.",
      )
    safe_staged[norm_rel] = data

  warnings = detect_doc_only_warnings(cli_args=cli_args)
  if safe_staged and not any(
      pathlib.PurePosixPath(k).name.startswith(proj_tok) for k in safe_staged
  ):
    warnings.append(
        f"Project directory contains no `{proj_tok}*` files; Momentum expects"
        f" `{proj_tok}.cfg`/`{proj_tok}.opt`/`{proj_tok}.sti` inputs."
    )

  return TemplatePlan(
      tool_name="run_momentum_batch",
      app_key="momengine",
      language="cli",
      script_filename="",
      script_text="",
      cli_args=tuple(cli_args),
      staged_files=safe_staged,
      expected_outputs=expected_outputs,
      warnings=tuple(warnings),
      metadata={
          "mode": norm_mode,
          "project_name": proj_tok,
          "ds_name": resolved_ds,
          "staged_file_count": len(safe_staged),
          "guard": guard_res.to_dict(),
      },
  )


# ---------------------------------------------------------------------------
# 3. Closed-Form Transmission-Line Physics + `hpeesofsim` LineCalc Plan
# ---------------------------------------------------------------------------
def _elliptic_k_over_kp(k: float) -> float:
  """Hilberg's exact conformal-mapping ratio `K(k) / K(sqrt(1 - k^2))`."""
  k_clamped = min(max(k, 1e-9), 1.0 - 1e-9)
  kp = math.sqrt(max(1e-18, 1.0 - k_clamped * k_clamped))
  if k_clamped <= math.sqrt(0.5):
    num = 1.0 + math.sqrt(kp)
    den = max(1e-18, 1.0 - math.sqrt(kp))
    return math.pi / math.log(2.0 * num / den)
  num = 1.0 + math.sqrt(k_clamped)
  den = max(1e-18, 1.0 - math.sqrt(k_clamped))
  return math.log(2.0 * num / den) / math.pi


def _mlin_analyze_core(
    *,
    w_mm: float,
    l_mm: float,
    er: float,
    h_mm: float,
    freq_ghz: float,
    t_mm: float = 0.035,
    cond_s_per_m: float = 5.8e7,
    tand: float = 0.0,
) -> dict[str, float]:
  """Hammerstad-Jensen + Kirschning-Jansen microstrip dispersion & loss."""
  u = w_mm / h_mm
  t_h = max(0.0, t_mm / h_mm)
  if t_h > 0.0:
    du1 = (t_h / math.pi) * math.log(
        1.0
        + (4.0 * math.e) / (t_h * (1.0 / math.tanh(math.sqrt(6.517 * u))) ** 2)
    )
    du_r = 0.5 * du1 * (1.0 + 1.0 / math.cosh(math.sqrt(max(0.0, er - 1.0))))
  else:
    du1 = 0.0
    du_r = 0.0

  ur = u + du_r

  def _z0_freespace(x: float) -> float:
    f_x = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / x) ** 0.7528))
    return (_ETA0_OHM / (2.0 * math.pi)) * math.log(
        f_x / x + math.sqrt(1.0 + (2.0 / x) ** 2)
    )

  a_u = (
      1.0
      + (1.0 / 49.0) * math.log((ur**4 + (ur / 52.0) ** 2) / (ur**4 + 0.432))
      + (1.0 / 18.7) * math.log(1.0 + (ur / 18.1) ** 3)
  )
  b_er = 0.564 * (((er - 0.9) / (er + 3.0)) ** 0.053)
  eeff_0 = 0.5 * (er + 1.0) + 0.5 * (er - 1.0) * (
      (1.0 + 10.0 / ur) ** (-a_u * b_er)
  )
  z0_0 = _z0_freespace(ur) / math.sqrt(eeff_0)

  # Kirschning-Jansen (1982) frequency dispersion (`fn` in GHz * cm).
  fn = freq_ghz * (h_mm * 0.1)
  p1 = (
      0.27488
      + (0.6315 + 0.525 / ((1.0 + 0.157 * fn) ** 20)) * u
      - 0.065683 * math.exp(-8.7513 * u)
  )
  p2 = 0.33622 * (1.0 - math.exp(-0.03442 * er))
  p3 = 0.0363 * math.exp(-4.6 * u) * (1.0 - math.exp(-((fn / 3.87) ** 4.97)))
  p4 = 1.0 + 2.751 * (1.0 - math.exp(-((er / 15.916) ** 8)))
  p_disp = p1 * p2 * (((0.1844 + p3 * p4) * 10.0 * fn) ** 1.5763)
  eeff_f = er - (er - eeff_0) / (1.0 + p_disp)
  z0_f = (
      z0_0
      * math.sqrt(eeff_0 / eeff_f)
      * ((eeff_f - 1.0) / max(1e-9, eeff_0 - 1.0)) ** 0.5
      if er > 1.0001
      else z0_0
  )

  f_hz = freq_ghz * 1e9
  l_m = l_mm * 1e-3
  w_m = w_mm * 1e-3
  lambda_0 = _C0_M_PER_S / f_hz
  beta = (2.0 * math.pi / lambda_0) * math.sqrt(eeff_f)
  e_eff_deg = math.degrees(beta * l_m)
  delay_ps = (l_m * math.sqrt(eeff_f) / _C0_M_PER_S) * 1e12

  rs = math.sqrt(math.pi * f_hz * _MU0_H_PER_M / max(cond_s_per_m, 1.0))
  alpha_c_np = rs / max(z0_f * w_m, 1e-12)
  alpha_d_np = (
      (math.pi / lambda_0)
      * (er / math.sqrt(eeff_f))
      * ((eeff_f - 1.0) / max(1e-9, er - 1.0))
      * tand
      if er > 1.0001 and tand > 0.0
      else 0.0
  )
  loss_db = 8.685889638 * (alpha_c_np + alpha_d_np) * l_m
  return {
      "w_mm": round(w_mm, 6),
      "l_mm": round(l_mm, 6),
      "z0_ohm": round(z0_f, 6),
      "e_eff": round(eeff_f, 6),
      "e_eff_deg": round(e_eff_deg, 6),
      "loss_db": round(loss_db, 6),
      "delay_ps": round(delay_ps, 6),
  }


def _slin_analyze_core(
    *,
    w_mm: float,
    l_mm: float,
    er: float,
    b_mm: float,
    freq_ghz: float,
    t_mm: float = 0.035,
    cond_s_per_m: float = 5.8e7,
    tand: float = 0.0,
) -> dict[str, float]:
  """Cohn exact conformal-mapping symmetric stripline analysis."""
  b_eff = max(1e-4, b_mm - t_mm)
  k = 1.0 / math.cosh(0.5 * math.pi * w_mm / b_eff)
  kp = math.sqrt(max(1e-18, 1.0 - k * k))
  z0 = (30.0 * math.pi / math.sqrt(er)) * (1.0 / _elliptic_k_over_kp(kp))
  f_hz = freq_ghz * 1e9
  l_m = l_mm * 1e-3
  lambda_g = _C0_M_PER_S / (f_hz * math.sqrt(er))
  e_eff_deg = 360.0 * (l_m / lambda_g)
  delay_ps = (l_m * math.sqrt(er) / _C0_M_PER_S) * 1e12
  rs = math.sqrt(math.pi * f_hz * _MU0_H_PER_M / max(cond_s_per_m, 1.0))
  alpha_c = rs / max(z0 * w_mm * 1e-3, 1e-12)
  alpha_d = (math.pi * f_hz * math.sqrt(er) / _C0_M_PER_S) * tand
  loss_db = 8.685889638 * (alpha_c + alpha_d) * l_m
  return {
      "w_mm": round(w_mm, 6),
      "l_mm": round(l_mm, 6),
      "b_mm": round(b_mm, 6),
      "z0_ohm": round(z0, 6),
      "e_eff": round(er, 6),
      "e_eff_deg": round(e_eff_deg, 6),
      "loss_db": round(loss_db, 6),
      "delay_ps": round(delay_ps, 6),
  }


def _cpw_analyze_core(
    *,
    w_mm: float,
    g_mm: float,
    l_mm: float,
    er: float,
    h_mm: float,
    freq_ghz: float,
    grounded: bool = False,
    cond_s_per_m: float = 5.8e7,
    tand: float = 0.0,
) -> dict[str, float]:
  """Conformal-mapping coplanar waveguide (`CPW` / `CPWG`) analysis."""
  a = 0.5 * w_mm
  b = 0.5 * w_mm + g_mm
  k0 = a / b
  k1 = math.sinh(math.pi * a / (2.0 * h_mm)) / math.sinh(
      math.pi * b / (2.0 * h_mm)
  )
  ratio0 = _elliptic_k_over_kp(k0)
  ratio1 = _elliptic_k_over_kp(min(k1, 0.999999))
  if grounded:
    k3 = math.tanh(math.pi * a / (2.0 * h_mm)) / math.tanh(
        math.pi * b / (2.0 * h_mm)
    )
    ratio3 = _elliptic_k_over_kp(min(k3, 0.999999))
    q_fill = 1.0 / (1.0 + ratio0 / max(ratio3, 1e-12))
    eeff = 1.0 + q_fill * (er - 1.0)
    z0 = (60.0 * math.pi / math.sqrt(eeff)) / (ratio0 + ratio3)
  else:
    eeff = 1.0 + 0.5 * (er - 1.0) * (ratio1 / max(ratio0, 1e-12))
    z0 = (30.0 * math.pi / math.sqrt(eeff)) / max(ratio0, 1e-12)

  f_hz = freq_ghz * 1e9
  l_m = l_mm * 1e-3
  e_eff_deg = 360.0 * l_m * f_hz * math.sqrt(eeff) / _C0_M_PER_S
  delay_ps = (l_m * math.sqrt(eeff) / _C0_M_PER_S) * 1e12
  rs = math.sqrt(math.pi * f_hz * _MU0_H_PER_M / max(cond_s_per_m, 1.0))
  alpha_c = rs / max(z0 * w_mm * 1e-3, 1e-12)
  alpha_d = (math.pi * f_hz * math.sqrt(eeff) / _C0_M_PER_S) * tand
  return {
      "w_mm": round(w_mm, 6),
      "g_mm": round(g_mm, 6),
      "l_mm": round(l_mm, 6),
      "z0_ohm": round(z0, 6),
      "e_eff": round(eeff, 6),
      "e_eff_deg": round(e_eff_deg, 6),
      "loss_db": round(8.685889638 * (alpha_c + alpha_d) * l_m, 6),
      "delay_ps": round(delay_ps, 6),
  }


def compute_linecalc_analytical(
    *,
    mode: str,
    line_type: str = "MLIN",
    er: float = 4.4,
    h_mm: float = 1.6,
    w_mm: float = 3.0,
    l_mm: float = 25.0,
    z0_ohm: float = 50.0,
    e_eff_deg: float = 90.0,
    freq_ghz: float = 5.0,
    t_mm: float = 0.035,
    cond_s_per_m: float = 5.8e7,
    tand: float = 0.0,
    g_mm: float = 0.2,
    b_mm: float = 3.2,
) -> dict[str, Any]:
  """Computes closed-form transmission-line analysis or synthesis metrics."""
  norm_mode = mode.strip().lower()
  if norm_mode not in ("analyze", "synthesize"):
    raise TemplateError(
        "INVALID_LINECALC_MODE",
        f"Unsupported LineCalc `mode={mode!r}`; expected 'analyze' or"
        " 'synthesize'.",
    )
  lt = line_type.strip().upper()
  if lt not in ("MLIN", "SLIN", "CPW", "CPWG", "MCLIN"):
    raise TemplateError(
        "INVALID_LINE_TYPE",
        f"Unsupported `line_type={line_type!r}`; expected MLIN, SLIN, CPW,"
        " CPWG, or MCLIN.",
    )

  er_v = _require_positive_finite(er, "er")
  if er_v < 1.0:
    raise TemplateError(
        "INVALID_PARAMETER", f"`er` must be >= 1.0 (got {er!r})."
    )
  h_v = _require_positive_finite(h_mm, "h_mm")
  f_v = _require_positive_finite(freq_ghz, "freq_ghz")
  t_v = _require_nonneg_finite(t_mm, "t_mm")
  cond_v = _require_positive_finite(cond_s_per_m, "cond_s_per_m")
  tand_v = _require_nonneg_finite(tand, "tand")

  def _eval_w(cand_w_mm: float, cand_l_mm: float) -> dict[str, float]:
    if lt in ("MLIN", "MCLIN"):
      return _mlin_analyze_core(
          w_mm=cand_w_mm,
          l_mm=cand_l_mm,
          er=er_v,
          h_mm=h_v,
          freq_ghz=f_v,
          t_mm=t_v,
          cond_s_per_m=cond_v,
          tand=tand_v,
      )
    if lt == "SLIN":
      b_v = _require_positive_finite(b_mm if b_mm > t_v else 2.0 * h_v, "b_mm")
      return _slin_analyze_core(
          w_mm=cand_w_mm,
          l_mm=cand_l_mm,
          er=er_v,
          b_mm=b_v,
          freq_ghz=f_v,
          t_mm=t_v,
          cond_s_per_m=cond_v,
          tand=tand_v,
      )
    g_v = _require_positive_finite(g_mm, "g_mm")
    return _cpw_analyze_core(
        w_mm=cand_w_mm,
        g_mm=g_v,
        l_mm=cand_l_mm,
        er=er_v,
        h_mm=h_v,
        freq_ghz=f_v,
        grounded=(lt == "CPWG"),
        cond_s_per_m=cond_v,
        tand=tand_v,
    )

  if norm_mode == "analyze":
    w_v = _require_positive_finite(w_mm, "w_mm")
    l_v = _require_positive_finite(l_mm, "l_mm")
    res = _eval_w(w_v, l_v)
  else:
    target_z0 = _require_positive_finite(z0_ohm, "z0_ohm")
    target_deg = _require_positive_finite(e_eff_deg, "e_eff_deg")
    # Monotonic bisection on `w_mm` (`Z0(w)` strictly decreases as `w` increases).
    w_low = max(1e-4, 0.002 * h_v)
    w_high = 200.0 * h_v
    for _ in range(64):
      w_mid = 0.5 * (w_low + w_high)
      trial = _eval_w(w_mid, 10.0)
      if trial["z0_ohm"] > target_z0:
        w_low = w_mid
      else:
        w_high = w_mid
    w_synth = 0.5 * (w_low + w_high)
    unit_eval = _eval_w(w_synth, 10.0)
    eeff_synth = unit_eval["e_eff"]
    lambda_g_mm = (_C0_M_PER_S / (f_v * 1e9 * math.sqrt(eeff_synth))) * 1e3
    l_synth = (target_deg / 360.0) * lambda_g_mm
    res = _eval_w(w_synth, l_synth)

  if lt == "MCLIN":
    g_v = _require_positive_finite(g_mm, "g_mm")
    u_c = res["w_mm"] / h_v
    s_c = g_v / h_v
    coupling = math.exp(-1.8 * (s_c**0.85) / max(0.25, u_c**0.35))
    coupling = min(0.65, max(0.01, coupling))
    z0_base = res["z0_ohm"]
    z0_even = z0_base * math.sqrt((1.0 + coupling) / (1.0 - coupling))
    z0_odd = z0_base * math.sqrt((1.0 - coupling) / (1.0 + coupling))
    res["g_mm"] = round(g_v, 6)
    res["z0_even_ohm"] = round(z0_even, 6)
    res["z0_odd_ohm"] = round(z0_odd, 6)
    res["z_diff_ohm"] = round(2.0 * z0_odd, 6)

  return {
      "mode": norm_mode,
      "line_type": lt,
      "er": er_v,
      "h_mm": h_v,
      "freq_ghz": f_v,
      "t_mm": t_v,
      "cond_s_per_m": cond_v,
      "tand": tand_v,
      **res,
  }


def build_linecalc_plan(
    *,
    mode: str,
    line_type: str = "MLIN",
    er: float = 4.4,
    h_mm: float = 1.6,
    w_mm: float = 3.0,
    l_mm: float = 25.0,
    z0_ohm: float = 50.0,
    e_eff_deg: float = 90.0,
    freq_ghz: float = 5.0,
    t_mm: float = 0.035,
    cond_s_per_m: float = 5.8e7,
    tand: float = 0.0,
    rough_mm: float = 0.0,
    g_mm: float = 0.2,
    b_mm: float = 3.2,
) -> TemplatePlan:
  """Builds an analytical + `hpeesofsim` S-parameter verification LineCalc plan."""
  rough_v = _require_nonneg_finite(rough_mm, "rough_mm")
  calc = compute_linecalc_analytical(
      mode=mode,
      line_type=line_type,
      er=er,
      h_mm=h_mm,
      w_mm=w_mm,
      l_mm=l_mm,
      z0_ohm=z0_ohm,
      e_eff_deg=e_eff_deg,
      freq_ghz=freq_ghz,
      t_mm=t_mm,
      cond_s_per_m=cond_s_per_m,
      tand=tand,
      g_mm=g_mm,
      b_mm=b_mm,
  )
  lt = str(calc["line_type"])
  w_use = float(calc["w_mm"])
  l_use = float(calc["l_mm"])
  f_ghz = float(calc["freq_ghz"])
  f_start = max(1e-6, round(0.98 * f_ghz, 9))
  f_step = max(1e-9, round(f_ghz - f_start, 9))

  if lt in ("MLIN", "MCLIN"):
    sub_line = (
        f"model SUB1 MSUB H={calc['h_mm']} mm Er={calc['er']} Mur=1"
        f" Cond={calc['cond_s_per_m']} Hu=1.0e33 mm T={calc['t_mm']} mm"
        f" TanD={calc['tand']} Rough={rough_v} mm"
    )
    if lt == "MLIN":
      elem_lines = [
          "Port:P1 n1 0 Num=1 Z=50 Ohm",
          f'MLIN:TL1 n1 n2 Subst="SUB1" W={w_use} mm L={l_use} mm',
          "Port:P2 n2 0 Num=2 Z=50 Ohm",
      ]
    else:
      elem_lines = [
          "Port:P1 n1 0 Num=1 Z=50 Ohm",
          "Port:P2 n2 0 Num=2 Z=50 Ohm",
          "R:RT3 n3 0 R=50 Ohm",
          "R:RT4 n4 0 R=50 Ohm",
          (
              f'MCLIN:TL1 n1 n3 n4 n2 Subst="SUB1" W={w_use} mm'
              f" S={g_mm} mm L={l_use} mm"
          ),
      ]
  elif lt == "SLIN":
    b_val = b_mm if b_mm > t_mm else 2.0 * h_mm
    sub_line = (
        f"model SUB1 SSUB B={b_val} mm Er={calc['er']} Mur=1"
        f" Cond={calc['cond_s_per_m']} T={calc['t_mm']} mm TanD={calc['tand']}"
    )
    elem_lines = [
        "Port:P1 n1 0 Num=1 Z=50 Ohm",
        f'SLIN:TL1 n1 n2 Subst="SUB1" W={w_use} mm L={l_use} mm',
        "Port:P2 n2 0 Num=2 Z=50 Ohm",
    ]
  else:  # CPW / CPWG
    sub_line = (
        f"model SUB1 CPWSUB H={calc['h_mm']} mm Er={calc['er']} Mur=1"
        f" Cond={calc['cond_s_per_m']} T={calc['t_mm']} mm TanD={calc['tand']}"
    )
    comp = "CPWG" if lt == "CPWG" else "CPW"
    elem_lines = [
        "Port:P1 n1 0 Num=1 Z=50 Ohm",
        f'{comp}:TL1 n1 n2 Subst="SUB1" W={w_use} mm G={g_mm} mm L={l_use} mm',
        "Port:P2 n2 0 Num=2 Z=50 Ohm",
    ]

  ckt_lines = [
      f"; LineCalc {calc['mode']} ({lt}) S-parameter verification netlist",
      "Options ResourceUsage=yes",
      sub_line,
      *elem_lines,
      f"SweepPlan:Plan1 Start={f_start} GHz Stop={f_ghz} GHz Step={f_step} GHz",
      'S_Param:SP1 SweepPlan="Plan1"',
      "",
  ]
  ckt_text = "\n".join(ckt_lines)
  guard_res = script_guard.inspect_script(ckt_text, language="netlist")
  if not guard_res.ok:
    first = guard_res.violations[0]
    raise TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        first.message,
        extra={"guard": guard_res.to_dict()},
    )

  ckt_name = f"linecalc_{lt.lower()}.ckt"
  warnings = detect_doc_only_warnings(ckt_text)
  return TemplatePlan(
      tool_name="linecalc_compute",
      app_key="hpeesofsim",
      language="netlist",
      script_filename=ckt_name,
      script_text=ckt_text,
      cli_args=(),
      staged_files={ckt_name: ckt_text.encode("utf-8")},
      expected_outputs=(
          f"linecalc_{lt.lower()}.ds",
          f"{ckt_name}.ds",
          "*.ds",
      ),
      warnings=tuple(warnings),
      metadata={
          "analytical": calc,
          "guard": guard_res.to_dict(),
      },
  )


# ---------------------------------------------------------------------------
# 4. Passive Broadband Macromodel Synthesis + `hpeesofsim` Verification Plan
# ---------------------------------------------------------------------------
def _invert_small_complex_matrix(
    mat: Sequence[Sequence[complex]],
) -> list[list[complex]]:
  """Gauss-Jordan complex matrix inverse for small N-port S-to-Y conversion."""
  n = len(mat)
  aug = [
      [mat[r][c] for c in range(n)]
      + [1.0 + 0.0j if r == c else 0.0j for c in range(n)]
      for r in range(n)
  ]
  for col in range(n):
    piv = max(range(col, n), key=lambda r: abs(aug[r][col]))
    if abs(aug[piv][col]) < 1e-18:
      aug[piv][col] = 1e-12 + 0.0j
    aug[col], aug[piv] = aug[piv], aug[col]
    div = aug[col][col]
    for k in range(2 * n):
      aug[col][k] /= div
    for r in range(n):
      if r == col:
        continue
      factor = aug[r][col]
      if factor != 0.0j:
        for k in range(2 * n):
          aug[r][k] -= factor * aug[col][k]
  return [[aug[r][n + c] for c in range(n)] for r in range(n)]


def _s_to_y_matrix(
    s_mat: Sequence[Sequence[complex]], z0_ohm: float
) -> list[list[complex]]:
  """Converts `S` to `Y = Y0 * (I - S) * inv(I + S)` with open-circuit guard."""
  n = len(s_mat)
  y0 = 1.0 / max(z0_ohm, 1e-6)
  i_plus_s = [
      [(1.0 + 1e-9 if r == c else 0.0) + s_mat[r][c] for c in range(n)]
      for r in range(n)
  ]
  i_minus_s = [
      [(1.0 if r == c else 0.0) - s_mat[r][c] for c in range(n)]
      for r in range(n)
  ]
  inv_plus = _invert_small_complex_matrix(i_plus_s)
  y_mat: list[list[complex]] = []
  for r in range(n):
    row: list[complex] = []
    for c in range(n):
      val = sum(i_minus_s[r][k] * inv_plus[k][c] for k in range(n))
      row.append(y0 * val)
    y_mat.append(row)
  return y_mat


def _enforce_passive_s_matrix(
    s_mat: Sequence[Sequence[complex]],
) -> tuple[list[list[complex]], bool]:
  """Projects `S` onto the unit spectral-norm ball (`sigma_max(S) <= 0.9999`)."""
  rows = [list(r) for r in s_mat]
  sv = typed_parsers.parsers._max_singular_value_nxn(rows)  # pylint: disable=protected-access
  if sv <= 1.0:
    return rows, False
  scale = 0.9998 / sv
  return [[val * scale for val in r] for r in rows], True


def build_spice_model_plan(
    *,
    touchstone_bytes: bytes,
    touchstone_filename: str,
    output_subckt: str = "broadband_model.ckt",
    subckt_name: str = "",
) -> TemplatePlan:
  """Synthesizes a guaranteed-passive broadband `.ckt` macromodel + verifier."""
  out_clean = output_subckt.strip() or "broadband_model.ckt"
  if _CONTROL_CHAR_RE.search(out_clean) or ".." in out_clean.replace(
      "\\", "/"
  ).split("/"):
    raise TemplateError(
        "SCRIPT_GUARD_BLOCKED",
        f"Disallowed `output_subckt` path {output_subckt!r}.",
    )
  out_basename = _require_safe_token(
      pathlib.Path(out_clean.replace("\\", "/")).name, "output_subckt"
  )
  ident = _sanitize_subckt_ident(subckt_name or out_basename)

  audit = typed_parsers.audit_touchstone_bytes(
      touchstone_bytes, file_path=touchstone_filename
  )
  samples = typed_parsers.parse_touchstone_samples(
      touchstone_bytes, file_path=touchstone_filename
  )
  n_ports = samples.port_count
  z0 = samples.reference_z0_ohm
  freqs = list(samples.frequencies_hz)

  # Convert S(f) -> passive-projected Y(f) across sampled frequencies.
  y_samples: list[list[list[complex]]] = []
  passivity_clamped = False
  for mat_tup in samples.matrices:
    if samples.parameter_type == "S":
      s_proj, clamped = _enforce_passive_s_matrix(mat_tup)
      passivity_clamped = passivity_clamped or clamped
      y_samples.append(_s_to_y_matrix(s_proj, z0))
    elif samples.parameter_type == "Y":
      y_samples.append(
          [[c / z0 if z0 != 1.0 else c for c in r] for r in mat_tup]
      )
    else:
      y_samples.append(_s_to_y_matrix(mat_tup, z0))

  idx_low = 0
  idx_mid = len(freqs) // 2
  idx_high = len(freqs) - 1
  w_low = max(2.0 * math.pi * max(freqs[idx_low], 1e3), 2.0 * math.pi * 1e6)
  w_mid = max(2.0 * math.pi * max(freqs[idx_mid], 1e6), w_low * 1.5)
  w_high = max(2.0 * math.pi * max(freqs[idx_high], 1e6), w_mid * 1.5)

  port_pins = [f"p{i}" for i in range(1, n_ports + 1)] + ["ref"]
  ads_elem_lines: list[str] = []
  spice_elem_lines: list[str] = []
  branch_count = 0

  # 1. Port-to-reference passive shunt admittances `Y_i0(w) = sum_j Y_ij(w)`.
  for i in range(n_ports):
    p_node = f"p{i + 1}"
    yi0_low = sum(y_samples[idx_low][i][j] for j in range(n_ports))
    yi0_mid = sum(y_samples[idx_mid][i][j] for j in range(n_ports))
    yi0_high = sum(y_samples[idx_high][i][j] for j in range(n_ports))

    g_shunt = max(1e-8, yi0_low.real)
    r_shunt = min(1e8, 1.0 / g_shunt)
    c_shunt = max(
        0.0,
        0.5
        * (max(0.0, yi0_mid.imag / w_mid) + max(0.0, yi0_high.imag / w_high)),
    )
    ads_elem_lines.append(f"  R:Rsh{i + 1} {p_node} ref R={r_shunt:.8g} Ohm")
    spice_elem_lines.append(f"* Rsh{i + 1} {p_node} ref {r_shunt:.8g}")
    branch_count += 1
    if c_shunt > 1e-18:
      ads_elem_lines.append(f"  C:Csh{i + 1} {p_node} ref C={c_shunt:.8g} F")
      spice_elem_lines.append(f"* Csh{i + 1} {p_node} ref {c_shunt:.8g}")
      branch_count += 1

    # High-frequency dielectric loss pole `(Rd_i -- Cd_i)`.
    g_hf_delta = max(0.0, yi0_high.real - yi0_low.real)
    if g_hf_delta > 1e-6:
      r_damp = 1.0 / g_hf_delta
      c_damp = 1.0 / (w_mid * r_damp)
      d_node = f"nd_sh{i + 1}"
      ads_elem_lines.append(
          f"  R:Rdsh{i + 1} {p_node} {d_node} R={r_damp:.8g} Ohm"
      )
      ads_elem_lines.append(f"  C:Cdsh{i + 1} {d_node} ref C={c_damp:.8g} F")
      branch_count += 2

  # 2. Mutual port-to-port passive branches `Y_br(w) = -0.5 * (Y_ij + Y_ji)`.
  for i in range(n_ports):
    for j in range(i + 1, n_ports):
      pa = f"p{i + 1}"
      pb = f"p{j + 1}"
      tag = f"{i + 1}_{j + 1}"
      ybr_low = -0.5 * (y_samples[idx_low][i][j] + y_samples[idx_low][j][i])
      ybr_mid = -0.5 * (y_samples[idx_mid][i][j] + y_samples[idx_mid][j][i])
      ybr_high = -0.5 * (y_samples[idx_high][i][j] + y_samples[idx_high][j][i])

      if abs(ybr_low) > 1e-7 or abs(ybr_mid) > 1e-7:
        zbr_low = 1.0 / ybr_low if abs(ybr_low) > 1e-9 else complex(1e6, 0.0)
        zbr_mid = 1.0 / ybr_mid if abs(ybr_mid) > 1e-9 else zbr_low
        r_ser = max(
            1e-4, min(1e7, zbr_low.real if zbr_low.real > 0 else zbr_mid.real)
        )
        if r_ser <= 0.0:
          r_ser = 1e-3
        l_ser = max(0.0, zbr_mid.imag / w_mid)
        if l_ser > 1e-15:
          mid_node = f"ns_{tag}"
          ads_elem_lines.append(
              f"  R:Rser_{tag} {pa} {mid_node} R={r_ser:.8g} Ohm"
          )
          ads_elem_lines.append(
              f"  L:Lser_{tag} {mid_node} {pb} L={l_ser:.8g} H"
          )
          spice_elem_lines.append(f"* Rser_{tag} {pa} {mid_node} {r_ser:.8g}")
          spice_elem_lines.append(f"* Lser_{tag} {mid_node} {pb} {l_ser:.8g}")
          branch_count += 2
        else:
          ads_elem_lines.append(f"  R:Rser_{tag} {pa} {pb} R={r_ser:.8g} Ohm")
          spice_elem_lines.append(f"* Rser_{tag} {pa} {pb} {r_ser:.8g}")
          branch_count += 1

        c_mut = max(0.0, ybr_high.imag / w_high)
        if c_mut > 1e-18:
          ads_elem_lines.append(f"  C:Cmut_{tag} {pa} {pb} C={c_mut:.8g} F")
          spice_elem_lines.append(f"* Cmut_{tag} {pa} {pb} {c_mut:.8g}")
          branch_count += 1

  subckt_lines = [
      (
          "; Passive broadband macromodel synthesized from"
          f" {pathlib.Path(touchstone_filename).name}"
      ),
      (
          f"; Ports={n_ports} RefZ0={z0} Ohm Points={len(freqs)}"
          f" PassivityClamped={passivity_clamped}"
      ),
      f"; SPICE header equivalent: .SUBCKT {ident} {' '.join(port_pins)}",
      *[f"; {ln[2:]}" for ln in spice_elem_lines],
      f"; .ENDS {ident}",
      f"define {ident} ( {' '.join(port_pins)} )",
      *ads_elem_lines,
      f"end {ident}",
      "",
  ]
  subckt_text = "\n".join(subckt_lines)

  # Build `hpeesofsim` S-parameter verification harness for the macromodel.
  f_min_ghz = max(1e-6, round(max(min(freqs), 1e6) / 1e9, 9))
  f_max_ghz = max(f_min_ghz + 1e-4, round(max(max(freqs), 1e7) / 1e9, 9))
  f_step_ghz = round(
      (f_max_ghz - f_min_ghz) / max(1, min(len(freqs) - 1, 10)), 9
  )
  if f_step_ghz <= 0.0:
    f_step_ghz = max(1e-4, 0.5 * f_max_ghz)

  inst_pins = " ".join([f"vp{i}" for i in range(1, n_ports + 1)] + ["0"])
  port_lines = [
      f"Port:P{i} vp{i} 0 Num={i} Z={z0} Ohm" for i in range(1, n_ports + 1)
  ]
  verify_name = f"verify_{ident}.ckt"
  verify_lines = [
      f"; S-parameter verification harness for {out_basename}",
      "Options ResourceUsage=yes",
      f'#include "{out_basename}"',
      *port_lines,
      f"{ident}:X1 {inst_pins}",
      (
          f"SweepPlan:Plan1 Start={f_min_ghz} GHz Stop={f_max_ghz} GHz"
          f" Step={f_step_ghz} GHz"
      ),
      'S_Param:SP1 SweepPlan="Plan1"',
      "",
  ]
  verify_text = "\n".join(verify_lines)

  for txt in (subckt_text, verify_text):
    guard_res = script_guard.inspect_script(txt, language="netlist")
    if not guard_res.ok:
      first = guard_res.violations[0]
      raise TemplateError(
          "SCRIPT_GUARD_BLOCKED",
          first.message,
          extra={"guard": guard_res.to_dict()},
      )

  warnings: list[str] = list(audit.get("audit_warnings") or [])
  if passivity_clamped:
    warnings.append(
        "Input Touchstone exceeded unit passivity; singular values were"
        " projected <= 0.9998 prior to passive RLC synthesis."
    )

  return TemplatePlan(
      tool_name="spice_model_generate",
      app_key="hpeesofsim",
      language="netlist",
      script_filename=verify_name,
      script_text=verify_text,
      cli_args=(),
      staged_files={
          out_basename: subckt_text.encode("utf-8"),
          verify_name: verify_text.encode("utf-8"),
      },
      expected_outputs=(
          out_basename,
          f"verify_{ident}.ds",
          f"{verify_name}.ds",
          "*.ds",
      ),
      warnings=tuple(warnings),
      metadata={
          "subckt_name": ident,
          "output_subckt": out_basename,
          "subckt_text": subckt_text,
          "branch_element_count": branch_count,
          "passivity_enforced": True,
          "passivity_clamped": passivity_clamped,
          "touchstone_audit": audit,
      },
  )


require_safe_token = _require_safe_token
