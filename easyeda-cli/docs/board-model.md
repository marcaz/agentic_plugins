# Board model (`board-model` snippet, v1)

Input of the offline tools in `scripts/lib`. Lengths in mil, editor data origin, Y up, angles in degrees. Arrays keep it small.

| Field | Content |
|---|---|
| `uuid`, `pcb`, `layers` | document, name, enabled copper layers (1 top, 2 bottom, 15+ inner) |
| `lines` | `[id, net, layer, width, x1, y1, x2, y2, locked]` |
| `vias` | `[id, net, x, y, hole, diameter, type, locked]`; type 1 = blind or buried (blocks all layers, never edited), 2 = stitching |
| `comps` | `{ref, id, layer, x, y, rot, locked, part, pads, fills}`; pads `[id, number, net, layer, x, y, rot, shape, hole, [holeDx, holeDy, holeRot]?]` (layer 12 = through), fills `[layer, net, x0, y0, x1, y1]` (copper inside the footprint, bounding box) |
| `free`, `arcLines`, `looseFills` | free pads (as pads), arcs and polylines as chords, copper outside parts. Obstacles only |
| `notes`, `incomplete` | remarks for the user; what could not be read. `propose_route` refuses a board with `incomplete` entries |
| `outline`, `pours`, `keepouts` | polygon sources, `[net, layer]`, `[layer, ruleTypes, x0, y0, x1, y1]` |
| `rules`, `netRules` | as the editor returns them; `scripts/lib/rules.mjs` reads them |
| `sig` | hash of the rules, arcs, polylines and regions, part of `rev` |
| `rev` | hash of tracks, vias, part positions and `sig`; ignores ids and track direction |

A proposal (`<workdir>/.easyeda-cli/proposals/P1.json`) holds `rev`, `ops` (`delete` ids, `move`, `create` records), `inverse` for undo and the `report`.
Records: `["T", net, layer, width, x1, y1, x2, y2]`, `["V", net, x, y, hole, diameter, type?]`.
