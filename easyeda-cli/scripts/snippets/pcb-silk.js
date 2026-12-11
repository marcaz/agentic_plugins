// Place the silkscreen designators of PCB parts automatically: upright (0 or 90 degrees, reads from the
// bottom or the right), inside the board outline, off pads, vias, holes and other labels, close to their part.
// Edits designator texts only (position, rotation, size, visibility); parts, tracks and pours are not touched.
// Biggest parts first. Each label tries positions around its part's pad box and body box, then a 0.1 mm grid
// near the part; if nothing fits it is shrunk once (shrinkHeightMm), then hidden (still in the BOM and
// assembly drawing). Text extent is measured with getPrimitivesBBox after setting the size, never guessed.
// pcb_Drc.checkDetailed has no silkscreen rule group on 4.1.128 (checked live), so the silk checks
// (label on pad / via / hole, outside the board, label on label) are computed here, before and after.
// args: { parts?: [refs] (default: all), heightMm?: 0.8 (text height; JLCPCB min about 0.8 mm),
//         shrinkHeightMm?: 0.6, lineWidthMm?: 0.153 (stroke, JLCPCB min 0.15), clearanceMm?: 0.15,
//         edgeMm?: 0.3 (inset from the board outline), maxDistMm?: 1.5 (label to own pads), mode?: "auto" | "hide", hide?: [refs], keep?: [refs],
//         dryRun?: false (plan and report only, labels go back where they were), drc?: true, pcbName? }
// Result: labels [{ref, x, y, rot, height, status: placed|shrunk|hidden|kept, reason}] (mm, board frame =
// outline bbox lower-left), silk {before, after} issue lists, drc {before, after} counts.
return guarded(async () => {
  const mode = A.mode || 'auto';
  if (mode !== 'auto' && mode !== 'hide') return fail('PARAM_INVALID', 'mode must be "auto" or "hide" (there is no short value text on library parts to show instead)');
  const H0 = A.heightMm !== undefined ? Number(A.heightMm) : 0.8;
  const H1 = A.shrinkHeightMm !== undefined ? Number(A.shrinkHeightMm) : 0.6;
  const LW = A.lineWidthMm !== undefined ? Number(A.lineWidthMm) : 0.153;
  const CL = A.clearanceMm !== undefined ? Number(A.clearanceMm) : 0.15;
  const EDGE = A.edgeMm !== undefined ? Number(A.edgeMm) : 0.3;
  const MAXD = A.maxDistMm !== undefined ? Number(A.maxDistMm) : 1.5;
  const BAND = 0.3; // footprint silk outlines run along the edge of a part's bbox: keep labels off that band
  if (![H0, H1, LW, CL, EDGE].every((v) => Number.isFinite(v) && v >= 0) || !(H0 > 0)) return fail('PARAM_INVALID', 'heightMm, shrinkHeightMm, lineWidthMm, clearanceMm, edgeMm must be numbers >= 0');
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const g = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
  const RAD = Math.PI / 180;
  const notes = [];

  // ---- board frame and outline (mm, outline bbox lower-left)
  const arcPts = (x1, y1, ang, x2, y2) => {
    const a = ang * RAD; const cl = Math.hypot(x2 - x1, y2 - y1);
    if (!(Math.abs(a) > 1e-6) || !(cl > 1e-9) || Math.abs(Math.sin(a / 2)) < 1e-9) return [[x2, y2]];
    const d = (cl / 2) / Math.tan(a / 2);
    const cx = (x1 + x2) / 2 - (y2 - y1) / cl * d; const cy = (y1 + y2) / 2 + (x2 - x1) / cl * d;
    const n = Math.max(2, Math.ceil(Math.abs(ang) / 22.5)); const a0 = Math.atan2(y1 - cy, x1 - cx); const r = Math.hypot(x1 - cx, y1 - cy);
    const out = []; for (let i = 1; i < n; i++) out.push([cx + r * Math.cos(a0 + a * i / n), cy + r * Math.sin(a0 + a * i / n)]);
    out.push([x2, y2]); return out;
  };
  const ring = (s) => {
    if (!Array.isArray(s) || !s.length) return [];
    if (s[0] === 'R') { // ['R', x, yTop, w, h, rot, cornerRadius]; rounded corners matter for the edge check
      const [, x, y, w, h, rot, rad] = s; const r = Math.max(0, Math.min(rad || 0, w / 2, h / 2));
      let pts = [];
      if (!(r > 0)) pts = [[x, y - h], [x + w, y - h], [x + w, y], [x, y]];
      else {
        const corner = (cx, cy, a0) => { for (let i = 0; i <= 6; i++) pts.push([cx + r * Math.cos((a0 + 15 * i) * RAD), cy + r * Math.sin((a0 + 15 * i) * RAD)]); };
        corner(x + r, y - h + r, 180); corner(x + w - r, y - h + r, 270); corner(x + w - r, y - r, 0); corner(x + r, y - r, 90);
      }
      if (rot) { const c = Math.cos(rot * RAD); const sn = Math.sin(rot * RAD); pts = pts.map(([px, py]) => [x + (px - x) * c - (py - y) * sn, y + (px - x) * sn + (py - y) * c]); }
      return pts;
    }
    if (s[0] === 'CIRCLE') { const [, cx, cy, r] = s; const o = []; for (let i = 0; i < 24; i++) o.push([cx + r * Math.cos(i * 15 * RAD), cy + r * Math.sin(i * 15 * RAD)]); return o; }
    const pts = []; let m = 'L'; let i = 0;
    while (i < s.length) {
      if (typeof s[i] === 'string') { m = s[i]; i++; continue; }
      if (m === 'ARC' || m === 'CARC') { const l = pts[pts.length - 1]; if (l) pts.push(...arcPts(l[0], l[1], s[i], s[i + 1], s[i + 2])); else pts.push([s[i + 1], s[i + 2]]); i += 3; }
      else if (m === 'C') { pts.push([s[i + 4], s[i + 5]]); i += 6; } else { pts.push([s[i], s[i + 1]]); i += 2; }
    }
    return pts.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  };
  let outlineMil = [];
  for (const p of (await eda.pcb_PrimitivePolyline.getAll()) || []) {
    if (g(p, 'Layer') !== 11) continue;
    try { const s = p.getState_Polygon().getSource(); for (const one of (Array.isArray(s[0]) ? s : [s])) { const r = ring(one); if (r.length > outlineMil.length) outlineMil = r; } } catch (e) { /* skip */ }
  }
  if (outlineMil.length < 3) return fail('NO_OUTLINE', 'no closed board outline polyline on layer 11 (pcb-outline first)');
  const ox = Math.min(...outlineMil.map((p) => p[0])); const oy = Math.min(...outlineMil.map((p) => p[1]));
  const MM = 0.0254;
  const X = (mil) => (mil - ox) * MM; const Y = (mil) => (mil - oy) * MM;
  const outline = outlineMil.map(([x, y]) => [X(x), Y(y)]);
  const boxMm = (b) => [X(b.minX), Y(b.minY), X(b.maxX), Y(b.maxY)];
  const r3 = (n) => Math.round(n * 1000) / 1000 + 0;

  // ---- pads (copper extents, mil -> mm), vias, holes
  const padExt = (p) => {
    const shape = g(p, 'Pad'); const x = g(p, 'X'); const y = g(p, 'Y'); const rot = Number(g(p, 'Rotation')) || 0;
    if (Array.isArray(shape) && shape[0] === 'POLYGON' && Array.isArray(shape[1])) {
      const r = ring(shape[1]); if (r.length >= 3) return [Math.min(...r.map((q) => q[0])), Math.min(...r.map((q) => q[1])), Math.max(...r.map((q) => q[0])), Math.max(...r.map((q) => q[1]))];
    }
    if (typeof x !== 'number' || typeof y !== 'number') return null;
    let w = 40; let h = 40;
    if (Array.isArray(shape) && typeof shape[1] === 'number') { w = shape[1]; h = typeof shape[2] === 'number' ? shape[2] : shape[1]; }
    const c = Math.abs(Math.cos(rot * RAD)); const s = Math.abs(Math.sin(rot * RAD));
    const hw = (w * c + h * s) / 2; const hh = (w * s + h * c) / 2;
    return [x - hw, y - hh, x + hw, y + hh];
  };
  const toMm = (b) => [X(b[0]), Y(b[1]), X(b[2]), Y(b[3])];
  const pads = []; const seenPad = new Set(); const parts = [];
  for (const c of (await eda.pcb_PrimitiveComponent.getAll()) || []) {
    const id = g(c, 'PrimitiveId'); const ref = g(c, 'Designator') || id;
    const pb = [Infinity, Infinity, -Infinity, -Infinity];
    for (const p of (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || []) {
      seenPad.add(g(p, 'PrimitiveId'));
      const e = padExt(p); if (!e) continue;
      const b = toMm(e); pads.push({ ref, layer: g(p, 'Layer'), box: b, hole: g(p, 'Layer') === 12 });
      pb[0] = Math.min(pb[0], b[0]); pb[1] = Math.min(pb[1], b[1]); pb[2] = Math.max(pb[2], b[2]); pb[3] = Math.max(pb[3], b[3]);
    }
    let body = null;
    try { const bb = await eda.pcb_Primitive.getPrimitivesBBox([id]); if (bb && Number.isFinite(bb.minX)) body = boxMm(bb); } catch (e) { /* no bbox */ }
    const padBox = pb[0] === Infinity ? (body || [X(g(c, 'X')), Y(g(c, 'Y')), X(g(c, 'X')), Y(g(c, 'Y'))]) : pb;
    parts.push({ id, ref, layer: g(c, 'Layer'), padBox, body: body || padBox });
  }
  for (const p of (await eda.pcb_PrimitivePad.getAll()) || []) {
    if (seenPad.has(g(p, 'PrimitiveId'))) continue;
    const e = padExt(p); if (e) pads.push({ ref: 'PAD', layer: g(p, 'Layer'), box: toMm(e), hole: Array.isArray(g(p, 'Hole')) });
  }
  const vias = [];
  for (const v of (await eda.pcb_PrimitiveVia.getAll()) || []) {
    const r = (Number(g(v, 'Diameter')) || 24) / 2;
    vias.push({ box: toMm([g(v, 'X') - r, g(v, 'Y') - r, g(v, 'X') + r, g(v, 'Y') + r]) });
  }

  // ---- designator attributes
  const desAttr = async (partId) => ((await eda.pcb_PrimitiveAttribute.getAll(partId)) || []).find((a) => g(a, 'Key') === 'Designator');
  const attrBox = async (aid) => { try { const bb = await eda.pcb_Primitive.getPrimitivesBBox([aid]); return bb && Number.isFinite(bb.minX) ? boxMm(bb) : null; } catch (e) { return null; } };
  const snap = (a) => ({ x: g(a, 'X'), y: g(a, 'Y'), rotation: g(a, 'Rotation'), fontSize: g(a, 'FontSize'), lineWidth: g(a, 'LineWidth'), alignMode: g(a, 'AlignMode'), valueVisible: g(a, 'ValueVisible') });
  for (const p of parts) {
    const a = await desAttr(p.id);
    if (!a) continue;
    p.attrId = g(a, 'PrimitiveId'); p.silkLayer = g(a, 'Layer'); p.orig = snap(a);
    p.labelBox = p.orig.valueVisible ? await attrBox(p.attrId) : null;
  }
  const want = Array.isArray(A.parts) && A.parts.length ? new Set(A.parts) : null;
  const hideSet = new Set(A.hide || []); const keepSet = new Set(A.keep || []);
  for (const r of [...(want || []), ...hideSet, ...keepSet]) if (!parts.some((p) => p.ref === r)) notes.push('no part ' + r + ' on the PCB');

  // ---- geometry helpers (mm)
  const gap = (a, b) => { const dx = Math.max(a[0] - b[2], b[0] - a[2]); const dy = Math.max(a[1] - b[3], b[1] - a[3]); return dx > 0 && dy > 0 ? Math.hypot(dx, dy) : Math.max(dx, dy); };
  const area = (a, b) => Math.max(0, Math.min(a[2], b[2]) - Math.max(a[0], b[0])) * Math.max(0, Math.min(a[3], b[3]) - Math.max(a[1], b[1]));
  const inPoly = (x, y) => { let ins = false; for (let i = 0, j = outline.length - 1; i < outline.length; j = i++) { const [xi, yi] = outline[i]; const [xj, yj] = outline[j]; if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) ins = !ins; } return ins; };
  const segPt = (px, py, ax, ay, bx, by) => { const dx = bx - ax; const dy = by - ay; const l2 = dx * dx + dy * dy; const t = l2 ? Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / l2)) : 0; return Math.hypot(px - ax - t * dx, py - ay - t * dy); };
  // Distance from the box to the outline polygon (negative if any corner is outside).
  const edgeDist = (b) => {
    const cs = [[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]];
    if (!cs.every(([x, y]) => inPoly(x, y))) return -1;
    let d = Infinity;
    for (let i = 0, j = outline.length - 1; i < outline.length; j = i++) {
      const [ax, ay] = outline[j]; const [bx, by] = outline[i];
      if (ax >= b[0] && ax <= b[2] && ay >= b[1] && ay <= b[3]) return -1; // an outline vertex inside the box
      for (const [x, y] of cs) d = Math.min(d, segPt(x, y, ax, ay, bx, by));
      d = Math.min(d, gap(b, [Math.min(ax, bx), Math.min(ay, by), Math.max(ax, bx), Math.max(ay, by)]) < 0 && (ax === bx || ay === by) ? -1 : d);
    }
    return d;
  };
  const copperFor = (silkLayer) => pads.filter((p) => p.layer === 12 || p.hole || p.layer === (silkLayer === 4 ? 2 : 1));
  // Issues of one label box: what it touches. labels = other labels' boxes [{ref, box}].
  // Body (editor bbox = footprint silk + pads): another part's body is off limits; the own body only on its
  // edge band (inside a big connector outline is fine).
  const bodyHit = (b, q, own) => {
    if (area(b, q.body) <= 1e-9) return false;
    if (!own) return true;
    const inner = [q.body[0] + BAND, q.body[1] + BAND, q.body[2] - BAND, q.body[3] - BAND];
    return !(b[0] >= inner[0] && b[1] >= inner[1] && b[2] <= inner[2] && b[3] <= inner[3]);
  };
  const issuesOf = (ref, b, silkLayer, labels) => {
    const out = [];
    const ed = edgeDist(b); if (ed < EDGE - 1e-6) out.push(ed < 0 ? 'outside board' : 'closer than ' + EDGE + ' mm to the board edge');
    for (const p of copperFor(silkLayer)) if (gap(b, p.box) < CL - 1e-6) { out.push('on pad of ' + p.ref); break; }
    for (const v of vias) if (gap(b, v.box) < CL - 1e-6) { out.push('on via'); break; }
    for (const l of labels) if (l.ref !== ref && gap(b, l.box) < CL - 1e-6) { out.push('on label ' + l.ref); break; }
    for (const q of parts) if (q.layer === (silkLayer === 4 ? 2 : 1) && bodyHit(b, q, q.ref === ref)) { out.push((q.ref === ref ? 'on own outline' : 'on body of ') + (q.ref === ref ? '' : q.ref)); break; }
    return out;
  };
  const visibleLabels = () => parts.filter((p) => p.labelBox).map((p) => ({ ref: p.ref, box: p.labelBox, layer: p.silkLayer }));
  const silkReport = () => {
    const ls = visibleLabels(); const list = [];
    for (const l of ls) { const is = issuesOf(l.ref, l.box, l.layer, ls.filter((o) => o.layer === l.layer)); if (is.length) list.push({ ref: l.ref, issues: is }); }
    return { visible: ls.length, issueCount: list.length, issues: list };
  };
  const drcCounts = async () => {
    if (A.drc === false) return undefined;
    try {
      const r = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
      const silkGroups = ((r && r.groups) || []).filter((x) => /silk|丝印/i.test(String(x.name)));
      return { state: r && r.state, total: r && r.totalCount, silkGroups: silkGroups.length ? silkGroups : 'none (no silkscreen rule group in checkDetailed)' };
    } catch (e) { return { state: 'error', error: String(e && e.message || e) }; }
  };

  const silkBefore = silkReport();
  const drcBefore = await drcCounts();

  // ---- which labels to place
  const todo = []; const labels = []; const result = [];
  for (const p of parts) {
    if (!p.attrId) { result.push({ ref: p.ref, status: 'kept', reason: 'no designator attribute' }); continue; }
    const selected = !want || want.has(p.ref);
    if (!selected || keepSet.has(p.ref)) {
      if (p.labelBox) labels.push({ ref: p.ref, box: p.labelBox, layer: p.silkLayer });
      if (selected) result.push({ ref: p.ref, status: 'kept', reason: 'in keep' });
      continue;
    }
    if (mode === 'hide' || hideSet.has(p.ref)) { p.hideReason = mode === 'hide' ? 'mode hide' : 'in hide'; p.final = null; continue; }
    todo.push(p);
  }
  todo.sort((a, b) => area(b.body, b.body) - area(a.body, a.body));

  // ---- measure each label's real extent for every height and rotation it may get (centre alignment).
  // Not scaled from one size: the stroke width is fixed, and the box centre moves with rotation (seen live).
  const LWmil = LW / MM;
  const HEIGHTS = H1 > 0 && H1 < H0 ? [H0, H1] : [H0];
  for (const p of todo) {
    const cx = (p.padBox[0] + p.padBox[2]) / 2; const cy = (p.padBox[1] + p.padBox[3]) / 2;
    p.size = {};
    for (const h of HEIGHTS) for (const rot of [0, 90]) {
      await eda.pcb_PrimitiveAttribute.modify(p.attrId, { x: cx / MM + ox, y: cy / MM + oy, rotation: rot, fontSize: h / MM, lineWidth: LWmil, alignMode: 5, valueVisible: true });
      const b = await attrBox(p.attrId);
      if (!b) { p.final = null; p.hideReason = 'text extent unreadable (getPrimitivesBBox)'; break; }
      p.size[h + '/' + rot] = { w: b[2] - b[0], h: b[3] - b[1], off: [(b[0] + b[2]) / 2 - cx, (b[1] + b[3]) / 2 - cy] };
    }
  }

  // ---- fixed obstacles as a summed-area raster per silk layer (RES mm cells, conservative): a candidate
  // box is free when no blocked cell touches it, in O(1). Blocked: outside the outline or closer than EDGE
  // to it, or within CL of a pad / via of that side. The exact issuesOf check runs on the final boxes.
  const RES = 0.025;
  const bw = Math.max(...outline.map((q) => q[0])); const bh = Math.max(...outline.map((q) => q[1]));
  const NX = Math.ceil(bw / RES); const NY = Math.ceil(bh / RES);
  const rasters = {};
  const rasterFor = (silkLayer) => {
    if (rasters[silkLayer]) return rasters[silkLayer];
    // Exact distance from a cell rectangle to the outline: 0 when a segment crosses the cell.
    const segs = outline.map((q, a) => [outline[(a + outline.length - 1) % outline.length], q]);
    const rectSeg = (r, [[ax, ay], [bx, by]]) => {
      const inR = (x, y) => x >= r[0] && x <= r[2] && y >= r[1] && y <= r[3];
      if (inR(ax, ay) || inR(bx, by)) return 0;
      const cs = [[r[0], r[1]], [r[2], r[1]], [r[2], r[3]], [r[0], r[3]]];
      const side = cs.map(([x, y]) => Math.sign((bx - ax) * (y - ay) - (by - ay) * (x - ax)));
      if (Math.min(...side) < 0 && Math.max(...side) > 0 && !(Math.max(ax, bx) < r[0] || Math.min(ax, bx) > r[2] || Math.max(ay, by) < r[1] || Math.min(ay, by) > r[3])) return 0;
      let d = Math.min(gap(r, [ax, ay, ax, ay]), gap(r, [bx, by, bx, by]));
      for (const [x, y] of cs) d = Math.min(d, segPt(x, y, ax, ay, bx, by));
      return d;
    };
    const blk = new Uint8Array(NX * NY);
    // Outside: scanline over each row's centre line (even-odd).
    for (let j = 0; j < NY; j++) {
      const y = (j + 0.5) * RES; const xs = [];
      for (const [[ax, ay], [bx, by]] of segs) if ((ay > y) !== (by > y)) xs.push(ax + (y - ay) * (bx - ax) / (by - ay));
      xs.sort((u, v) => u - v);
      let k = 0; let inside = false;
      for (let i = 0; i < NX; i++) { const x = (i + 0.5) * RES; while (k < xs.length && xs[k] <= x) { inside = !inside; k++; } if (!inside) blk[j * NX + i] = 1; }
    }
    // Too close to the outline: only the cells within EDGE of each segment's box.
    for (const sg of segs) {
      const [[ax, ay], [bx, by]] = sg;
      const i0 = Math.max(0, Math.floor((Math.min(ax, bx) - EDGE) / RES)); const i1 = Math.min(NX, Math.ceil((Math.max(ax, bx) + EDGE) / RES));
      const j0 = Math.max(0, Math.floor((Math.min(ay, by) - EDGE) / RES)); const j1 = Math.min(NY, Math.ceil((Math.max(ay, by) + EDGE) / RES));
      for (let j = j0; j < j1; j++) for (let i = i0; i < i1; i++) if (!blk[j * NX + i] && rectSeg([i * RES, j * RES, (i + 1) * RES, (j + 1) * RES], sg) < EDGE - 1e-6) blk[j * NX + i] = 1;
    }
    for (const o of copperFor(silkLayer).concat(vias)) {
      const i0 = Math.max(0, Math.floor((o.box[0] - CL) / RES)); const i1 = Math.min(NX, Math.ceil((o.box[2] + CL) / RES));
      const j0 = Math.max(0, Math.floor((o.box[1] - CL) / RES)); const j1 = Math.min(NY, Math.ceil((o.box[3] + CL) / RES));
      for (let j = j0; j < j1; j++) for (let i = i0; i < i1; i++) blk[j * NX + i] = 1;
    }
    const sat = new Float64Array((NX + 1) * (NY + 1));
    for (let j = 0; j < NY; j++) { let row = 0; for (let i = 0; i < NX; i++) { row += blk[j * NX + i]; sat[(j + 1) * (NX + 1) + i + 1] = sat[j * (NX + 1) + i + 1] + row; } }
    return (rasters[silkLayer] = sat);
  };
  const freeBox = (sat, b) => {
    const i0 = Math.floor(b[0] / RES + 1e-9); const i1 = Math.ceil(b[2] / RES - 1e-9); const j0 = Math.floor(b[1] / RES + 1e-9); const j1 = Math.ceil(b[3] / RES - 1e-9);
    if (i0 < 0 || j0 < 0 || i1 > NX || j1 > NY) return false;
    const W1 = NX + 1;
    return sat[j1 * W1 + i1] - sat[j0 * W1 + i1] - sat[j1 * W1 + i0] + sat[j0 * W1 + i0] === 0;
  };

  // ---- plan, biggest parts first
  const W_BODY_OWN = 0.5; const W_ROT = 0.35; const W_DIST = 1; const RING_BONUS = 0.15;
  // W_NEAR: a spot right beside a part whose label is still to come may be that label's only spot.
  const W_NEAR = 0.5; const NEAR = 0.4;
  const pick = (p, h) => {
    const vertical = (p.padBox[3] - p.padBox[1]) > (p.padBox[2] - p.padBox[0]) * 1.15;
    const others = parts.filter((q) => q !== p && q.layer === p.layer);
    const placed = labels.filter((l) => l.layer === p.silkLayer);
    const waiting = todo.filter((q) => q !== p && !q.final && q.final !== null && q.silkLayer === p.silkLayer);
    const sat = rasterFor(p.silkLayer);
    let best = null;
    const tryAt = (cx, cy, rot, ring) => {
      const sz = p.size[h + '/' + rot]; const w = sz.w; const ht = sz.h;
      const b = [cx - w / 2, cy - ht / 2, cx + w / 2, cy + ht / 2];
      if (!freeBox(sat, b) || placed.some((l) => gap(b, l.box) < CL - 1e-6)) return;
      const dist = Math.max(0, gap(b, p.padBox)); if (dist > MAXD) return;
      if (bodyHit(b, p, true) || others.some((q) => bodyHit(b, q, false))) return;
      let s = W_DIST * dist + (rot === (vertical ? 90 : 0) ? 0 : W_ROT) - (ring ? RING_BONUS : 0);
      s += W_BODY_OWN * area(b, p.body);
      for (const q of waiting) if (gap(b, q.padBox) < NEAR) s += W_NEAR;
      if (!best || s < best.score - 1e-9) best = { x: cx, y: cy, rot, box: b, score: s, h };
    };
    for (const rot of [0, 90]) {
      const sz = p.size[h + '/' + rot]; const w = sz.w; const ht = sz.h; const d = CL + 0.05;
      for (const a of [p.padBox, p.body]) {
        const cx = (a[0] + a[2]) / 2; const cy = (a[1] + a[3]) / 2;
        for (const x of [cx, a[0] + w / 2, a[2] - w / 2]) { tryAt(x, a[3] + d + ht / 2, rot, true); tryAt(x, a[1] - d - ht / 2, rot, true); }
        for (const y of [cy, a[1] + ht / 2, a[3] - ht / 2]) { tryAt(a[0] - d - w / 2, y, rot, true); tryAt(a[2] + d + w / 2, y, rot, true); }
        for (const sx of [-1, 1]) for (const sy of [-1, 1]) tryAt(sx < 0 ? a[0] - d - w / 2 : a[2] + d + w / 2, sy < 0 ? a[1] - d - ht / 2 : a[3] + d + ht / 2, rot, true);
      }
      // Every cell-aligned spot near the part (5 mm around the pad box): box lower-left corner on the raster
      // grid, so a slot one cell wider than the text is always found (a 0.1 mm grid missed a 0.845 mm slot).
      const R = 5;
      const i0 = Math.max(0, Math.floor((p.padBox[0] - R) / RES)); const i1 = Math.min(NX, Math.ceil((p.padBox[2] + R) / RES));
      const j0 = Math.max(0, Math.floor((p.padBox[1] - R) / RES)); const j1 = Math.min(NY, Math.ceil((p.padBox[3] + R) / RES));
      for (let i = i0; i <= i1; i++) for (let j = j0; j <= j1; j++) tryAt(i * RES + w / 2, j * RES + ht / 2, rot, false);
    }
    return best;
  };
  for (const p of todo) {
    if (p.final === null) continue;
    let b = pick(p, H0); p.status = 'placed';
    if (!b && H1 > 0 && H1 < H0) { b = pick(p, H1); p.status = 'shrunk'; p.reason = 'no free spot at ' + H0 + ' mm'; }
    if (!b) { p.final = null; p.hideReason = 'no free spot at ' + H0 + (H1 > 0 && H1 < H0 ? ' or ' + H1 : '') + ' mm (still in BOM / assembly drawing)'; continue; }
    p.final = b; labels.push({ ref: p.ref, box: b.box, layer: p.silkLayer });
  }

  // ---- apply: modify, read the real box back, correct the centre once
  for (const p of todo.concat(parts.filter((q) => q.hideReason && !todo.includes(q)))) {
    if (!p.attrId) continue;
    if (!p.final) {
      if (!A.dryRun) await eda.pcb_PrimitiveAttribute.modify(p.attrId, { valueVisible: false });
      p.labelBox = null; result.push({ ref: p.ref, status: 'hidden', reason: p.hideReason });
      continue;
    }
    const f = p.final; const F = f.h / MM;
    const off = p.size[f.h + '/' + f.rot].off;
    let tx = f.x - off[0]; let ty = f.y - off[1];
    await eda.pcb_PrimitiveAttribute.modify(p.attrId, { x: tx / MM + ox, y: ty / MM + oy, rotation: f.rot, fontSize: F, lineWidth: LWmil, alignMode: 5, valueVisible: true });
    let real = await attrBox(p.attrId);
    for (let n = 0; real && n < 3; n++) { // nudge until the real box centre is on the plan (within 0.01 mm)
      const dx = f.x - (real[0] + real[2]) / 2; const dy = f.y - (real[1] + real[3]) / 2;
      if (Math.hypot(dx, dy) <= 0.01) break;
      tx += dx; ty += dy; await eda.pcb_PrimitiveAttribute.modify(p.attrId, { x: tx / MM + ox, y: ty / MM + oy }); real = await attrBox(p.attrId);
    }
    p.labelBox = real || f.box;
    result.push({ ref: p.ref, x: r3(f.x), y: r3(f.y), rot: f.rot, height: f.h, status: p.status, reason: p.reason, boxMm: p.labelBox.map(r3) });
  }

  const silkAfter = silkReport();
  // Dry run: put every touched label back.
  if (A.dryRun) {
    for (const p of todo.concat(parts.filter((q) => q.hideReason))) if (p.attrId && p.orig) await eda.pcb_PrimitiveAttribute.modify(p.attrId, p.orig);
  }
  const drcAfter = A.dryRun ? undefined : await drcCounts();
  result.sort((a, b) => String(a.ref).localeCompare(String(b.ref), undefined, { numeric: true }));
  const ok = silkAfter.issueCount === 0;
  return {
    ok, dryRun: !!A.dryRun, heightMm: H0, shrinkHeightMm: H1, clearanceMm: CL, edgeMm: EDGE, labels: result,
    counts: { placed: result.filter((r) => r.status === 'placed').length, shrunk: result.filter((r) => r.status === 'shrunk').length, hidden: result.filter((r) => r.status === 'hidden').length, kept: result.filter((r) => r.status === 'kept').length },
    silk: { before: silkBefore, after: silkAfter }, drc: A.drc === false ? undefined : { before: drcBefore, after: drcAfter },
    notes: notes.length ? notes : undefined,
    error: ok ? undefined : { code: 'SILK_ISSUES', message: silkAfter.issueCount + ' visible labels still touch pads, vias, other labels or the board edge (kept labels included)' },
  };
});
