// Read-only. Geometry dump of the board in mm (board frame: outline bbox lower-left, Y up) for
// `eda.mjs view` and place.mjs. Format: docs/dump-format.md (v1). Run it with --step pcb-dump so that
// `view --latest` finds the evidence. Editor units verified on 4.1.128: mil everywhere, pour fills 10 mil.
// args: { include?: ["outline","parts","pads","tracks","vias","pours","keepouts","ratlines","drc","silk"]
//           (default: all but "pours" (fill polygons), "drc" and "silk" (designator text boxes), which are slower),
//         regionMm?: [x0, y0, x1, y1] and nets?: ["GND", ...] (filter tracks, arcs, vias, pads, ratlines),
//         pcbName?: string }
return guarded(async () => {
  const ALL = ['outline', 'parts', 'pads', 'tracks', 'vias', 'pours', 'keepouts', 'ratlines', 'drc', 'silk'];
  const inc = new Set(Array.isArray(A.include) && A.include.length ? A.include : ALL.filter((k) => k !== 'pours' && k !== 'drc' && k !== 'silk'));
  for (const k of inc) if (!ALL.includes(k)) return fail('PARAM_INVALID', 'include: unknown section "' + k + '" (have: ' + ALL.join(', ') + ')');
  if (A.regionMm && !(Array.isArray(A.regionMm) && A.regionMm.length === 4 && A.regionMm.every(Number.isFinite))) return fail('PARAM_INVALID', 'regionMm must be [x0, y0, x1, y1]');
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const g = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
  const notes = [];
  const RAD = Math.PI / 180;
  const isCopper = (l) => l === 1 || l === 2 || (l >= 15 && l <= 46);

  // Polygon source array -> ring of points in source units. Arcs are tessellated (angle in degrees,
  // counter-clockwise positive in the Y-up frame), rounded rectangles get their corners.
  const arcPts = (x1, y1, ang, x2, y2) => {
    const a = ang * RAD; const cl = Math.hypot(x2 - x1, y2 - y1);
    if (!(Math.abs(a) > 1e-6) || !(cl > 1e-9) || Math.abs(Math.sin(a / 2)) < 1e-9) return [[x2, y2]];
    const d = (cl / 2) / Math.tan(a / 2);
    const cx = (x1 + x2) / 2 - (y2 - y1) / cl * d; const cy = (y1 + y2) / 2 + (x2 - x1) / cl * d;
    const n = Math.max(2, Math.ceil(Math.abs(ang) / 22.5)); const a0 = Math.atan2(y1 - cy, x1 - cx); const r = Math.hypot(x1 - cx, y1 - cy);
    const out = [];
    for (let i = 1; i < n; i++) out.push([cx + r * Math.cos(a0 + a * i / n), cy + r * Math.sin(a0 + a * i / n)]);
    out.push([x2, y2]);
    return out;
  };
  const ring = (s) => {
    if (!Array.isArray(s) || !s.length) return [];
    if (s[0] === 'R') {
      const [, x, y, w, h, rot, rad] = s; const r = Math.max(0, Math.min(rad || 0, w / 2, h / 2));
      let pts;
      if (!(r > 0)) pts = [[x, y - h], [x + w, y - h], [x + w, y], [x, y]];
      else {
        pts = [];
        const corner = (cx, cy, a0) => { for (let i = 0; i <= 4; i++) pts.push([cx + r * Math.cos((a0 + 22.5 * i) * RAD), cy + r * Math.sin((a0 + 22.5 * i) * RAD)]); };
        corner(x + r, y - h + r, 180); corner(x + w - r, y - h + r, 270); corner(x + w - r, y - r, 0); corner(x + r, y - r, 90);
      }
      if (rot) { const c = Math.cos(rot * RAD); const sn = Math.sin(rot * RAD); pts = pts.map(([px, py]) => [x + (px - x) * c - (py - y) * sn, y + (px - x) * sn + (py - y) * c]); notes.push('rotated R polygon: rotation applied about its top-left corner (not verified)'); }
      return pts;
    }
    if (s[0] === 'CIRCLE') { const [, cx, cy, r] = s; const o = []; for (let i = 0; i < 24; i++) o.push([cx + r * Math.cos(i * 15 * RAD), cy + r * Math.sin(i * 15 * RAD)]); return o; }
    const pts = []; let mode = 'L'; let i = 0;
    while (i < s.length) {
      if (typeof s[i] === 'string') { mode = s[i]; i++; continue; }
      if (mode === 'ARC' || mode === 'CARC') {
        const last = pts[pts.length - 1];
        if (last) for (const p of arcPts(last[0], last[1], s[i], s[i + 1], s[i + 2])) pts.push(p); else pts.push([s[i + 1], s[i + 2]]);
        i += 3;
      } else if (mode === 'C') { pts.push([s[i + 4], s[i + 5]]); i += 6; } else { pts.push([s[i], s[i + 1]]); i += 2; }
    }
    const ok = pts.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
    if (ok.length > 1 && Math.hypot(ok[0][0] - ok[ok.length - 1][0], ok[0][1] - ok[ok.length - 1][1]) < 1e-6) ok.pop();
    return ok;
  };
  const rings = (poly, strict) => { // polygon object -> list of rings (source units)
    let s;
    try { s = strict && poly.getSourceStrictComplex ? poly.getSourceStrictComplex() : poly.getSource(); } catch (e) { try { s = poly.getSource(); } catch (e2) { return []; } }
    if (!Array.isArray(s)) return [];
    return (Array.isArray(s[0]) ? s : [s]).map(ring).filter((r) => r.length >= 2);
  };
  const bboxOf = (rs) => { const b = [Infinity, Infinity, -Infinity, -Infinity]; for (const r of rs) for (const [x, y] of r) { b[0] = Math.min(b[0], x); b[1] = Math.min(b[1], y); b[2] = Math.max(b[2], x); b[3] = Math.max(b[3], y); } return b; };

  // ---- board frame: lower-left of the outline bbox (polyline centre line, without its line width)
  const outlineRings = [];
  for (const p of (await eda.pcb_PrimitivePolyline.getAll()) || []) { if (g(p, 'Layer') !== 11) continue; try { for (const r of rings(p.getState_Polygon())) outlineRings.push(r); } catch (e) { /* skip */ } }
  let frame = null;
  if (outlineRings.length) frame = bboxOf(outlineRings);
  else {
    // No closed outline polyline: fall back to loose lines on the outline layer for the frame only.
    const ends = [];
    for (const l of (await eda.pcb_PrimitiveLine.getAll()) || []) if (g(l, 'Layer') === 11) ends.push([g(l, 'StartX'), g(l, 'StartY')], [g(l, 'EndX'), g(l, 'EndY')]);
    if (ends.length) { frame = bboxOf([ends]); notes.push('no outline polyline: frame from ' + ends.length / 2 + ' loose lines on layer 11'); }
    else notes.push('no board outline: frame origin is the editor data origin, board.w/h are null');
  }
  const ox = frame ? frame[0] : 0; const oy = frame ? frame[1] : 0;
  const r3 = (n) => Math.round(n * 1000) / 1000 + 0; // + 0: no negative zero
  const X = (mil) => r3((mil - ox) * 0.0254); const Y = (mil) => r3((mil - oy) * 0.0254); const L = (mil) => r3(mil * 0.0254);
  const pt = (p) => [X(p[0]), Y(p[1])];
  const netSet = Array.isArray(A.nets) && A.nets.length ? new Set(A.nets) : null;
  const reg = A.regionMm ? [Math.min(A.regionMm[0], A.regionMm[2]), Math.min(A.regionMm[1], A.regionMm[3]), Math.max(A.regionMm[0], A.regionMm[2]), Math.max(A.regionMm[1], A.regionMm[3])] : null;
  const netOk = (n) => !netSet || netSet.has(n || '');
  const boxOk = (x0, y0, x1, y1) => !reg || !(Math.max(x0, x1) < reg[0] || Math.min(x0, x1) > reg[2] || Math.max(y0, y1) < reg[1] || Math.min(y0, y1) > reg[3]);
  const normRot = (r) => { let v = Math.round((Number(r) || 0) * 1000) / 1000 % 360; if (v < 0) v += 360; return v === 360 ? 0 : v; };

  const out = {
    ok: true, v: 1, units: 'mm', pcb: pcb.name, originMil: [r3(ox), r3(oy)],
    board: { w: frame ? r3((frame[2] - frame[0]) * 0.0254) : null, h: frame ? r3((frame[3] - frame[1]) * 0.0254) : null },
  };
  if (inc.has('outline')) out.board.outline = outlineRings.length ? outlineRings.slice().sort((a, b) => b.length - a.length)[0].map(pt) : [];
  out.board.holes = [];

  // ---- pads: shape ["RECT"|"OVAL"|"ELLIPSE", w, h, ...] in mil, unrotated; ["POLYGON", [x, y, "L", ...]]
  //      in absolute editor coordinates. Hole: null | ["ROUND", d] | ["SLOT", w, h]. Pad rotation is absolute.
  const padInfo = (p) => {
    const shape = g(p, 'Pad'); const layer = g(p, 'Layer'); const hole = g(p, 'Hole');
    const o = { num: String(g(p, 'PadNumber')), net: g(p, 'Net') || '', x: X(g(p, 'X')), y: Y(g(p, 'Y')), w: 0, h: 0, rot: normRot(g(p, 'Rotation')), hole: 0, layer };
    // Only multi-layer pads are drilled; SMD polygon pads carry a ["ROUND", d] that is not a hole.
    if (layer === 12 && Array.isArray(hole)) o.hole = L(Math.max(Number(hole[1]) || 0, Number(hole[2]) || 0));
    if (Array.isArray(shape) && shape[0] === 'POLYGON' && Array.isArray(shape[1])) {
      const poly = ring(shape[1]).map(pt);
      if (poly.length >= 3) {
        const b = bboxOf([poly]);
        o.shape = 'POLYGON'; o.poly = poly; o.w = r3(b[2] - b[0]); o.h = r3(b[3] - b[1]); o.rot = 0; // poly is already in place
        o.ext = [b[0], b[1], b[2], b[3]];
      }
    } else if (Array.isArray(shape) && typeof shape[1] === 'number') {
      o.shape = String(shape[0]); o.w = L(shape[1]); o.h = L(typeof shape[2] === 'number' ? shape[2] : shape[1]);
    }
    if (!o.ext) {
      if (!(o.w > 0)) { o.w = o.h = 1; o.shape = o.shape || 'UNKNOWN'; notes.push('pad ' + o.num + ': unknown shape ' + JSON.stringify(shape).slice(0, 80) + ', 1 x 1 mm assumed'); }
      const c = Math.abs(Math.cos(o.rot * RAD)); const s = Math.abs(Math.sin(o.rot * RAD));
      const hw = (o.w * c + o.h * s) / 2; const hh = (o.w * s + o.h * c) / 2;
      o.ext = [o.x - hw, o.y - hh, o.x + hw, o.y + hh];
    }
    return o;
  };

  // ---- parts
  const compPadIds = new Set();
  if (inc.has('parts') || inc.has('pads')) {
    out.parts = [];
    for (const c of (await eda.pcb_PrimitiveComponent.getAll()) || []) {
      const id = g(c, 'PrimitiveId'); const fp = g(c, 'Footprint'); const layer = g(c, 'Layer');
      const part = {
        ref: g(c, 'Designator') || id, id, fp: (fp && (fp.name || fp.uuid)) || undefined, lcsc: g(c, 'SupplierId') || undefined,
        x: X(g(c, 'X')), y: Y(g(c, 'Y')), rot: normRot(g(c, 'Rotation')), side: layer === 2 ? 'bottom' : 'top', locked: !!g(c, 'PrimitiveLock'),
      };
      try { const b = await eda.pcb_Primitive.getPrimitivesBBox([id]); if (b && Number.isFinite(b.minX)) part.bbox = [X(b.minX), Y(b.minY), X(b.maxX), Y(b.maxY)]; } catch (e) { /* optional */ }
      const pb = [Infinity, Infinity, -Infinity, -Infinity]; const pads = [];
      for (const p of (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || []) {
        const pid = String(g(p, 'PrimitiveId') || ''); compPadIds.add(pid); compPadIds.add(id + pid);
        const o = padInfo(p);
        pb[0] = Math.min(pb[0], o.ext[0]); pb[1] = Math.min(pb[1], o.ext[1]); pb[2] = Math.max(pb[2], o.ext[2]); pb[3] = Math.max(pb[3], o.ext[3]);
        const keep = netOk(o.net) && boxOk(o.ext[0], o.ext[1], o.ext[2], o.ext[3]);
        delete o.ext;
        if (inc.has('pads') && keep) pads.push(o);
      }
      part.padBox = pb[0] === Infinity ? (part.bbox || [part.x, part.y, part.x, part.y]) : pb.map(r3);
      if (!part.bbox) part.bbox = part.padBox.slice();
      if (inc.has('pads')) part.pads = pads;
      out.parts.push(part);
    }
    out.parts.sort((a, b) => String(a.ref).localeCompare(String(b.ref), undefined, { numeric: true }));
  }

  // ---- free pads: drilled ones are holes (MH* from pcb-outline, or hand-placed)
  for (const p of (await eda.pcb_PrimitivePad.getAll()) || []) {
    const id = String(g(p, 'PrimitiveId') || ''); if (compPadIds.has(id)) continue;
    let parent; try { parent = p.getState_ParentComponentPrimitiveId && p.getState_ParentComponentPrimitiveId(); } catch (e) { parent = undefined; }
    if (parent) continue;
    const hole = g(p, 'Hole'); const num = String(g(p, 'PadNumber') || '');
    if (!Array.isArray(hole) && !/^MH\d+$/.test(num)) continue;
    const shape = g(p, 'Pad');
    const d = Array.isArray(hole) ? Math.max(Number(hole[1]) || 0, Number(hole[2]) || 0) : (Array.isArray(shape) ? Number(shape[1]) || 0 : 0);
    out.board.holes.push({ id, num, x: X(g(p, 'X')), y: Y(g(p, 'Y')), d: L(d) });
  }

  try { out.nets = (await eda.pcb_Net.getAllNetsName()) || []; } catch (e) { out.nets = []; notes.push('getAllNetsName failed: ' + String(e.message || e)); }

  // ---- copper
  if (inc.has('tracks')) {
    out.tracks = []; out.arcs = [];
    for (const l of (await eda.pcb_PrimitiveLine.getAll()) || []) {
      const layer = g(l, 'Layer'); if (!isCopper(layer)) continue;
      const t = { id: g(l, 'PrimitiveId'), net: g(l, 'Net') || '', layer, w: L(g(l, 'LineWidth')), x1: X(g(l, 'StartX')), y1: Y(g(l, 'StartY')), x2: X(g(l, 'EndX')), y2: Y(g(l, 'EndY')) };
      if (netOk(t.net) && boxOk(t.x1, t.y1, t.x2, t.y2)) out.tracks.push(t);
    }
    let arcs = []; try { arcs = (await eda.pcb_PrimitiveArc.getAll()) || []; } catch (e) { notes.push('pcb_PrimitiveArc.getAll failed: ' + String(e.message || e)); }
    for (const l of arcs) {
      const layer = g(l, 'Layer'); if (!isCopper(layer)) continue;
      const t = { id: g(l, 'PrimitiveId'), net: g(l, 'Net') || '', layer, w: L(g(l, 'LineWidth')), x1: X(g(l, 'StartX')), y1: Y(g(l, 'StartY')), x2: X(g(l, 'EndX')), y2: Y(g(l, 'EndY')), angle: g(l, 'ArcAngle') };
      if (netOk(t.net) && boxOk(t.x1, t.y1, t.x2, t.y2)) out.arcs.push(t);
    }
  }
  if (inc.has('vias')) {
    out.vias = [];
    for (const v of (await eda.pcb_PrimitiveVia.getAll()) || []) {
      const o = { id: g(v, 'PrimitiveId'), net: g(v, 'Net') || '', x: X(g(v, 'X')), y: Y(g(v, 'Y')), d: L(g(v, 'Diameter')), hole: L(g(v, 'HoleDiameter')), type: g(v, 'ViaType') || 0 };
      if (netOk(o.net) && boxOk(o.x, o.y, o.x, o.y)) out.vias.push(o);
    }
  }

  // ---- pours: always listed; fill polygons only with include "pours"
  {
    let pours = []; try { pours = (await eda.pcb_PrimitivePour.getAll()) || []; } catch (e) { notes.push('pcb_PrimitivePour.getAll failed: ' + String(e.message || e)); }
    out.pours = [];
    const byId = {}; const outlines = [];
    for (const p of pours) {
      let rs = []; try { rs = rings(p.getState_ComplexPolygon()); } catch (e) { rs = []; }
      for (const r of rs) outlines.push(r);
      const o = { id: g(p, 'PrimitiveId'), name: g(p, 'PourName'), net: g(p, 'Net') || '', layer: g(p, 'Layer'), poly: rs[0] ? rs[0].map(pt) : [] };
      byId[o.id] = o; out.pours.push(o);
    }
    if (inc.has('pours') && pours.length) {
      const raw = []; // {pour, rings (fill units)}
      for (const pd of (await eda.pcb_PrimitivePoured.getAll()) || []) {
        const o = byId[g(pd, 'PourPrimitiveId')]; if (!o) continue;
        for (const f of g(pd, 'PourFills') || []) {
          if (!f || !f.path || f.fill === false) continue; // fill:false entries are thermal spokes (lines)
          for (const r of rings(f.path, true)) if (r.length >= 3) raw.push({ o, r });
        }
      }
      // Fill units: 10 mil seen on 4.1.128. Take the scale (1 or 10) that puts the fill on the pour outline.
      let k = 10;
      if (raw.length && outlines.length) {
        const ob = bboxOf(outlines); const fb = bboxOf(raw.map((x) => x.r)); let best = -Infinity;
        for (const kk of [1, 10]) {
          const ix = Math.min(ob[2], fb[2] * kk) - Math.max(ob[0], fb[0] * kk); const iy = Math.min(ob[3], fb[3] * kk) - Math.max(ob[1], fb[1] * kk);
          const un = (Math.max(ob[2], fb[2] * kk) - Math.min(ob[0], fb[0] * kk)) * (Math.max(ob[3], fb[3] * kk) - Math.min(ob[1], fb[1] * kk));
          const sc = ix > 0 && iy > 0 && un > 0 ? ix * iy / un : -1;
          if (sc > best) { best = sc; k = kk; }
        }
      }
      const r2 = (n) => Math.round(n * 100) / 100;
      for (const o of out.pours) o.fills = [];
      for (const { o, r } of raw) o.fills.push(r.map(([x, y]) => [r2((x * k - ox) * 0.0254), r2((y * k - oy) * 0.0254)]));
      out.fillScaleMil = k;
    }
  }

  // ---- keep-out regions
  if (inc.has('keepouts')) {
    out.keepouts = [];
    let regs = []; try { regs = (await eda.pcb_PrimitiveRegion.getAll()) || []; } catch (e) { notes.push('pcb_PrimitiveRegion.getAll failed: ' + String(e.message || e)); }
    for (const p of regs) {
      let rs = []; try { rs = rings(p.getState_ComplexPolygon()); } catch (e) { rs = []; }
      const rules = g(p, 'RuleType');
      out.keepouts.push({ id: g(p, 'PrimitiveId'), layer: g(p, 'Layer'), rules: Array.isArray(rules) ? rules : (rules === undefined ? [] : [rules]), poly: rs[0] ? rs[0].map(pt) : [] });
    }
  }

  // ---- unrouted connections
  if (inc.has('ratlines')) {
    out.ratlines = [];
    try {
      let cursor; let total;
      for (let page = 0; page < 50; page++) {
        const r = await eda.pcb_Document.getRatlines(cursor ? { limit: 200, cursor } : { limit: 200 });
        if (r && r.total !== undefined) total = r.total;
        for (const it of (r && r.items) || []) {
          if (!it.start || !it.end) continue;
          const o = { net: it.net || '', x1: X(it.start.x), y1: Y(it.start.y), x2: X(it.end.x), y2: Y(it.end.y) };
          if (netOk(o.net) && boxOk(o.x1, o.y1, o.x2, o.y2)) out.ratlines.push(o);
        }
        if (!r || !r.hasMore || !r.nextCursor) break;
        cursor = r.nextCursor;
      }
      out.unrouted = total !== undefined ? total : out.ratlines.length;
    } catch (e) { notes.push('getRatlines failed: ' + String(e.message || e)); out.unrouted = null; }
  }

  // ---- silkscreen designators: text box from getPrimitivesBBox (real extent), hidden ones without box
  if (inc.has('silk')) {
    out.silk = [];
    let attrs = []; try { attrs = (await eda.pcb_PrimitiveAttribute.getAll()) || []; } catch (e) { notes.push('pcb_PrimitiveAttribute.getAll failed: ' + String(e.message || e)); }
    for (const a of attrs) {
      if (g(a, 'Key') !== 'Designator') continue;
      const o = { ref: g(a, 'Value'), parent: g(a, 'ParentPrimitiveId'), layer: g(a, 'Layer'), x: X(g(a, 'X')), y: Y(g(a, 'Y')), rot: normRot(g(a, 'Rotation')), h: L(g(a, 'FontSize')), visible: !!g(a, 'ValueVisible') };
      if (o.visible) { try { const b = await eda.pcb_Primitive.getPrimitivesBBox([g(a, 'PrimitiveId')]); if (b && Number.isFinite(b.minX)) o.box = [X(b.minX), Y(b.minY), X(b.maxX), Y(b.maxY)]; } catch (e) { /* no box */ } }
      out.silk.push(o);
    }
    out.silk.sort((a, b) => String(a.ref).localeCompare(String(b.ref), undefined, { numeric: true }));
  }

  // ---- DRC (flattened); an incomplete run is reported as state "error", never as passed
  if (inc.has('drc')) {
    try {
      const res = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
      out.drc = {
        state: res && res.state, total: res && res.totalCount,
        violations: ((res && res.violations) || []).slice(0, 300).map((v) => ({
          rule: v.ruleName, type: v.errorType, x: v.position ? X(v.position.x) : undefined, y: v.position ? Y(v.position.y) : undefined,
          obj1: v.obj1, obj2: v.obj2, why: v.explanation,
        })),
      };
    } catch (e) { out.drc = { state: 'error', error: String(e && e.message || e), violations: [] }; }
  }

  out.counts = {
    parts: out.parts ? out.parts.length : undefined, pads: out.parts && inc.has('pads') ? out.parts.reduce((n, p) => n + p.pads.length, 0) : undefined,
    tracks: out.tracks ? out.tracks.length : undefined, arcs: out.arcs ? out.arcs.length : undefined, vias: out.vias ? out.vias.length : undefined,
    pours: out.pours.length, keepouts: out.keepouts ? out.keepouts.length : undefined, holes: out.board.holes.length,
  };
  if (reg || netSet) out.filter = { regionMm: reg || undefined, nets: netSet ? [...netSet] : undefined };
  if (notes.length) out.notes = [...new Set(notes)].slice(0, 40);
  return out;
});
