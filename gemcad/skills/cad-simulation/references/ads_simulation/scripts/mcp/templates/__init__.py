"""Verified netlist, Momentum CLI, LineCalc, and SPICE macromodel templates."""

from __future__ import annotations

from . import solvers_and_models

DOC_ONLY_COMMANDS = solvers_and_models.DOC_ONLY_COMMANDS
TemplateError = solvers_and_models.TemplateError
TemplatePlan = solvers_and_models.TemplatePlan
build_circuit_netlist_plan = solvers_and_models.build_circuit_netlist_plan
build_linecalc_plan = solvers_and_models.build_linecalc_plan
build_momentum_batch_plan = solvers_and_models.build_momentum_batch_plan
build_spice_model_plan = solvers_and_models.build_spice_model_plan
compute_linecalc_analytical = solvers_and_models.compute_linecalc_analytical
detect_doc_only_warnings = solvers_and_models.detect_doc_only_warnings

__all__ = [
    "DOC_ONLY_COMMANDS",
    "TemplateError",
    "TemplatePlan",
    "build_circuit_netlist_plan",
    "build_linecalc_plan",
    "build_momentum_batch_plan",
    "build_spice_model_plan",
    "compute_linecalc_analytical",
    "detect_doc_only_warnings",
]
