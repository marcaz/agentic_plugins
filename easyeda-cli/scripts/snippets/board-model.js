// Read-only. The whole board as compact arrays in mil, with the live design rules: input for the offline checker,
// the repair router and the blocker finder (scripts/lib). Format: docs/board-model.md.
// args: { pcbName?: string }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const raw = { v: 1, units: 'mil', pcb: pcb.name, uuid: pcb.uuid, notes: [], incomplete: [] };
  raw.layers = (await eda.pcb_Layer.getAllLayers()).filter((l) => isCopper_(l.id) && (l.id <= 2 || l.layerStatus === 1)).map((l) => l.id);
  Object.assign(raw, await boardCopper());
  const seen = new Set();
  const padRow = (p) => [st_(p, 'PrimitiveId'), String(st_(p, 'PadNumber')), st_(p, 'Net') || '', st_(p, 'Layer'), n3_(st_(p, 'X')), n3_(st_(p, 'Y')), n3_(st_(p, 'Rotation')) || 0, st_(p, 'Pad'), st_(p, 'Hole'), ...(st_(p, 'HoleOffsetX') || st_(p, 'HoleOffsetY') || st_(p, 'HoleRotation') ? [[st_(p, 'HoleOffsetX') || 0, st_(p, 'HoleOffsetY') || 0, st_(p, 'HoleRotation') || 0]] : [])];
  let special = 0; const isSpecial = (p) => { const x = st_(p, 'SpecialPad'); if (Array.isArray(x) && x.length) special++; };
  for (const c of raw.comps) { c.pads = ((await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.id)) || []).map((p) => { const r = padRow(p); seen.add(r[0]); isSpecial(p); return r; }); c.fills = []; }
  raw.free = ((await eda.pcb_PrimitivePad.getAll()) || []).filter((p) => !seen.has(st_(p, 'PrimitiveId'))).map(padRow);
  // Copper drawn inside footprints (solder jumpers, antennas) has no getter: findPrimitives gives its net and extent.
  try {
    const byId = Object.fromEntries(raw.comps.map((c) => [c.id, c])); let cursor;
    do { const r = await eda.pcb_Primitive.findPrimitives({ types: ['Fill'], limit: 1000, cursor }); for (const f of r.items || []) if (isCopper_(f.layerId) && f.bbox) { const b = f.bbox; const row = [f.layerId, f.net || '', n3_(b.left), n3_(Math.min(b.top, b.bottom)), n3_(b.right), n3_(Math.max(b.top, b.bottom))]; if (byId[f.componentId]) byId[f.componentId].fills.push(row); else (raw.looseFills = raw.looseFills || []).push(row); } cursor = r.nextCursor; } while (cursor);
  } catch (e) { raw.incomplete.push('copper inside footprints could not be read: ' + String(e && e.message || e)); }
  let arcs = []; try { arcs = ((await eda.pcb_PrimitiveArc.getAll()) || []).filter((l) => isCopper_(st_(l, 'Layer'))); } catch (e) { raw.incomplete.push('arc tracks could not be read'); }
  if (arcs.length) { // arcs become short chords; they are obstacles, never edited
    raw.arcs = arcs.length; const RAD = Math.PI / 180;
    for (const a of arcs) { const [x1, y1, x2, y2] = ['StartX', 'StartY', 'EndX', 'EndY'].map((k) => st_(a, k)); const an = (st_(a, 'ArcAngle') || 0) * RAD; const cl = Math.hypot(x2 - x1, y2 - y1); const pts = [[x1, y1]];
      if (cl > 0.01 && Math.abs(Math.sin(an / 2)) > 1e-6) { const h = (cl / 2) / Math.tan(an / 2); const cx = (x1 + x2) / 2 - (y2 - y1) / cl * h; const cy = (y1 + y2) / 2 + (x2 - x1) / cl * h; const r = Math.hypot(x1 - cx, y1 - cy); const a0 = Math.atan2(y1 - cy, x1 - cx); const n = Math.max(2, Math.ceil(Math.abs(an) / RAD / 10)); for (let i = 1; i < n; i++) pts.push([cx + r * Math.cos(a0 + an * i / n), cy + r * Math.sin(a0 + an * i / n)]); }
      pts.push([x2, y2]); raw.arcLines = raw.arcLines || []; for (let i = 0; i + 1 < pts.length; i++) raw.arcLines.push([st_(a, 'PrimitiveId'), st_(a, 'Net') || '', st_(a, 'Layer'), n3_(st_(a, 'LineWidth')), ...pts[i].map(n3_), ...pts[i + 1].map(n3_)]); }
  }
  if (special) raw.notes.push(special + ' pad(s) have another shape on some layers: the main shape is used for all of them');
  const blind = raw.vias.filter((v) => v[6] === 1).length; if (blind) raw.notes.push(blind + ' blind/buried via(s): their layers cannot be read, so they block all layers and are never edited');
  const srcOf = (p, m) => { try { return p[m]().getSource(); } catch (e) { return null; } };
  const polys = (await eda.pcb_PrimitivePolyline.getAll()) || [];
  raw.outline = polys.filter((p) => st_(p, 'Layer') === 11).map((p) => srcOf(p, 'getState_Polygon')).filter(Boolean);
  // Tracks drawn as polylines: obstacles made of straight pieces (arcs inside them as chords every 15 degrees).
  for (const p of polys) if (isCopper_(st_(p, 'Layer'))) {
    const s = srcOf(p, 'getState_Polygon'); if (!s || typeof s[0] !== 'number') { raw.incomplete.push('a copper polyline could not be read'); continue; }
    const pts = []; let mode = 'L'; let i = 0; while (i < s.length) { if (typeof s[i] === 'string') { mode = s[i++]; continue; } if (mode === 'ARC' || mode === 'CARC') { const [x1, y1] = pts[pts.length - 1]; const x2 = s[i + 1]; const y2 = s[i + 2]; const an = s[i] * Math.PI / 180; const cl = Math.hypot(x2 - x1, y2 - y1); if (cl > 0.01 && Math.abs(Math.sin(an / 2)) > 1e-6) { const h = (cl / 2) / Math.tan(an / 2); const cx = (x1 + x2) / 2 - (y2 - y1) / cl * h; const cy = (y1 + y2) / 2 + (x2 - x1) / cl * h; const r = Math.hypot(x1 - cx, y1 - cy); const a0 = Math.atan2(y1 - cy, x1 - cx); const n = Math.max(2, Math.ceil(Math.abs(s[i]) / 15)); for (let k = 1; k < n; k++) pts.push([cx + r * Math.cos(a0 + an * k / n), cy + r * Math.sin(a0 + an * k / n)]); } pts.push([x2, y2]); i += 3; } else { pts.push([s[i], s[i + 1]]); i += 2; } }
    raw.arcLines = raw.arcLines || []; for (let k = 0; k + 1 < pts.length; k++) raw.arcLines.push([st_(p, 'PrimitiveId'), st_(p, 'Net') || '', st_(p, 'Layer'), n3_(st_(p, 'LineWidth')), ...pts[k].map(n3_), ...pts[k + 1].map(n3_)]);
  }
  // An outline drawn as separate lines and arcs: chain them into rings.
  if (!raw.outline.length) {
    const seg = [...((await eda.pcb_PrimitiveLine.getAll()) || []), ...(raw.incomplete.length ? [] : (await eda.pcb_PrimitiveArc.getAll()) || [])].filter((l) => st_(l, 'Layer') === 11).map((l) => ({ a: [st_(l, 'StartX'), st_(l, 'StartY')], b: [st_(l, 'EndX'), st_(l, 'EndY')], n: st_(l, 'ArcAngle') || 0 })); const eq = (p, q) => Math.hypot(p[0] - q[0], p[1] - q[1]) < 1;
    while (seg.length) { const f = seg.shift(); const src = [...f.a, ...(f.n ? ['ARC', f.n, ...f.b] : ['L', ...f.b])]; let end = f.b; for (;;) { const i = seg.findIndex((s) => eq(s.a, end) || eq(s.b, end)); if (i < 0) break; const s = seg.splice(i, 1)[0]; const fw = eq(s.a, end); end = fw ? s.b : s.a; src.push(...(s.n ? ['ARC', fw ? s.n : -s.n, ...end] : ['L', ...end])); } if (eq(end, f.a)) raw.outline.push(src); }
  }
  if (!raw.outline.length) raw.notes.push('no closed board outline found: the distance to the board edge is NOT checked');
  raw.pours = ((await eda.pcb_PrimitivePour.getAll()) || []).map((p) => [st_(p, 'Net') || '', st_(p, 'Layer')]);
  raw.keepouts = [];
  for (const p of (await eda.pcb_PrimitiveRegion.getAll()) || []) { const s = srcOf(p, 'getState_ComplexPolygon'); if (!s) continue; let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity; const put = (x, y) => { x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y); };
    if (s[0] === 'R') { put(s[1], s[2]); put(s[1] + s[3], s[2] - s[4]); } else if (s[0] === 'CIRCLE') { put(s[1] - s[3], s[2] - s[3]); put(s[1] + s[3], s[2] + s[3]); } else { const n = s.flat(9); let i = 0; let mode = 'L'; while (i < n.length) { if (typeof n[i] === 'string') { mode = n[i++]; continue; } if (mode === 'ARC' || mode === 'CARC') i++; put(n[i], n[i + 1]); i += 2; } }
    const rt = st_(p, 'RuleType'); if (Number.isFinite(x0)) raw.keepouts.push([st_(p, 'Layer'), Array.isArray(rt) ? rt : [rt], ...[x0, y0, x1, y1].map(n3_)]); }
  raw.rules = await eda.pcb_Drc.getCurrentRuleConfiguration();
  try { raw.netRules = await eda.pcb_Drc.getNetRules(); } catch (e) { raw.netRules = []; raw.notes.push('net rules could not be read'); }
  try { raw.rulesName = await eda.pcb_Drc.getCurrentRuleConfigurationName(); } catch (e) { /* optional */ }
  raw.rev = boardRev(raw);
  return { ok: true, ...raw };
});
