"""Guarded CST Studio Suite and IdEM template builders for `cst-simulation`."""

from __future__ import annotations

if __package__:
  from . import solvers_and_models  # pylint: disable=g-import-not-at-top
else:
  import solvers_and_models  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

TemplateError = solvers_and_models.TemplateError
TemplatePlan = solvers_and_models.TemplatePlan

__all__ = [
    "TemplateError",
    "TemplatePlan",
    "solvers_and_models",
]
