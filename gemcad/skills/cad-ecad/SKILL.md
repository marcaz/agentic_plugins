---
name: cad-ecad
description: >-
  Desktop PCB layout, schematic capture, ECAD-MCAD co-design, DRC/DFM checks,
  fabrication exports (STEP, Gerber, ODB++, IPC-2581, BOM), and desktop analog
  circuit simulation. Use for commercial desktop PCB and schematic projects.
  Don't use if open-source PCB or SPICE tools are explicitly requested.
metadata:
  publisher: google
---

# PCB & Schematic ECAD (`cad-ecad`)

> **In this repository:** for KiCad 10 routing, repair or live edits use `kicad-layout` / `kicad-pilot`; for Altium use the `altium-*` skills; for part prices and stock use `bomprice`.


Call `gemcad_status()` first to detect live sessions, paired hosts, and
`recommended_skill_paths`. Before calling mutating suite tools, read only the
single matching suite playbook returned in `recommended_skill_paths` (under
`references/` in this skill directory).
