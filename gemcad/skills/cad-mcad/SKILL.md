---
name: cad-mcad
description: >-
  Mechanical 3D CAD, parametric part and assembly modeling, drawings, CAM,
  sheet metal, structural/thermal FEA, and PDM workflows across paired desktop
  and cloud MCAD suites. Use when working with native commercial mechanical CAD
  projects, live desktop sessions, or cloud parametric CAD documents. Don't use
  if open-source Linux CAD is explicitly requested.
metadata:
  publisher: google
---

# Mechanical CAD (`cad-mcad`)

Call `gemcad_status()` first to detect live sessions, paired hosts, and
`recommended_skill_paths`. Before calling mutating suite tools, read only the
single matching suite playbook returned in `recommended_skill_paths` (under
`references/` in this skill directory).
