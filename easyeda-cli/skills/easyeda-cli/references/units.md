# Units, frames, layers

## Schematic

- Unit: 10 mil (0.254 mm). Grid: 5 or 10 units. A4 sheet about 1170 × 825, origin bottom-left, Y up.
- Keep parts and flags at least 100 units inside the sheet border; closer gives
  `OBJECTOUTSIDESHEET` warnings (ground flags on left-edge parts are the usual case).
- Title block sits at the bottom right (about x > 760, y < 130): keep it clear.
- A symbol's `x, y` is its anchor, not the body centre. `sch-place` returns the body box and every
  pin's absolute point; `lib-find --symbolGeometry` shows them before placing.
- Wires must be orthogonal and end exactly on pin points (taken from `sch-pins`, never computed).

## PCB

- API unit: mil. Snippets take mm (`xMm`, `widthMm`...) relative to `originMm` (outline lower-left).
- Y is up, like the schematic. `pcb_MathPolygon` rectangle `['R', x, yTop, w, h, rot, radius]`
  uses the top-left corner.
- Pour fill geometry reads back in 10 mil units.

| Layer id | Layer |
|---|---|
| 1 | Top copper |
| 2 | Bottom copper |
| 3 / 4 | Top / bottom silkscreen |
| 11 | Board outline |
| 12 | Multi-layer (through-hole pads, NPTH) |
| 15, 16, ... | Inner 1, Inner 2, ... |

Region rule ids for `pcb_PrimitiveRegion`: 2 no components, 5 no wires, 6 no fills, 7 no pours.

## JLCPCB 2-layer DRC defaults (rule set "JLCPCB Capability(Two Layers Board)", 1 oz)

| Rule | Value |
|---|---|
| Track to track | 0.102 mm |
| Other copper clearances | about 0.152 mm |
| Copper to hole | 0.176 mm |
| Copper to board outline | 0.3 mm |
| Hole to hole | 0.3 mm |

Use 8 mil (0.2 mm) signal tracks, 12-20 mil for power, vias 12/24 mil.
