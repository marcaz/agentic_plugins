"""Typed core-workflow MCP tools for Cadence Sigrity, Clarity 3D, Celsius, Extracta, and PSpice.

Implements the 14 typed solver/translator tools (29 execution branches) on top
of the shared `SigritySimulationMcpApp` core (`app_registry`, `hosts`, `jobs`,
`script_guard`, `parsers`) and parses solver output artifacts via
`typed_parsers`. Every generated Tcl, Python, JSON, or CLI payload is inspected
through `script_guard` prior to launch.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import fnmatch
import json
import os
import re
import sys
from typing import Any

_USED_PACKAGE_IMPORTS = False
try:
  import app_registry  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import hosts  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import jobs  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import server  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import templates  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import typed_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise


_SPB_COMPANION_SPECS: dict[str, app_registry.AppSpec] = {
    "Extracta": app_registry.AppSpec(
        index=101,
        key="extracta",
        name="Allegro Extracta",
        display_name="Allegro Extracta",
        slug="spb_extracta",
        shortcut_name="Allegro Extracta",
        shortcut_rel_path="",
        aliases=("Extracta", "extracta.exe"),
        category="Translators_Generators",
        exe_rel="tools\\bin\\extracta.exe",
        gui_exe_rel="tools\\bin\\extracta.exe",
        batch_exe_rel="tools\\bin\\extracta.exe",
        console_companion_exe_rel="tools\\bin\\extracta.exe",
        cli_family="cda_assistant",
        modes=("headless",),
        batch_capable=True,
        gui_only=False,
        gui_args=(),
        working_batch_form=(
            "tools\\bin\\extracta.exe -q -s -k <board.brd> <views.txt>"
            " <out.txt>"
        ),
        batch_flags=(),
        batch_argv_template=("{exe}",),
        license_flag=None,
        license_suite=None,
        script_languages=("cli",),
        exit_command_tcl=None,
        gui_window_title="Extracta",
        verify_level="L1+L2+L3",
        expected_levels=("L1", "L2", "L3"),
        notes="Cadence Allegro ASCII database view extractor.",
    ),
    "PSpice": app_registry.AppSpec(
        index=102,
        key="pspice",
        name="PSpice Batch",
        display_name="PSpice Batch",
        slug="spb_pspice",
        shortcut_name="PSpice",
        shortcut_rel_path="",
        aliases=("PSpice", "psp_cmd", "psp_cmd.exe"),
        category="SI_EM",
        exe_rel="tools\\bin\\psp_cmd.exe",
        gui_exe_rel="tools\\bin\\pspice.exe",
        batch_exe_rel="tools\\bin\\psp_cmd.exe",
        console_companion_exe_rel="tools\\bin\\psp_cmd.exe",
        cli_family="cda_assistant",
        modes=("headless",),
        batch_capable=True,
        gui_only=False,
        gui_args=(),
        working_batch_form="tools\\bin\\psp_cmd.exe <deck.cir>",
        batch_flags=(),
        batch_argv_template=("{exe}",),
        license_flag=None,
        license_suite=None,
        script_languages=("cli",),
        exit_command_tcl=None,
        gui_window_title="PSpice",
        verify_level="L1+L2+L3",
        expected_levels=("L1", "L2", "L3"),
        notes="Cadence PSpice headless batch circuit simulator.",
    ),
}


def _typed_error(
    code: str,
    message: str,
    *,
    dry_run: bool = False,
    job_id: str = "",
    files: list[str] | None = None,
    warnings: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a uniform typed-tool error envelope."""
  merged_extra: dict[str, Any] = {
      "dry_run": dry_run,
      "job_id": job_id,
      "files": list(files or ()),
      "warnings": list(warnings or ()),
  }
  if extra:
    merged_extra.update(extra)
  return server.err_envelope(code, message, extra=merged_extra)


def _join_spb_exe(
    spb_root: str, exe_rel: str, *, os_kind: str = "windows"
) -> str:
  if os_kind == "linux":
    rel_posix = exe_rel.replace("\\", "/").lstrip("/")
    if rel_posix.lower().endswith(".exe"):
      rel_posix = rel_posix[:-4]
    root_clean = spb_root.rstrip("/")
    return f"{root_clean}/{rel_posix}" if root_clean else rel_posix
  rel_win = exe_rel.replace("/", "\\").lstrip("\\")
  root_win = spb_root.rstrip("\\/")
  return f"{root_win}\\{rel_win}" if root_win else rel_win


def _resolve_spb_root(
    exec_host: hosts.ExecutionHost,
    *,
    explicit_dir: str = "",
    sigrity_root: str = "",
) -> str:
  """Resolves Cadence SPB root (`CDSROOT` / `SPB_*`) without hardcoded versions."""
  if explicit_dir.strip():
    return explicit_dir.strip()
  if isinstance(exec_host, hosts.FakeHost):
    return (
        f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/spb"
        if exec_host.os_kind == "linux"
        else "C:\\Cadence\\SPB_Data"
    )
  if exec_host.os_kind == "windows":
    try:
      probe = exec_host.run_command(
          [
              "cmd.exe",
              "/c",
              (
                  "if defined CDSROOT (echo %CDSROOT%) else "
                  "(for /d %D in (C:\\Cadence\\SPB_*) do @echo %D)"
              ),
          ],
          timeout=15.0,
      )
      candidates = [
          ln.strip() for ln in (probe.stdout or "").splitlines() if ln.strip()
      ]
      if candidates:
        return sorted(candidates)[-1]
    except hosts.HostError:
      pass
  env_cds = os.environ.get("CDSROOT", "").strip()
  if env_cds:
    return env_cds
  return sigrity_root or (
      f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/spb"
      if exec_host.os_kind == "linux"
      else "C:\\Cadence\\SPB_Data"
  )


def _parent_dir_of_remote_path(remote_path: str, os_kind: str) -> str:
  sep = "/" if os_kind == "linux" else "\\"
  norm = remote_path.replace("\\" if sep == "/" else "/", sep)
  idx = norm.rfind(sep)
  return norm[:idx] if idx > 0 else ""


_SPD_POWERSI_BLOCK_RE = re.compile(
    r"(?ims)^(\.PowerSI\b[^\r\n]*)(.*?)^(\.EndPowerSI\b)"
)
_SPD_DC_BBS_RE = re.compile(r"(?im)^\.DC_BBS_Setting\b[^\r\n]*$")
_SPD_FREQ_SWEEP_RE = re.compile(
    r"(?im)^\.FrequencySweep\b[^\r\n]*(?:\r?\n\s*\+[^\r\n]*)*"
)
_SPD_SIM_PARAMS_RE = re.compile(
    r"(?ims)^\.SimulationParameters\b.*?^\.EndSimulationParameters\b"
)
_SPD_END_RE = re.compile(r"(?im)^\.End\s*$")


def _fmt_spd_num(val: float) -> str:
  if val == 0.0:
    return "0"
  if val == round(val) and abs(val) < 1.0e15:
    return str(int(round(val)))
  return f"{val:.12g}"


def _patch_spd_simulation_sweep(
    exec_host: hosts.ExecutionHost,
    staged_spd_path: str,
    *,
    f_start_hz: float,
    f_stop_hz: float,
    f_step_hz: float,
    sweep_type: str,
) -> None:
  """Patches `.PowerSI` `.DC_BBS_Setting` and `.FrequencySweep` on staged `.spd`."""
  try:
    if not exec_host.file_exists(staged_spd_path):
      return
    spd_text = exec_host.read_text_file(staged_spd_path, max_bytes=2_097_152)
  except hosts.HostError:
    return

  sw = (sweep_type or "linear").strip().lower()
  include_dc = f_start_hz == 0.0
  # Keep DCFitted/PDCEqualPotential disabled so PowerSI (-PSPowerSI_II) never
  # requests a separate PowerDC co-simulation license; AFS with 0Hz start
  # extrapolates the 0 Hz DC point natively inside PowerSI.
  dc_bbs_line = (
      ".DC_BBS_Setting DCFitted = 0 BBSFitted = 0"
      " PDCEqualPotential = 0 PerformDCFitted = 0"
  )
  if include_dc:
    n_max = max(
        30,
        min(
            200,
            int(round(f_stop_hz / f_step_hz)) + 1 if f_step_hz > 0.0 else 40,
        ),
    )
    freq_sweep_line = (
        f".FrequencySweep 0Hz {_fmt_spd_num(f_stop_hz)}Hz {n_max} Adaptive"
    )
  else:
    if sw == "adaptive":
      n_max = max(
          30,
          min(
              200,
              int(round((f_stop_hz - f_start_hz) / f_step_hz)) + 1
              if f_step_hz > 0.0
              else 40,
          ),
      )
      freq_sweep_line = (
          f".FrequencySweep {_fmt_spd_num(f_start_hz)}Hz"
          f" {_fmt_spd_num(f_stop_hz)}Hz {n_max} Adaptive"
      )
    elif sw == "log":
      freq_sweep_line = (
          f".FrequencySweep {_fmt_spd_num(f_start_hz)}Hz"
          f" {_fmt_spd_num(f_stop_hz)}Hz 20 Log"
      )
    else:
      freq_sweep_line = (
          f".FrequencySweep {_fmt_spd_num(f_start_hz)}Hz"
          f" {_fmt_spd_num(f_stop_hz)}Hz {_fmt_spd_num(f_step_hz)}Hz Linear"
      )

  m_psi = _SPD_POWERSI_BLOCK_RE.search(spd_text)
  if m_psi:
    body = _SPD_SIM_PARAMS_RE.sub("", m_psi.group(2))
    if _SPD_DC_BBS_RE.search(body):
      body = _SPD_DC_BBS_RE.sub(dc_bbs_line, body, count=1)
    else:
      body = f"\n{dc_bbs_line}" + body
    if _SPD_FREQ_SWEEP_RE.search(body):
      body = _SPD_FREQ_SWEEP_RE.sub(freq_sweep_line, body, count=1)
    else:
      body = _SPD_DC_BBS_RE.sub(
          f"{dc_bbs_line}\n{freq_sweep_line}", body, count=1
      )
    patched = (
        spd_text[: m_psi.start()]
        + m_psi.group(1)
        + body
        + m_psi.group(3)
        + spd_text[m_psi.end() :]
    )
  elif re.search(r"(?im)^\.PowerSI\b", spd_text):
    patched = _SPD_DC_BBS_RE.sub(dc_bbs_line, spd_text)
    if _SPD_SIM_PARAMS_RE.search(patched):
      if not include_dc and sw == "linear":
        n_pts = max(
            2,
            int(round((f_stop_hz - f_start_hz) / f_step_hz)) + 1
            if f_step_hz > 0.0
            else 200,
        )
        sim_block = (
            ".SimulationParameters\n"
            f"Sweep1 = 1 {_fmt_spd_num(f_start_hz)}"
            f" {_fmt_spd_num(f_stop_hz)} {_fmt_spd_num(f_step_hz)} {n_pts} 1\n"
            ".EndSimulationParameters"
        )
      elif not include_dc and sw == "log":
        sim_block = (
            ".SimulationParameters\n"
            f"Sweep1 = 0 {_fmt_spd_num(f_start_hz)}"
            f" {_fmt_spd_num(f_stop_hz)} {_fmt_spd_num(f_step_hz)} 20 2\n"
            ".EndSimulationParameters"
        )
      else:
        sim_block = freq_sweep_line
      patched = _SPD_SIM_PARAMS_RE.sub(sim_block, patched, count=1)
    elif _SPD_FREQ_SWEEP_RE.search(patched):
      patched = _SPD_FREQ_SWEEP_RE.sub(freq_sweep_line, patched, count=1)
  else:
    cleaned = _SPD_SIM_PARAMS_RE.sub("", spd_text)
    new_psi_block = f".PowerSI\n{dc_bbs_line}\n{freq_sweep_line}\n.EndPowerSI"
    if _SPD_END_RE.search(cleaned):
      patched = _SPD_END_RE.sub(new_psi_block + "\n\n.End", cleaned, count=1)
    else:
      patched = cleaned.rstrip() + "\n\n" + new_psi_block + "\n"

  try:
    exec_host.write_text_file(staged_spd_path, patched)
  except hosts.HostError:
    pass


def _collect_workdir_logs(rec: jobs.JobRecord) -> list[tuple[str, str]]:
  """Reads `.log` / `.runlog` files and process streams from `rec.work_dir`."""
  entries: list[tuple[str, str]] = []
  _, rel_pairs = _list_output_artifacts(rec)
  for rel, full in rel_pairs:
    if rel.lower().endswith((".log", ".runlog")):
      try:
        entries.append((rel, rec.host.read_text_file(full, max_bytes=262_144)))
      except hosts.HostError:
        continue
  combined_std = "\n".join(p for p in (rec.stdout, rec.stderr) if p)
  if combined_std.strip():
    entries.append(("stdout_stderr", combined_std))
  return entries


def _prepare_spec_and_preview(
    app_self: server.SigritySimulationMcpApp,
    plan: templates.TemplatePlan,
    *,
    preview_os: str,
    preview_root: str,
    preview_script_path: str,
) -> tuple[app_registry.AppSpec, str, str, list[str], list[str]]:
  """Resolves `AppSpec` and builds preview `(spec, lang, script, argv, warnings)`."""
  if plan.app_name in _SPB_COMPANION_SPECS:
    spec = _SPB_COMPANION_SPECS[plan.app_name]
    spb_preview = (
        f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/spb"
        if preview_os == "linux"
        else "C:\\Cadence\\SPB_Data"
    )
    exe_path = _join_spb_exe(
        spb_preview, spec.batch_exe_rel or spec.exe_rel, os_kind=preview_os
    )
    return spec, "cli", "", [exe_path, *plan.cli_args], []

  return app_self.registry.prepare_script_and_argv(
      plan.app_name,
      script=plan.script,
      language=plan.language,
      script_path=preview_script_path,
      install_root=preview_root,
      os_kind=preview_os,
      cli_args=plan.cli_args,
      auto_append_exit=True,
  )


def _list_output_artifacts(
    rec: jobs.JobRecord,
) -> tuple[list[str], list[tuple[str, str]]]:
  """Lists `(full_paths, [(relpath, full_path), ...])` produced in `rec.work_dir`."""
  try:
    raw_entries = rec.host.list_dir_files(rec.work_dir)
  except hosts.HostError:
    return [], []

  pairs: list[tuple[str, str]] = []
  for item in raw_entries:
    rel = str(item.get("relpath") or "").replace("\\", "/").lstrip("/")
    if not rel:
      continue
    base = os.path.basename(rel)
    if base == jobs.TOKEN_FILENAME or base in (
        "run_script.tcl",
        "run_script.py",
        "run_script.json",
        "run_script.cli",
    ):
      continue
    full = rec.host.join_path(rec.work_dir, rel)
    pairs.append((rel, full))
  pairs.sort(key=lambda t: t[0])
  return [full for _, full in pairs], pairs


def _find_artifact_text(
    rec: jobs.JobRecord,
    rel_pairs: list[tuple[str, str]],
    patterns: tuple[str, ...],
) -> tuple[str | None, str | None]:
  """Finds the first workdir artifact matching `patterns` and reads its text."""
  for pat in patterns:
    pat_low = pat.lower()
    for rel, full in rel_pairs:
      base_low = os.path.basename(rel).lower()
      rel_low = rel.lower()
      if fnmatch.fnmatch(base_low, pat_low) or fnmatch.fnmatch(
          rel_low, pat_low
      ):
        try:
          return rec.host.read_text_file(full, max_bytes=262_144), full
        except hosts.HostError:
          continue
  return None, None


def _parse_tool_artifacts(
    tool_name: str,
    plan: templates.TemplatePlan,
    rec: jobs.JobRecord,
) -> tuple[dict[str, Any], list[str], list[str], dict[str, Any] | None]:
  """Parses solver outputs from `rec.work_dir` using `typed_parsers`."""
  full_files, rel_pairs = _list_output_artifacts(rec)
  staged_basenames = {
      os.path.basename(p.replace("\\", "/")) for p in plan.input_files
  } | {name for name, _ in plan.aux_files}
  output_rel_pairs = [
      (rel, full)
      for rel, full in rel_pairs
      if os.path.basename(rel) not in staged_basenames
  ]
  output_files = [full for _, full in output_rel_pairs]

  result: dict[str, Any] = dict(plan.metadata)
  extra_warnings: list[str] = []

  if isinstance(rec.host, hosts.FakeHost) and not output_rel_pairs:
    result["simulated"] = True
    return result, output_files, extra_warnings, None

  log_entries: list[tuple[str, str]] = []
  for rel, full in output_rel_pairs:
    if rel.lower().endswith((".log", ".runlog")):
      try:
        log_entries.append(
            (rel, rec.host.read_text_file(full, max_bytes=262_144))
        )
      except hosts.HostError:
        continue
  combined_std = "\n".join(p for p in (rec.stdout, rec.stderr) if p)
  if combined_std.strip():
    log_entries.append(("stdout_stderr", combined_std))
  silent_log_err = typed_parsers.diagnose_workdir_solver_logs(
      log_entries, timed_out=False
  )
  if silent_log_err is not None:
    return (
        result,
        output_files,
        extra_warnings,
        {
            "code": str(silent_log_err["code"]),
            "message": str(silent_log_err["message"]),
        },
    )

  if tool_name == "powerdc_resistance_measurement":
    xml_txt, xml_path = _find_artifact_text(
        rec, output_rel_pairs, ("*simulationresult.xml",)
    )
    csv_txt, csv_path = _find_artifact_text(
        rec, output_rel_pairs, ("*resis.csv",)
    )
    if xml_txt is not None:
      parsed_xml = typed_parsers.parse_powerdc_simulation_result_xml(
          xml_txt, is_text=True
      )
      parsed_xml["path"] = xml_path
      result["simulation_result_xml"] = parsed_xml
      if parsed_xml.get("ok"):
        result["resistances"] = parsed_xml.get("resistances", [])
        result["min_resistance_ohm"] = parsed_xml.get("min_resistance_ohm")
        result["max_resistance_ohm"] = parsed_xml.get("max_resistance_ohm")
    if csv_txt is not None:
      parsed_csv = typed_parsers.parse_powerdc_resis_csv(csv_txt, is_text=True)
      parsed_csv["path"] = csv_path
      result["resis_csv"] = parsed_csv
      if parsed_csv.get("ok") and "resistances" not in result:
        result["resistances"] = parsed_csv.get("measurements", [])
        result["min_resistance_ohm"] = parsed_csv.get("min_resistance_ohm")
        result["max_resistance_ohm"] = parsed_csv.get("max_resistance_ohm")

  elif tool_name == "powerdc_irdrop":
    sink_txt, sink_path = _find_artifact_text(
        rec, output_rel_pairs, ("sink.csv", "*/sink.csv", "*_sink.csv")
    )
    sinkpin_txt, sinkpin_path = _find_artifact_text(
        rec, output_rel_pairs, ("sinkpin.csv", "*/sinkpin.csv", "*sinkpin.csv")
    )
    xml_txt, xml_path = _find_artifact_text(
        rec, output_rel_pairs, ("*simulationresult.xml",)
    )
    if sink_txt is not None or sinkpin_txt is not None:
      nom_v = plan.metadata.get("nominal_voltage_v")
      sink_i = plan.metadata.get("sink_current_a")
      parsed_ir = typed_parsers.parse_powerdc_irdrop_csv(
          sink_csv_path=sink_path,
          sinkpin_csv_path=sinkpin_path,
          sink_csv_text=sink_txt,
          sinkpin_csv_text=sinkpin_txt,
          source_voltage_v=float(nom_v)
          if isinstance(nom_v, (int, float))
          else None,
          sink_current_a=float(sink_i)
          if isinstance(sink_i, (int, float))
          else None,
      )
      result["irdrop"] = parsed_ir
      if parsed_ir.get("ok"):
        result["max_voltage_drop_v"] = parsed_ir.get("max_voltage_drop_v")
        result["min_actual_voltage_v"] = parsed_ir.get("min_actual_voltage_v")
        result["primary_effective_path_ohm"] = parsed_ir.get(
            "primary_effective_path_ohm"
        )
    if xml_txt is not None:
      parsed_xml = typed_parsers.parse_powerdc_simulation_result_xml(
          xml_txt, is_text=True
      )
      parsed_xml["path"] = xml_path
      result["simulation_result_xml"] = parsed_xml

  elif tool_name == "powersi_extract_sparams":
    require_dc = bool(plan.metadata.get("dc_fitted_customized", True))
    selected_snp, sel_warns = typed_parsers.select_powersi_touchstone_file(
        output_files, require_dc=require_dc
    )
    extra_warnings.extend(sel_warns)
    if selected_snp is not None:
      try:
        snp_txt = rec.host.read_text_file(selected_snp, max_bytes=262_144)
        parsed_snp = typed_parsers.parse_touchstone_dcfitted(
            snp_txt,
            is_text=True,
            source_name=selected_snp,
            require_dc=require_dc,
        )
        extra_warnings.extend(parsed_snp.get("warnings") or [])
        result["touchstone"] = parsed_snp
        if not parsed_snp.get("ok"):
          err_obj = parsed_snp.get("error") or {}
          return (
              result,
              output_files,
              extra_warnings,
              {
                  "code": str(
                      err_obj.get("code") or "TOUCHSTONE_MISSING_DC_POINT"
                  ),
                  "message": str(
                      err_obj.get("message")
                      or "Extracted Touchstone failed 0 Hz DC validation."
                  ),
              },
          )
      except hosts.HostError:
        pass

  elif tool_name == "powersi_tracecheck":
    xml_txt, xml_path = _find_artifact_text(
        rec, output_rel_pairs, ("*traceckresult*.xml",)
    )
    imp_txt, _ = _find_artifact_text(rec, output_rel_pairs, ("*_impsum_*.csv",))
    diff_txt, _ = _find_artifact_text(
        rec, output_rel_pairs, ("*_diffimpsum_*.csv",)
    )
    cpl_txt, _ = _find_artifact_text(rec, output_rel_pairs, ("*_cplsum_*.csv",))
    if xml_txt is not None:
      parsed_tc = typed_parsers.parse_tracecheck_xml(xml_txt, is_text=True)
      parsed_tc["path"] = xml_path
      result["tracecheck_xml"] = parsed_tc
      if parsed_tc.get("ok"):
        result["typ_z0_se_ohm"] = parsed_tc.get("typ_z0_se_ohm")
        result["typ_zdiff_ohm"] = parsed_tc.get("typ_zdiff_ohm")
    if any(t is not None for t in (imp_txt, diff_txt, cpl_txt)):
      result["tracecheck_csv"] = typed_parsers.parse_tracecheck_summary_csvs(
          imp_sum_text=imp_txt,
          diff_imp_sum_text=diff_txt,
          cpl_sum_text=cpl_txt,
      )

  elif tool_name in ("clarity3d_workbench_solve", "clarity3d_layout_solve"):
    runlog_txt, runlog_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.runlog", "*_clarity3dlayout.log")
    )
    cfg_txt, _ = _find_artifact_text(rec, output_rel_pairs, ("*.config",))
    ts_txt, _ = _find_artifact_text(
        rec, output_rel_pairs, ("*tablesummary*.txt", "*_table_summary.log")
    )
    if runlog_txt is not None or cfg_txt is not None or ts_txt is not None:
      parsed_cl = typed_parsers.parse_clarity_runlog(
          runlog_txt or "",
          is_text=True,
          config_text=cfg_txt,
          table_summary_text=ts_txt,
      )
      parsed_cl["path"] = runlog_path
      result["clarity_log"] = parsed_cl
      if parsed_cl.get("resource_config") is not None:
        result["resource_config"] = parsed_cl["resource_config"]
      if runlog_txt is not None and not parsed_cl.get("ok"):
        errs = parsed_cl.get("errors") or ["Clarity 3D runlog reported errors."]
        return (
            result,
            output_files,
            extra_warnings,
            {"code": "CLARITY_RUNLOG_ERROR", "message": str(errs[0])},
        )
    snp_txt, snp_path = _find_artifact_text(
        rec, output_rel_pairs, ("*_fit.s*p", "*.s*p")
    )
    if snp_txt is not None and snp_path is not None:
      result["touchstone"] = typed_parsers.parse_touchstone_dcfitted(
          snp_txt, is_text=True, source_name=snp_path, require_dc=False
      )

  elif tool_name == "powertree_run":
    amm_txt, _ = _find_artifact_text(
        rec, output_rel_pairs, ("powertree_amm_summary.json",)
    )
    if amm_txt is not None:
      try:
        result["amm_summary"] = json.loads(amm_txt)
      except ValueError:
        pass
    pwt_txt, pwt_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.pwt", "*.ptree")
    )
    if pwt_txt is not None and pwt_path is not None:
      result["powertree"] = {
          "ok": True,
          "path": pwt_path,
          "byte_count": len(pwt_txt.encode("utf-8")),
          "line_count": len(pwt_txt.splitlines()),
          "is_zip_archive": pwt_txt.startswith("PK"),
      }

  elif tool_name == "xtractim_run":
    ibs_txt, ibs_path = _find_artifact_text(rec, output_rel_pairs, ("*.ibs",))
    ckt_txt, ckt_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.ckt", "*.pkg", "*.bnp", "*.eparesult")
    )
    csv_txt, csv_path = _find_artifact_text(rec, output_rel_pairs, ("*.csv",))
    htm_txt, htm_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.htm", "*.html")
    )
    result["xtractim"] = {
        "ibis_file": ibs_path,
        "ibis_lines": len(ibs_txt.splitlines()) if ibs_txt else 0,
        "subckt_file": ckt_path,
        "subckt_lines": len(ckt_txt.splitlines()) if ckt_txt else 0,
        "matrix_csv_file": csv_path,
        "matrix_csv_lines": len(csv_txt.splitlines()) if csv_txt else 0,
        "report_file": htm_path,
        "report_present": htm_txt is not None,
    }

  elif tool_name == "broadband_spice_fit":
    bbs_log_txt, bbs_log_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.log",)
    )
    eo_txt, _ = _find_artifact_text(
        rec, output_rel_pairs, ("error_order.txt", "*/error_order.txt")
    )
    if bbs_log_txt is not None or eo_txt is not None:
      parsed_bbs = typed_parsers.parse_bbs_fit_log(
          bbs_log_txt or "",
          is_text=True,
          error_order_text=eo_txt,
      )
      parsed_bbs["path"] = bbs_log_path
      result["bbs_fit"] = parsed_bbs
      if parsed_bbs.get("ok"):
        result["max_fitting_error"] = parsed_bbs.get("max_fitting_error")
        result["is_passive"] = parsed_bbs.get("is_passive")
        result["max_port_rms_error"] = parsed_bbs.get("max_port_rms_error")
        result["max_pole_order"] = parsed_bbs.get("max_pole_order")
    fitted_txt, fitted_path = _find_artifact_text(
        rec,
        output_rel_pairs,
        ("*_fitted.s*p", "*/**_fitted.s*p", "*fitted.s*p"),
    )
    if fitted_txt is not None and fitted_path is not None:
      result["fitted_touchstone"] = typed_parsers.parse_touchstone_dcfitted(
          fitted_txt, is_text=True, source_name=fitted_path, require_dc=False
      )

  elif tool_name == "translate_to_spd":
    tr_log_txt, tr_log_path = _find_artifact_text(
        rec, output_rel_pairs, ("translation.log", "*.spd.log", "*.log")
    )
    if tr_log_txt is not None:
      m_comp = re.search(
          r"Total\s+No\s+Of\s+Components\s+in\s+Design\s+File\s*=\s*(\d+)",
          tr_log_txt,
          re.IGNORECASE,
      )
      m_unlinked = re.search(
          r"Total\s+No\s+Of\s+Components\s+Not\s+Linked\s*=\s*(\d+)",
          tr_log_txt,
          re.IGNORECASE,
      )
      result["translation"] = {
          "log_path": tr_log_path,
          "component_count": int(m_comp.group(1)) if m_comp else None,
          "unlinked_component_count": (
              int(m_unlinked.group(1)) if m_unlinked else None
          ),
      }

  elif tool_name == "celsius_run":
    log_txt, log_path = _find_artifact_text(
        rec, output_rel_pairs, ("*.runlog", "*.log")
    )
    combined_log = log_txt or "\n".join(
        p for p in (rec.stdout, rec.stderr) if p
    )
    if combined_log.strip():
      parsed_therm = typed_parsers.parse_celsius_or_commander_log(
          combined_log, is_text=True
      )
      parsed_therm["path"] = log_path
      result["thermal_log"] = parsed_therm
      if not parsed_therm.get("ok"):
        errs = parsed_therm.get("errors") or ["Celsius log reported errors."]
        return (
            result,
            output_files,
            extra_warnings,
            {"code": "CELSIUS_LOG_ERROR", "message": str(errs[0])},
        )

  elif tool_name == "allegro_extracta":
    dump_txt, dump_path = _find_artifact_text(
        rec, output_rel_pairs, ("extracta_dump.txt", "*.txt")
    )
    if dump_txt is not None:
      view_fields_meta = plan.metadata.get("view_fields")
      first_fields = (
          view_fields_meta[0]
          if isinstance(view_fields_meta, list)
          and len(view_fields_meta) == 1
          and isinstance(view_fields_meta[0], list)
          else None
      )
      parsed_ext = typed_parsers.parse_extracta_ascii(
          dump_txt, is_text=True, expected_fields=first_fields
      )
      parsed_ext["path"] = dump_path
      result["extracta"] = parsed_ext
      if not parsed_ext.get("ok"):
        err_obj = parsed_ext.get("error") or {}
        return (
            result,
            output_files,
            extra_warnings,
            {
                "code": str(err_obj.get("code") or "EXTRACTA_PARSE_ERROR"),
                "message": str(
                    err_obj.get("message")
                    or "Allegro extracta failed to extract view records."
                ),
            },
        )

  elif tool_name == "pspice_run":
    out_txt, out_path = _find_artifact_text(rec, output_rel_pairs, ("*.out",))
    if out_txt is not None:
      parsed_psp = typed_parsers.parse_pspice_out(out_txt, is_text=True)
      parsed_psp["path"] = out_path
      result["pspice"] = parsed_psp
      if not parsed_psp.get("ok"):
        err_obj = parsed_psp.get("error") or {}
        return (
            result,
            output_files,
            extra_warnings,
            {
                "code": str(err_obj.get("code") or "PSPICE_JOB_INCOMPLETE"),
                "message": str(
                    err_obj.get("message")
                    or "PSpice simulation reported errors."
                ),
            },
        )

  if not isinstance(rec.host, hosts.FakeHost):
    missing_msg = _check_required_real_outputs(
        tool_name, plan, result, output_rel_pairs
    )
    if missing_msg is not None:
      return (
          result,
          output_files,
          extra_warnings,
          {"code": "MISSING_SOLVER_OUTPUT", "message": missing_msg},
      )

  return result, output_files, extra_warnings, None


def _check_required_real_outputs(
    tool_name: str,
    plan: templates.TemplatePlan,
    result: dict[str, Any],
    output_rel_pairs: list[tuple[str, str]],
) -> str | None:
  """Verifies that real execution produced the expected primary solver output."""
  out_bases_low = {os.path.basename(rel).lower() for rel, _ in output_rel_pairs}
  if tool_name == "powerdc_resistance_measurement":
    if not result.get("resistances"):
      return (
          "PowerDC RM exited without producing SimulationResult.xml /"
          " Resis.csv resistance measurements."
      )
  elif tool_name == "powerdc_irdrop":
    ir = result.get("irdrop")
    if not isinstance(ir, dict) or not ir.get("ok"):
      return (
          "PowerDC IR-drop exited without producing Sink.csv / SinkPin.csv"
          " results."
      )
  elif tool_name == "powersi_extract_sparams":
    ts = result.get("touchstone")
    if not isinstance(ts, dict) or not ts.get("ok"):
      return "PowerSI EXTRACTION exited without producing a Touchstone .sNp."
  elif tool_name == "powersi_tracecheck":
    if "tracecheck_xml" not in result and "tracecheck_csv" not in result:
      return (
          "PowerSI TraceCheck exited without producing TraceCKResult_*.xml or"
          " impedance summary CSVs."
      )
  elif tool_name == "clarity3d_workbench_solve":
    if not any(
        b.endswith(".3dem") or b.endswith(".config") for b in out_bases_low
    ):
      return "Clarity 3D Workbench exited without saving .3dem / .config."
  elif tool_name == "clarity3d_layout_solve":
    if not any(
        b.endswith((".spd", ".3dem")) or ".s" in b for b in out_bases_low
    ):
      return "Clarity 3D Layout exited without saving output project artifacts."
  elif tool_name == "powertree_run":
    if plan.metadata.get("script_kind") == "amm_python":
      if "amm_summary" not in result:
        return (
            "LayoutWorkbench Python exited without powertree_amm_summary.json."
        )
    elif plan.metadata.get("ptree_mode") == "apply":
      if not any(b.endswith(".spd") for b in out_bases_low):
        return "PowerTree Tcl apply exited without saving .spd."
    elif not any(b.endswith((".pwt", ".ptree")) for b in out_bases_low):
      return "PowerTree Tcl inside PowerDC exited without saving .pwt / .ptree."
  elif tool_name == "celsius_run":
    if (
        not any(
            b.endswith((".3dth", ".3dem", ".spd", ".xml"))
            for b in out_bases_low
        )
        and "thermal_log" not in result
    ):
      return "Celsius run exited without thermal project or log outputs."
  elif tool_name == "xtractim_run":
    if plan.metadata.get("solve", True):
      if not any(
          b.endswith((
              ".ibs",
              ".ckt",
              ".pkg",
              ".bnp",
              ".csv",
              ".htm",
              ".html",
              ".eparesult",
          ))
          for b in out_bases_low
      ):
        return (
            "XtractIM simulation exited without extracted model/report files."
        )
    elif not any(
        b.endswith((".spd", ".ibs", ".ckt", ".pkg", ".csv", ".htm", ".html"))
        for b in out_bases_low
    ):
      return "XtractIM exited without saving model/project artifacts."
  elif tool_name == "broadband_spice_fit":
    bbs = result.get("bbs_fit")
    if (not isinstance(bbs, dict) or not bbs.get("ok")) and not any(
        b.endswith((".ckt", ".cir", "bbsckt.txt")) for b in out_bases_low
    ):
      return "Broadband SPICE exited without macromodel fit outputs."
  elif tool_name == "translate_to_spd":
    exp_spd = str(plan.metadata.get("output_spd") or "board.spd").lower()
    if exp_spd not in out_bases_low:
      return f"Translator exited without producing {exp_spd!r}."
  elif tool_name == "allegro_extracta":
    ext = result.get("extracta")
    if (
        not isinstance(ext, dict)
        or not ext.get("ok")
        or int(ext.get("table_count") or 0) <= 0
    ):
      return "Allegro extracta exited without any extracted view rows."
  elif tool_name == "pspice_run":
    psp = result.get("pspice")
    if not isinstance(psp, dict) or not psp.get("ok"):
      return "PSpice exited without a concluded .out simulation listing."
  return None


async def _execute_typed_plan(
    app_self: server.SigritySimulationMcpApp,
    *,
    tool_name: str,
    plan: templates.TemplatePlan,
    dry_run: bool = False,
    allow_concurrent: bool = False,
    queue_timeout: float = 30.0,
    target: str = "auto",
    host: str = "",
    install_dir: str = "",
    spb_dir: str = "",
    timeout: float = 300.0,
) -> dict[str, Any]:
  """Validates `plan` via `script_guard`, previews or runs it, and parses outputs."""
  base_warnings = list(plan.warnings)
  try:
    ext = app_registry.script_extension_for_language(plan.language)
    preview_os = (
        "linux" if (target or "").strip().lower() == "linux" else "windows"
    )
    preview_work_dir = (
        "/tmp/sigrity_mcp/dry_run"
        if preview_os == "linux"
        else f"{hosts.WINDOWS_WORK_ROOT}\\dry_run"
    )
    preview_script_path = (
        f"{preview_work_dir}/run_script{ext}"
        if preview_os == "linux"
        else f"{preview_work_dir}\\run_script{ext}"
    )
    preview_root = install_dir.strip() or (
        f"{hosts.LINUX_EDATOOLS_CADENCE_PARENT}/sigrity"
        if preview_os == "linux"
        else "C:\\Cadence\\Sigrity"
    )

    spec, norm_lang, prepared_script, preview_argv, prep_warnings = (
        _prepare_spec_and_preview(
            app_self,
            plan,
            preview_os=preview_os,
            preview_root=preview_root,
            preview_script_path=preview_script_path,
        )
    )
    all_warnings = [*base_warnings, *prep_warnings]

    guard_res = script_guard.inspect_script(
        prepared_script,
        language=norm_lang,
        cli_args=list(plan.cli_args),
        work_dir=preview_work_dir,
    )
    if guard_res.blocked:
      first = guard_res.violations[0]
      return _typed_error(
          "GUARD_BLOCKED",
          str(
              first.get("message")
              or "Generated script blocked by script_guard."
          ),
          dry_run=dry_run,
          warnings=all_warnings,
          extra={
              "violation_code": str(first.get("code") or "SCRIPT_BLOCKED"),
              "app": spec.name,
              "language": norm_lang,
              "guard": guard_res.to_dict(),
          },
      )

    token_violation = templates.inspect_template_tokens(plan)
    if token_violation is not None:
      return _typed_error(
          "GUARD_BLOCKED",
          str(token_violation["message"]),
          dry_run=dry_run,
          warnings=all_warnings,
          extra={
              "violation_code": str(token_violation["code"]),
              "app": spec.name,
              "language": norm_lang,
              "guard": {
                  "ok": False,
                  "blocked": True,
                  "language": norm_lang,
                  "violations": [token_violation],
              },
          },
      )

    sanitized_tokens = [val.replace("$", "_") for _, val in plan.token_checks]
    if sanitized_tokens:
      tok_cli_guard = script_guard.inspect_cli_args(
          sanitized_tokens, work_dir=preview_work_dir
      )
      if tok_cli_guard.blocked:
        first_tok = tok_cli_guard.violations[0]
        return _typed_error(
            "GUARD_BLOCKED",
            str(
                first_tok.get("message") or "Parameter blocked by script_guard."
            ),
            dry_run=dry_run,
            warnings=all_warnings,
            extra={
                "violation_code": str(
                    first_tok.get("code") or "SCRIPT_BLOCKED"
                ),
                "app": spec.name,
                "language": norm_lang,
                "guard": tok_cli_guard.to_dict(),
            },
        )

    if dry_run:
      return server.ok_envelope({
          "dry_run": True,
          "job_id": "",
          "app": spec.name,
          "app_key": spec.key,
          "language": norm_lang,
          "cli_family": spec.cli_family,
          "argv": preview_argv,
          "command_line": hosts.quote_windows_cmdline(preview_argv),
          "script": prepared_script,
          "aux_files": [name for name, _ in plan.aux_files],
          "result": {"dry_run": True, **plan.metadata},
          "files": [],
          "warnings": all_warnings,
      })

    exec_host = app_self.resolve_host(target=target, host=host)
    eff_root = await asyncio.to_thread(
        app_self.resolve_install_root, exec_host, install_dir
    )
    eff_spb_root = ""
    if plan.app_name in _SPB_COMPANION_SPECS:
      eff_spb_root = await asyncio.to_thread(
          _resolve_spb_root,
          exec_host,
          explicit_dir=spb_dir,
          sigrity_root=eff_root,
      )

    stageable_inputs: list[str] = []
    for raw_in in plan.input_files:
      exists_local = os.path.isfile(raw_in)
      exists_remote = await asyncio.to_thread(exec_host.file_exists, raw_in)
      if exists_local or exists_remote:
        stageable_inputs.append(raw_in)
        continue
      is_bare_rel = (
          not os.path.isabs(raw_in)
          and ":" not in raw_in
          and "/" not in raw_in
          and "\\" not in raw_in
      )
      if isinstance(exec_host, hosts.FakeHost) and is_bare_rel:
        all_warnings.append(
            "FakeHost executing without local file for relative input"
            f" {raw_in!r}."
        )
        continue
      return _typed_error(
          "MISSING_INPUT_FILE",
          f"Input file not found on client or execution host: {raw_in!r}.",
          dry_run=False,
          warnings=all_warnings,
      )

    runtime_warnings: list[str] = []

    def _build_real_argv(real_script_path: str) -> list[str]:
      real_work_dir = _parent_dir_of_remote_path(
          real_script_path, exec_host.os_kind
      )
      for aux_name, aux_content in plan.aux_files:
        aux_dst = exec_host.join_path(real_work_dir, aux_name)
        exec_host.write_text_file(aux_dst, aux_content)

      active_script = plan.script
      if tool_name == "powersi_extract_sparams" and plan.input_files:
        spd_base = os.path.basename(plan.input_files[0].replace("\\", "/"))
        staged_spd = exec_host.join_path(real_work_dir, spd_base)
        _patch_spd_simulation_sweep(
            exec_host,
            staged_spd,
            f_start_hz=float(plan.metadata.get("f_start_hz", 0.0)),
            f_stop_hz=float(plan.metadata.get("f_stop_hz", 20.0e9)),
            f_step_hz=float(plan.metadata.get("f_step_hz", 50.0e6)),
            sweep_type=str(plan.metadata.get("sweep_type", "linear")),
        )
      elif (
          tool_name == "powertree_run"
          and plan.metadata.get("script_kind") == "tcl"
          and plan.metadata.get("ptree_mode") == "build"
          and plan.metadata.get("auto_start_pins")
          and plan.input_files
      ):
        spd_base = os.path.basename(plan.input_files[0].replace("\\", "/"))
        if spd_base.lower().endswith(".spd"):
          staged_spd = exec_host.join_path(real_work_dir, spd_base)
          try:
            if exec_host.file_exists(staged_spd):
              spd_txt = exec_host.read_text_file(
                  staged_spd, max_bytes=2_097_152
              )
              inferred_pins = templates.infer_spd_powertree_pins(
                  spd_txt, plan.metadata.get("ground_nets")
              )
              if inferred_pins is not None:
                enriched_plan = templates.build_powertree_plan(
                    project_path=spd_base,
                    script_kind="tcl",
                    ground_nets=plan.metadata.get("ground_nets"),
                    start_pos_pin=inferred_pins[0],
                    start_neg_pins=inferred_pins[1],
                    start_voltage=float(
                        plan.metadata.get("start_voltage", 1.0)
                    ),
                )
                active_script = enriched_plan.script
                for ew in enriched_plan.warnings:
                  if ew not in all_warnings and ew not in runtime_warnings:
                    runtime_warnings.append(ew)
          except hosts.HostError:
            pass
      elif (
          tool_name == "xtractim_run"
          and plan.metadata.get("auto_inspect_spd")
          and plan.input_files
      ):
        spd_base = os.path.basename(plan.input_files[0].replace("\\", "/"))
        if spd_base.lower().endswith(".spd"):
          staged_spd = exec_host.join_path(real_work_dir, spd_base)
          try:
            if exec_host.file_exists(staged_spd):
              spd_txt = exec_host.read_text_file(
                  staged_spd, max_bytes=2_097_152
              )
              xim_info = templates.infer_spd_xtractim_setup(spd_txt)
              eff_g = list(plan.metadata.get("ground_nets") or ()) or list(
                  xim_info["ground_nets"]
              )
              eff_p = list(plan.metadata.get("power_nets") or ()) or list(
                  xim_info["power_nets"]
              )
              eff_die = str(plan.metadata.get("die_component") or "")
              eff_bga = str(plan.metadata.get("bga_component") or "")
              eff_mode = str(plan.metadata.get("mode") or "Extraction")
              if (
                  not eff_die
                  and not eff_bga
                  and not xim_info["has_bump_or_ball"]
                  and xim_info["die_component"]
                  and xim_info["bga_component"]
              ):
                eff_die = str(xim_info["die_component"])
                eff_bga = str(xim_info["bga_component"])
              elif (
                  not eff_die
                  and not eff_bga
                  and xim_info["has_bump_or_ball"]
                  and eff_p
                  and eff_g
              ):
                eff_mode = "EPA"
              eff_add_layers = plan.metadata.get("add_bump_ball_layers")
              if eff_add_layers is None:
                eff_add_layers = bool(
                    eff_die and eff_bga and not xim_info["has_bump_or_ball"]
                )
              enriched_plan = templates.build_xtractim_plan(
                  project_path=spd_base,
                  ground_nets=eff_g,
                  power_nets=eff_p,
                  die_component=eff_die,
                  bga_component=eff_bga,
                  mode=eff_mode,
                  add_bump_ball_layers=eff_add_layers,
                  solve=bool(plan.metadata.get("solve", True)),
              )
              active_script = enriched_plan.script
              for ew in enriched_plan.warnings:
                if ew not in all_warnings and ew not in runtime_warnings:
                  runtime_warnings.append(ew)
          except hosts.HostError:
            pass

      if plan.app_name in _SPB_COMPANION_SPECS:
        exe_path = _join_spb_exe(
            eff_spb_root,
            spec.batch_exe_rel or spec.exe_rel,
            os_kind=exec_host.os_kind,
        )
        return [exe_path, *plan.cli_args]

      _, _, updated_prepared, built_argv, _ = (
          app_self.registry.prepare_script_and_argv(
              spec,
              script=active_script,
              language=norm_lang,
              script_path=real_script_path,
              install_root=eff_root,
              os_kind=exec_host.os_kind,
              cli_args=plan.cli_args,
              auto_append_exit=True,
          )
      )
      if active_script != plan.script:
        re_guard = script_guard.inspect_script(
            updated_prepared, language=norm_lang
        )
        if not re_guard.allowed:
          raise jobs.JobError(
              "GUARD_BLOCKED",
              "Refusing enriched solver script blocked by script_guard.",
          )
        exec_host.write_text_file(real_script_path, updated_prepared)
      return built_argv

    rec = await asyncio.to_thread(
        app_self.job_store.execute_script_job,
        spec=spec,
        norm_lang=norm_lang,
        prepared_script=prepared_script,
        script_ext=ext,
        argv_builder=_build_real_argv,
        host=exec_host,
        input_files=stageable_inputs,
        blocking=True,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        warnings=all_warnings,
        timeout=timeout,
    )

    if rec.status == "FAILED":
      diag = dict(rec.diagnosis or {})
      diag_code = str(diag.get("diagnosis_code") or "BATCH_EXECUTION_FAILED")
      diag_msg = str(
          diag.get("diagnosis_message")
          or f"{spec.name} batch workflow failed with rc={rec.rc}."
      )
      is_timeout = (
          diag_code in ("TIMEOUT", "BATCH_TIMEOUT")
          or "timed out" in diag_msg.lower()
      )
      if is_timeout:
        log_entries = await asyncio.to_thread(_collect_workdir_logs, rec)
        log_diag = typed_parsers.diagnose_workdir_solver_logs(
            log_entries, timed_out=True
        )
        if log_diag is not None:
          diag_code = str(log_diag["code"])
          diag_msg = str(log_diag["message"])
          diag["workdir_log_diagnosis"] = log_diag
      return _typed_error(
          diag_code,
          diag_msg,
          dry_run=False,
          job_id=rec.job_id,
          warnings=[*rec.warnings, *runtime_warnings],
          extra={
              "app": spec.name,
              "app_key": spec.key,
              "rc": rec.rc,
              "argv": rec.argv,
              "work_dir": rec.work_dir,
              "diagnosis": diag,
              "stdout": rec.stdout,
              "stderr": rec.stderr,
          },
      )

    parsed_result, out_files, parse_warnings, post_err = (
        await asyncio.to_thread(_parse_tool_artifacts, tool_name, plan, rec)
    )
    combined_warnings = [*rec.warnings, *runtime_warnings, *parse_warnings]
    if post_err is not None:
      return _typed_error(
          post_err["code"],
          post_err["message"],
          dry_run=False,
          job_id=rec.job_id,
          files=out_files,
          warnings=combined_warnings,
          extra={
              "app": spec.name,
              "app_key": spec.key,
              "work_dir": rec.work_dir,
              "result": parsed_result,
          },
      )

    return server.ok_envelope({
        "dry_run": False,
        "job_id": rec.job_id,
        "app": spec.name,
        "app_key": spec.key,
        "status": rec.status,
        "rc": rec.rc,
        "argv": rec.argv,
        "work_dir": rec.work_dir,
        "script": prepared_script,
        "result": parsed_result,
        "files": out_files,
        "warnings": combined_warnings,
    })
  except (
      templates.TemplateError,
      app_registry.AppRegistryError,
      hosts.HostError,
      jobs.JobError,
  ) as exc:
    extra_details = exc.details if isinstance(exc, hosts.HostError) else None
    return _typed_error(
        exc.code,
        exc.message,
        dry_run=dry_run,
        warnings=base_warnings,
        extra=extra_details,
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return _typed_error(
        "TYPED_TOOL_ERROR",
        str(exc),
        dry_run=dry_run,
        warnings=base_warnings,
    )


def build_typed_tools(
    app_self: server.SigritySimulationMcpApp,
) -> list[tuple[Callable[..., Any], dict[str, Any]]]:
  """Builds `(tool_fn, annotations)` pairs for the 14 typed workflow tools."""

  async def powerdc_resistance_measurement(
      spd_path: str,
      pairs: list[dict[str, Any]] | None = None,
      power_nets: list[str] | None = None,
      ground_nets: list[str] | None = None,
      temperature_c: float = 25.0,
      max_edge_m: float = 0.0,
      accuracy_mode: int | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run PowerDC batch loop/path resistance measurement (RM) and parse ResistValue ohms."""
    try:
      plan = templates.build_powerdc_rm_plan(
          spd_path=spd_path,
          pairs=pairs,
          power_nets=power_nets,
          ground_nets=ground_nets,
          temperature_c=temperature_c,
          max_edge_m=max_edge_m,
          accuracy_mode=accuracy_mode,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="powerdc_resistance_measurement",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def powerdc_irdrop(
      spd_path: str,
      vrms: list[dict[str, Any]] | None = None,
      sinks: list[dict[str, Any]] | None = None,
      power_nets: list[str] | None = None,
      ground_nets: list[str] | None = None,
      export_layers: list[str] | None = None,
      temperature_c: float = 25.0,
      max_edge_m: float = 0.0,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run PowerDC static DC IR-drop analysis and parse VRM/sink voltage drops."""
    try:
      plan = templates.build_powerdc_irdrop_plan(
          spd_path=spd_path,
          vrms=vrms,
          sinks=sinks,
          power_nets=power_nets,
          ground_nets=ground_nets,
          export_layers=export_layers,
          temperature_c=temperature_c,
          max_edge_m=max_edge_m,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="powerdc_irdrop",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def powersi_extract_sparams(
      spd_path: str,
      f_start_hz: float = 0.0,
      f_stop_hz: float = 20_000_000_000.0,
      f_step_hz: float = 50_000_000.0,
      sweep_type: str = "linear",
      short_components: list[str] | None = None,
      ports: list[dict[str, Any]] | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Extract PowerSI broadband Touchstone S-parameters and verify the 0 Hz DCfitted point."""
    try:
      plan = templates.build_powersi_sparams_plan(
          spd_path=spd_path,
          f_start_hz=f_start_hz,
          f_stop_hz=f_stop_hz,
          f_step_hz=f_step_hz,
          sweep_type=sweep_type,
          short_components=short_components,
          ports=ports,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="powersi_extract_sparams",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def powersi_tracecheck(
      spd_path: str,
      nets: list[str] | None = None,
      ground_nets: list[str] | None = None,
      diff_pairs: list[list[str]] | None = None,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run PowerSI TraceCheck impedance/coupling analysis and parse SegL/SegC XML & CSVs."""
    try:
      plan = templates.build_powersi_tracecheck_plan(
          spd_path=spd_path,
          nets=nets,
          ground_nets=ground_nets,
          diff_pairs=diff_pairs,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="powersi_tracecheck",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def clarity3d_workbench_solve(
      spd_path: str = "",
      f_start_hz: float = 100_000_000.0,
      f_stop_hz: float = 40_000_000_000.0,
      cpus: int = 8,
      f_step_hz: float = 0.0,
      solve: bool = True,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 600.0,
  ) -> dict[str, Any]:
    """Configure DynamicClarity3dResource and run Clarity 3D Workbench ('-b -n tcl') FEM solve."""
    try:
      plan = templates.build_clarity3d_workbench_plan(
          spd_path=spd_path,
          f_start_hz=f_start_hz,
          f_stop_hz=f_stop_hz,
          cpus=cpus,
          f_step_hz=f_step_hz,
          solve=solve,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="clarity3d_workbench_solve",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def clarity3d_layout_solve(
      spd_path: str,
      mode: str = "fem",
      f_stop_hz: float = 20_000_000_000.0,
      cpus: int = 4,
      solve: bool = True,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 600.0,
  ) -> dict[str, Any]:
    """Run Clarity 3D Layout ('3DFEMExtraction' without '-PSPowerSI_II') or Transient solve."""
    try:
      plan = templates.build_clarity3d_layout_plan(
          spd_path=spd_path,
          mode=mode,
          f_stop_hz=f_stop_hz,
          cpus=cpus,
          solve=solve,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="clarity3d_layout_solve",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def powertree_run(
      project_path: str,
      script_kind: str = "tcl",
      ptree_path: str = "",
      ground_nets: list[str] | None = None,
      start_pos_pin: str = "",
      start_neg_pins: str = "",
      start_voltage: float = 1.0,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Execute headless PowerTree workflows inside PowerDC ('tcl') or LayoutWorkbench ('amm_python')."""
    try:
      plan = templates.build_powertree_plan(
          project_path=project_path,
          script_kind=script_kind,
          ptree_path=ptree_path,
          ground_nets=ground_nets,
          start_pos_pin=start_pos_pin,
          start_neg_pins=start_neg_pins,
          start_voltage=start_voltage,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="powertree_run",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def optimizepi_run(
      spd_path: str,
      workflow: str = "PostLayoutDecapResp",
      f_start_hz: float = 1_000.0,
      f_stop_hz: float = 1_000_000_000.0,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run OptimizePI ('-PSOptimizePI_20') post-layout decap/PDN target-impedance analysis."""
    try:
      plan = templates.build_optimizepi_plan(
          spd_path=spd_path,
          workflow=workflow,
          f_start_hz=f_start_hz,
          f_stop_hz=f_stop_hz,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="optimizepi_run",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def celsius_run(
      project_path: str,
      solver_variant: str = "CelsiusStudio",
      ambient_temp_c: float = 25.0,
      solve: bool = True,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 600.0,
  ) -> dict[str, Any]:
    """Run Celsius 3D/CFD ('-b -n tcl'), Celsius EC Commander JSON, or PowerDC electro-thermal solve."""
    try:
      plan = templates.build_celsius_plan(
          project_path=project_path,
          solver_variant=solver_variant,
          ambient_temp_c=ambient_temp_c,
          solve=solve,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="celsius_run",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def xtractim_run(
      project_path: str,
      ground_nets: list[str] | None = None,
      power_nets: list[str] | None = None,
      die_component: str = "",
      bga_component: str = "",
      mode: str = "Extraction",
      add_bump_ball_layers: bool | None = None,
      solve: bool = True,
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run XtractIM ('-PSXtractIM_20') broadband package RLC/IBIS or EPA extraction."""
    try:
      plan = templates.build_xtractim_plan(
          project_path=project_path,
          ground_nets=ground_nets,
          power_nets=power_nets,
          die_component=die_component,
          bga_component=bga_component,
          mode=mode,
          add_bump_ball_layers=add_bump_ball_layers,
          solve=solve,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="xtractim_run",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def broadband_spice_fit(
      touchstone_path: str,
      output_subckt: str = "channel_fit.cir",
      engine: str = "Broadband SPICE",
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Check Touchstone passivity/DC point and fit a SPICE macromodel via BbsCon (-Checking)."""
    try:
      plan = templates.build_broadband_spice_plan(
          touchstone_path=touchstone_path,
          output_subckt=output_subckt,
          engine=engine,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)

    return await _execute_typed_plan(
        app_self,
        tool_name="broadband_spice_fit",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def translate_to_spd(
      translator: str,
      input_path: str,
      output_spd: str = "board.spd",
      layer_map_path: str = "",
      tech_path: str = "",
      spdlinks_format: str = "",
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Translate CAD layouts (.dsn, .gds, .ndd, .oas, .asc, .rif, .brd/.mcm/.sip) to .spd via *Con.exe."""
    try:
      plan = templates.build_translator_plan(
          translator=translator,
          input_path=input_path,
          output_spd=output_spd,
          layer_map_path=layer_map_path,
          tech_path=tech_path,
          spdlinks_format=spdlinks_format,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="translate_to_spd",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        timeout=timeout,
    )

  async def allegro_extracta(
      brd_path: str,
      views: list[str] | None = None,
      spb_dir: str = "",
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 180.0,
  ) -> dict[str, Any]:
    """Run Cadence Allegro 'extracta -q -s -k' ASCII view extraction and parse !-delimited records."""
    try:
      plan = templates.build_extracta_plan(
          brd_path=brd_path,
          views=views,
      )
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="allegro_extracta",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        spb_dir=spb_dir,
        timeout=timeout,
    )

  async def pspice_run(
      netlist_path: str,
      spb_dir: str = "",
      dry_run: bool = False,
      allow_concurrent: bool = False,
      queue_timeout: float = 30.0,
      target: str = "auto",
      host: str = "",
      install_dir: str = "",
      timeout: float = 300.0,
  ) -> dict[str, Any]:
    """Run Cadence PSpice batch simulation ('psp_cmd.exe') and parse .PRINT, .FOUR, and ORPSIM status."""
    try:
      plan = templates.build_pspice_plan(netlist_path=netlist_path)
    except templates.TemplateError as exc:
      return _typed_error(exc.code, exc.message, dry_run=dry_run)
    return await _execute_typed_plan(
        app_self,
        tool_name="pspice_run",
        plan=plan,
        dry_run=dry_run,
        allow_concurrent=allow_concurrent,
        queue_timeout=queue_timeout,
        target=target,
        host=host,
        install_dir=install_dir,
        spb_dir=spb_dir,
        timeout=timeout,
    )

  return [
      (powerdc_resistance_measurement, server.ANN_SAFE_EXECUTE),
      (powerdc_irdrop, server.ANN_SAFE_EXECUTE),
      (powersi_extract_sparams, server.ANN_SAFE_EXECUTE),
      (powersi_tracecheck, server.ANN_SAFE_EXECUTE),
      (clarity3d_workbench_solve, server.ANN_SAFE_EXECUTE),
      (clarity3d_layout_solve, server.ANN_SAFE_EXECUTE),
      (powertree_run, server.ANN_SAFE_EXECUTE),
      (optimizepi_run, server.ANN_SAFE_EXECUTE),
      (celsius_run, server.ANN_SAFE_EXECUTE),
      (xtractim_run, server.ANN_SAFE_EXECUTE),
      (broadband_spice_fit, server.ANN_SAFE_EXECUTE),
      (translate_to_spd, server.ANN_SAFE_EXECUTE),
      (allegro_extracta, server.ANN_SAFE_EXECUTE),
      (pspice_run, server.ANN_SAFE_EXECUTE),
  ]
