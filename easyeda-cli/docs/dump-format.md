# pcb-dump format (v1)

Produced by `scripts/snippets/pcb-dump.js` (one read-only invoke), consumed by `scripts/view.mjs`
and `scripts/place.mjs`. The wrapper stores it as evidence (`NNN-pcb-dump.json`, the dump is `value`).

All lengths are **mm**, in the **board frame**: origin at the lower-left corner of the board outline's
bounding box, X right, Y up (same frame as the `xMm/yMm` args of `pcb-place`, `pcb-track`, `pcb-outline`
with `originMm` = that corner). Angles in degrees, counter-clockwise positive as reported by the editor.
Fields marked optional are omitted when not requested or not available.

```jsonc
{
  "ok": true,
  "v": 1,
  "units": "mm",
  "originMil": [x, y],               // board-frame origin in editor mil coordinates
  "board": {
    "w": 35, "h": 25,                // outline bbox size; null when there is no outline
    "outline": [[x, y], ...],        // outline polygon points (arcs approximated)
    "holes": [{ "id": "...", "x": 3, "y": 3, "d": 2.2 }]   // non-plated mounting holes (MH*)
  },
  "parts": [{
    "ref": "U1", "id": "<primitiveId>", "fp": "SOT-223-3_...", "lcsc": "C6186",
    "x": 25, "y": 12, "rot": 180,     // component origin (what pcb-place sets) and rotation
    "side": "top" | "bottom", "locked": false,
    "bbox": [x0, y0, x1, y1],         // editor bbox (includes silkscreen and designator text)
    "padBox": [x0, y0, x1, y1],       // extent of the part's pads (copper only)
    "pads": [{ "num": "1", "net": "GND", "x": 21.4, "y": 14.3, "w": 1.5, "h": 2.0,
               "rot": 180, "hole": 0, "layer": 1 }]   // absolute pad centre; w/h unrotated pad size
  }],
  "nets": ["GND", "VBUS", ...],
  "tracks":  [{ "id": "...", "net": "VBUS", "layer": 1, "w": 0.3, "x1": 0, "y1": 0, "x2": 1, "y2": 1 }],
  "arcs":    [{ "id": "...", "net": "...", "layer": 1, "w": 0.2, "x1": 0, "y1": 0, "x2": 1, "y2": 1, "angle": 90 }],
  "vias":    [{ "id": "...", "net": "GND", "x": 5, "y": 5, "d": 0.6, "hole": 0.3 }],
  "pours":   [{ "id": "...", "net": "GND", "layer": 1, "fills": [[[x, y], ...], ...] }],   // optional
  "keepouts":[{ "id": "...", "layer": 1, "rules": [5], "poly": [[x, y], ...] }],
  "ratlines":[{ "net": "VBUS", "x1": 0, "y1": 0, "x2": 1, "y2": 1 }],   // unrouted connections
  "drc":     { "state": "passed", "violations": [{ "rule": "...", "x": 1, "y": 2, "obj1": "...", "obj2": "..." }] }  // optional
}
```

Rules:
- `include` arg selects sections: `outline, parts, pads, tracks, vias, pours, keepouts, ratlines, drc, silk`
  (`silk`: designator text boxes per part, drawn dashed by `view`)
  (default all but `pours` fills and `drc`, which are slower). `regionMm:[x0,y0,x1,y1]` and `nets:[...]`
  filter tracks, vias, pads and ratlines.
- Pad offsets for placement: offset = pad − part origin, in the part's current rotation. To move a part
  to rotation r', rotate offsets by (r' − rot) about the origin, counter-clockwise for a positive difference
  (confirmed live on 4.1.128, top side: R0402 pad 2 is at +x at rot 0, +y at rot 90, −y at rot 270).
  Bottom-side parts were not checked.

Additions made by the implementation (all optional for consumers, v stays 1):
- Top level: `pcb` (PCB name), `unrouted` (ratline total from the editor, with `ratlines`), `counts`,
  `filter` (the regionMm / nets that were applied), `notes` (fallbacks taken), `fillScaleMil` (with pour fills).
- `board.holes[]`: `num` (pad number, e.g. MH1). Any free drilled pad is listed, not only MH*.
- `pads[]`: `shape` ("RECT" | "OVAL" | "ELLIPSE" | "POLYGON"). `rot` is the pad's absolute rotation, 0-360.
  A POLYGON pad also has `poly` (absolute points); its `w`/`h` are the polygon's extent and `rot` is 0.
  `hole` is set for multi-layer pads only (the longer side of a slot).
- `vias[]`: `type` (0 normal, 2 stitching). `pours[]`: `name`, `poly` (boundary) always; `fills` (rings,
  even-odd, thermal spokes left out) only with include `pours`. `drc`: `total`, and `type`, `why` per violation;
  state `error` with `error` when the DRC run was incomplete.
- With `regionMm` / `nets` every part is still listed with its full `padBox`; only its `pads` list is filtered.
- `bbox` comes from `pcb_Primitive.getPrimitivesBBox`; `board.w/h` and the origin from the outline polyline's
  own points (its bbox would include the line width).
