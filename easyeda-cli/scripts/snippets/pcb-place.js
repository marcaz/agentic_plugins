// Place PCB components by designator, in millimetres relative to the board origin (outline lower-left).
// Reports each part's boxes and any pairwise overlaps or parts outside the outline.
// Two kinds of boxes: "pads" = extent of the part's pads (copper), "bbox" = the editor's bounding box,
// which includes silkscreen (U1 SOT-223: 9.2 x 6.8 mm against 8.4 x 5.7 mm of pads). The checks use
// `box` (default "pads"): two parts overlap when their boxes are closer than clearanceMm; a part is
// outside when its box crosses the board rectangle. A part without pads is checked by its bbox.
// args: { originMm?: [0,0], boardMm?: [w, h] (enables the outside check), pcbName?: string,
//         box?: "pads" | "bbox" (default "pads"), clearanceMm?: 0.2 (used with box "pads"; 0 with "bbox"
//         unless given), parts: [{ designator: "U1", xMm, yMm, rotation?: deg, side?: "top"|"bottom", lock?: bool }] }
// The output of scripts/place.mjs (`pcbPlaceArgs`) can be passed as it is.
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const mode = A.box === undefined ? 'pads' : A.box;
  if (mode !== 'pads' && mode !== 'bbox') return fail('PARAM_INVALID', 'box must be "pads" or "bbox"');
  const clearance = A.clearanceMm !== undefined ? Number(A.clearanceMm) : (mode === 'pads' ? 0.2 : 0);
  if (!(clearance >= 0)) return fail('PARAM_INVALID', 'clearanceMm must be >= 0');
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const all = await eda.pcb_PrimitiveComponent.getAll();
  const byDes = {};
  for (const c of all) { const d = c.getState_Designator(); if (d) byDes[d] = c; }
  const placed = []; const failed = [];
  for (const p of A.parts || []) {
    const c = byDes[p.designator];
    if (!c) { failed.push({ designator: p.designator, code: 'NOT_FOUND', message: 'not on PCB (import first?)' }); continue; }
    try {
      const mod = { x: ox + mm2mil(p.xMm), y: oy + mm2mil(p.yMm) };
      if (p.rotation !== undefined) mod.rotation = p.rotation;
      if (p.side) mod.layer = p.side === 'bottom' ? 2 : 1;
      if (p.lock !== undefined) mod.primitiveLock = !!p.lock;
      await eda.pcb_PrimitiveComponent.modify(c.getState_PrimitiveId(), mod);
      placed.push(p.designator);
    } catch (e) { failed.push({ designator: p.designator, code: e.code || 'EXCEPTION', message: String(e.message || e) }); }
  }
  // Pad extent in mil. Shape: ["RECT"|"OVAL"|"ELLIPSE", w, h] unrotated, or ["POLYGON", [x, y, "L", x, y, ...]]
  // in absolute coordinates. The pad rotation is absolute.
  const padExt = (p) => {
    let shape; let x; let y; let rot = 0;
    try { shape = p.getState_Pad(); x = p.getState_X(); y = p.getState_Y(); rot = Number(p.getState_Rotation()) || 0; } catch (e) { return null; }
    if (Array.isArray(shape) && shape[0] === 'POLYGON' && Array.isArray(shape[1])) {
      const n = shape[1].filter((v) => typeof v === 'number');
      if (n.length >= 6) {
        let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
        for (let i = 0; i + 1 < n.length; i += 2) { x0 = Math.min(x0, n[i]); x1 = Math.max(x1, n[i]); y0 = Math.min(y0, n[i + 1]); y1 = Math.max(y1, n[i + 1]); }
        return [x0, y0, x1, y1];
      }
    }
    if (typeof x !== 'number' || typeof y !== 'number') return null;
    let w = mm2mil(1); let h = mm2mil(1);
    if (Array.isArray(shape) && typeof shape[1] === 'number') { w = shape[1]; h = typeof shape[2] === 'number' ? shape[2] : shape[1]; }
    const c = Math.abs(Math.cos(rot * Math.PI / 180)); const s = Math.abs(Math.sin(rot * Math.PI / 180));
    const hw = (w * c + h * s) / 2; const hh = (w * s + h * c) / 2;
    return [x - hw, y - hh, x + hw, y + hh];
  };
  const toMm = (b) => [mil2mm(b[0] - ox), mil2mm(b[1] - oy), mil2mm(b[2] - ox), mil2mm(b[3] - oy)];
  // Read back both boxes of all components.
  const boxes = [];
  for (const c of await eda.pcb_PrimitiveComponent.getAll()) {
    const id = c.getState_PrimitiveId();
    let bbox = null; let pads = null;
    try { const bb = await eda.pcb_Primitive.getPrimitivesBBox([id]); if (bb) bbox = toMm([bb.minX, bb.minY, bb.maxX, bb.maxY]); } catch (e) { /* no box */ }
    try {
      const pb = [Infinity, Infinity, -Infinity, -Infinity];
      for (const p of (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || []) {
        const e = padExt(p); if (!e) continue;
        pb[0] = Math.min(pb[0], e[0]); pb[1] = Math.min(pb[1], e[1]); pb[2] = Math.max(pb[2], e[2]); pb[3] = Math.max(pb[3], e[3]);
      }
      if (pb[0] !== Infinity) pads = toMm(pb);
    } catch (e) { /* no pads */ }
    if (!bbox && !pads) continue;
    boxes.push({ d: c.getState_Designator(), layer: c.getState_Layer(), bbox, pads });
  }
  const TOL = 0.005; // mm
  const check = (kind, gap) => {
    const pick = (x) => (kind === 'pads' ? (x.pads || x.bbox) : (x.bbox || x.pads));
    const overlaps = []; const outside = []; const gaps = [];
    for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
      if (boxes[i].layer !== boxes[j].layer) continue;
      const a = pick(boxes[i]); const b = pick(boxes[j]);
      // Real gap (Euclidean between the rectangles, negative = overlapping). TOL absorbs the editor's
      // 1-2 um rounding of pad positions: place.mjs plans exact clearance gaps (seen live: 0.248 for 0.25).
      const dx = Math.max(a[0] - b[2], b[0] - a[2]); const dy = Math.max(a[1] - b[3], b[1] - a[3]);
      const g = dx > 0 && dy > 0 ? Math.hypot(dx, dy) : Math.max(dx, dy);
      if (g < gap - TOL) { overlaps.push([boxes[i].d, boxes[j].d]); gaps.push({ a: boxes[i].d, b: boxes[j].d, gapMm: Math.round(g * 1000) / 1000 }); }
    }
    if (A.boardMm) for (const x of boxes) { const b = pick(x); if (b[0] < -TOL || b[1] < -TOL || b[2] > A.boardMm[0] + TOL || b[3] > A.boardMm[1] + TOL) outside.push(x.d); }
    return { overlaps, outside, gaps };
  };
  const used = check(mode, clearance);
  const other = check(mode === 'pads' ? 'bbox' : 'pads', mode === 'pads' ? 0 : 0.2);
  const ok = failed.length === 0;
  const res = {
    ok, placed, failed, box: mode, clearanceMm: clearance, overlaps: used.overlaps, overlapGapsMm: used.gaps.length ? used.gaps : undefined, outside: used.outside,
    boxesMm: boxes.filter((x) => x.bbox).map((x) => ({ designator: x.d, layer: x.layer, box: x.bbox })),
    padBoxesMm: boxes.filter((x) => x.pads).map((x) => ({ designator: x.d, layer: x.layer, box: x.pads })),
    warning: used.overlaps.length || used.outside.length
      ? (mode === 'pads' ? 'pad boxes closer than clearanceMm or outside the board: fix before routing' : 'bounding boxes overlap or leave the board: fix before routing (boxes include silkscreen, so small overlaps may be acceptable)')
      : undefined,
    error: ok ? undefined : { code: 'PARTIAL', message: failed.length + ' parts not placed' },
  };
  if (mode === 'pads') { res.bboxOverlaps = other.overlaps; res.bboxOutside = other.outside; } else { res.padOverlaps = other.overlaps; res.padOutside = other.outside; }
  return res;
});
