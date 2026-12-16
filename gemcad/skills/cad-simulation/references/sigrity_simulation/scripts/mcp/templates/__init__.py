"""Tcl, Python, JSON, and CLI template builders for typed Sigrity MCP tools (documented syntax; live status in matrix.json)."""

from __future__ import annotations

import sys

_USED_PACKAGE_IMPORTS = False
try:
  from templates import em_thermal_and_ic  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  from templates import power_and_si  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

DOC_ONLY_TCL_COMMANDS = power_and_si.DOC_ONLY_TCL_COMMANDS
PORT_ROLE_ORDER = power_and_si.PORT_ROLE_ORDER
TemplateError = power_and_si.TemplateError
TemplatePlan = power_and_si.TemplatePlan
VALID_TRANSLATORS = em_thermal_and_ic.VALID_TRANSLATORS

build_broadband_spice_plan = em_thermal_and_ic.build_broadband_spice_plan
build_celsius_plan = em_thermal_and_ic.build_celsius_plan
build_clarity3d_layout_plan = em_thermal_and_ic.build_clarity3d_layout_plan
build_clarity3d_workbench_plan = (
    em_thermal_and_ic.build_clarity3d_workbench_plan
)
build_extracta_plan = em_thermal_and_ic.build_extracta_plan
build_optimizepi_plan = power_and_si.build_optimizepi_plan
build_powerdc_irdrop_plan = power_and_si.build_powerdc_irdrop_plan
build_powerdc_rm_plan = power_and_si.build_powerdc_rm_plan
build_powersi_sparams_plan = power_and_si.build_powersi_sparams_plan
build_powersi_tracecheck_plan = power_and_si.build_powersi_tracecheck_plan
build_powertree_plan = power_and_si.build_powertree_plan
build_pspice_plan = em_thermal_and_ic.build_pspice_plan
build_translator_plan = em_thermal_and_ic.build_translator_plan
build_xtractim_plan = em_thermal_and_ic.build_xtractim_plan
detect_doc_only_warnings = power_and_si.detect_doc_only_warnings
infer_spd_powertree_pins = power_and_si.infer_spd_powertree_pins
infer_spd_xtractim_setup = em_thermal_and_ic.infer_spd_xtractim_setup
inspect_template_tokens = power_and_si.inspect_template_tokens
sort_ports_by_role = power_and_si.sort_ports_by_role

__all__ = [
    "DOC_ONLY_TCL_COMMANDS",
    "PORT_ROLE_ORDER",
    "TemplateError",
    "TemplatePlan",
    "VALID_TRANSLATORS",
    "build_broadband_spice_plan",
    "build_celsius_plan",
    "build_clarity3d_layout_plan",
    "build_clarity3d_workbench_plan",
    "build_extracta_plan",
    "build_optimizepi_plan",
    "build_powerdc_irdrop_plan",
    "build_powerdc_rm_plan",
    "build_powersi_sparams_plan",
    "build_powersi_tracecheck_plan",
    "build_powertree_plan",
    "build_pspice_plan",
    "build_translator_plan",
    "build_xtractim_plan",
    "detect_doc_only_warnings",
    "infer_spd_powertree_pins",
    "infer_spd_xtractim_setup",
    "inspect_template_tokens",
    "sort_ports_by_role",
]
