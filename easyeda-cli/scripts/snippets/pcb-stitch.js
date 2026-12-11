// Pour-first ground: one stitching via beside every SMD pad of a net (default GND), so the top and
// bottom pours are tied together at each pad. No track is drawn: the pour connects pad and via.
// The via goes just outside the pad edge, away from the part body, on the side with most free space.
// Skipped when it would leave the board (outline inset 0.5 mm), come too close to another pad, via,
// hole or foreign track, or when the pad already has a via of the net beside it (so reruns add nothing).
// Created vias are marked as via type 2 (SUTURE, stitching via; accepted by 4.1.128). `clear: true` removes only
// the SUTURE vias of the net that sit where this snippet puts them: offsetMil outside the edge of an SMD pad of
// the net (1 mil tolerance), so stitching vias placed by hand elsewhere stay. If offsetMil was different in
// the earlier run, pass the old value or the ids; `clear: "all"` removes every SUTURE via of the net.
// With drcGate (default) the DRC runs before and after: a new via named in a new violation is
// removed; if the violation count still rose, everything is rolled back. Pours are rebuilt at the end.
// args: { net?: "GND", layers?: [1, 2] (layers whose SMD pads get a via), offsetMil?: 30 (pad edge to
//         via centre), viaHoleMil?: 12, viaDiameterMil?: 24, maxPerPad?: 1 (0 with clear = remove only),
//         clearanceMil?: 8, edgeInsetMm?: 0.5, clear?: boolean | "all" (remove vias made earlier by this snippet, see above),
//         removeIds?: [via ids to delete first], viaType?: 2 (0 = plain via, then keep the returned ids),
//         drcGate?: true, originMm?: [0, 0] (for the mm positions in the result), pcbName?: string }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const net = A.net || 'GND';
  const nets = await eda.pcb_Net.getAllNetsName();
  if (!nets.includes(net)) return fail('NET_NOT_FOUND', 'net ' + net + ' is not on this PCB (have: ' + nets.join(', ') + ')');
  const padLayers = A.layers || [1, 2];
  const offset = A.offsetMil === undefined ? 30 : A.offsetMil;
  const hole = A.viaHoleMil || 12;
  const dia = A.viaDiameterMil || 24;
  if (!(dia > hole)) return fail('PARAM_INVALID', 'viaDiameterMil must be larger than viaHoleMil');
  const viaR = dia / 2;
  const maxPerPad = A.maxPerPad === undefined ? 1 : A.maxPerPad;
  const clr = A.clearanceMil === undefined ? 8 : A.clearanceMil;
  const edge = mm2mil(A.edgeInsetMm === undefined ? 0.5 : A.edgeInsetMm) + viaR;
  const viaType = A.viaType === undefined ? 2 : A.viaType;
  const drcGate = A.drcGate !== false;
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const g = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
  const isCopper = (l) => l === 1 || l === 2 || (l >= 15 && l <= 44);

  // ---- geometry ----
  // Polygon source array -> ring of points. Arcs and Beziers become chords, rounded rectangle corners
  // become chamfers: both lie inside the true shape, so the board test errs on the safe side.
  function ring(src) {
    if (!Array.isArray(src) || !src.length) return [];
    if (src[0] === 'R') {
      const [, x, y, w, h, rot, rd] = src;
      const r = Math.max(0, Math.min(rd || 0, w / 2, h / 2));
      let pts = r > 0
        ? [[x + r, y], [x + w - r, y], [x + w, y - r], [x + w, y - h + r], [x + w - r, y - h], [x + r, y - h], [x, y - h + r], [x, y - r]]
        : [[x, y], [x + w, y], [x + w, y - h], [x, y - h]];
      if (rot) { const a = rot * Math.PI / 180; const c = Math.cos(a); const s = Math.sin(a); pts = pts.map(([px, py]) => [x + (px - x) * c - (py - y) * s, y + (px - x) * s + (py - y) * c]); }
      return pts;
    }
    if (src[0] === 'CIRCLE') {
      const [, cx, cy, r] = src; const pts = [];
      for (let i = 0; i < 24; i++) pts.push([cx + r * Math.cos(i * Math.PI / 12), cy + r * Math.sin(i * Math.PI / 12)]);
      return pts;
    }
    const pts = []; let mode = 'L'; let i = 0;
    while (i < src.length) {
      const t = src[i];
      if (typeof t === 'string') { mode = t; i++; continue; }
      if (mode === 'ARC' || mode === 'CARC') { pts.push([src[i + 1], src[i + 2]]); i += 3; }   // angle endX endY
      else if (mode === 'C') { pts.push([src[i + 4], src[i + 5]]); i += 6; }                   // c1 c2 end
      else { pts.push([src[i], src[i + 1]]); i += 2; }
    }
    return pts.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  }
  function inRing(pts, x, y) {
    let inside = false;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      const [xi, yi] = pts[i]; const [xj, yj] = pts[j];
      if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }
  function segDist(x, y, x1, y1, x2, y2) {
    const dx = x2 - x1; const dy = y2 - y1; const l2 = dx * dx + dy * dy;
    const t = l2 ? Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / l2)) : 0;
    return Math.hypot(x - x1 - t * dx, y - y1 - t * dy);
  }
  function ringDist(pts, x, y) {
    let d = Infinity;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) d = Math.min(d, segDist(x, y, pts[j][0], pts[j][1], pts[i][0], pts[i][1]));
    return d;
  }
  const area = (pts) => { let a = 0; for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) a += pts[j][0] * pts[i][1] - pts[i][0] * pts[j][1]; return Math.abs(a / 2); };

  // Pad as a rotated rectangle (or circle). Polygon / special pads: size unknown, a 40 mil circle.
  function padGeom(p, ref) {
    const shape = g(p, 'Pad'); const kind = Array.isArray(shape) ? shape[0] : undefined;
    const sized = Array.isArray(shape) && typeof shape[1] === 'number' && typeof shape[2] === 'number';
    const hw = sized ? shape[1] / 2 : 40; const hh = sized ? shape[2] / 2 : 40;
    const rot = (g(p, 'Rotation') || 0) * Math.PI / 180;
    return {
      id: g(p, 'PrimitiveId'), ref, x: g(p, 'X'), y: g(p, 'Y'), layer: g(p, 'Layer'), net: g(p, 'Net') || '',
      hasHole: !!g(p, 'Hole'), sized, hw, hh, cos: Math.cos(rot), sin: Math.sin(rot),
      round: !sized || ((kind === 'ELLIPSE' || kind === 'NGON') && Math.abs(hw - hh) < 0.01),
    };
  }
  function padDist(pd, x, y) { // distance from a point to the pad copper edge (negative inside)
    const dx = x - pd.x; const dy = y - pd.y;
    if (pd.round) return Math.hypot(dx, dy) - Math.max(pd.hw, pd.hh);
    const qx = Math.abs(dx * pd.cos + dy * pd.sin) - pd.hw; const qy = Math.abs(-dx * pd.sin + dy * pd.cos) - pd.hh;
    return Math.hypot(Math.max(qx, 0), Math.max(qy, 0)) + Math.min(Math.max(qx, qy), 0);
  }
  // Half size of the pad along an axis direction.
  const padExtent = (pd, d) => pd.round ? Math.max(pd.hw, pd.hh) : Math.abs(d[0] * pd.cos + d[1] * pd.sin) * pd.hw + Math.abs(-d[0] * pd.sin + d[1] * pd.cos) * pd.hh;

  // ---- board state ----
  const rings = ((await eda.pcb_PrimitivePolyline.getAll()) || []).filter((p) => g(p, 'Layer') === 11)
    .map((p) => { try { return ring(p.getState_Polygon().getSource()); } catch (e) { return []; } }).filter((r) => r.length >= 3)
    .sort((a, b) => area(b) - area(a));
  if (!rings.length) return fail('NO_OUTLINE', 'no closed board outline (polyline on layer 11) found: draw it with pcb-outline first');
  const board = rings[0];

  const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
  const pads = []; const seen = new Set();
  for (const c of comps) {
    const des = g(c, 'Designator') || g(c, 'PrimitiveId');
    const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(g(c, 'PrimitiveId'))) || [];
    const list = pins.map((p) => padGeom(p, des + '.' + g(p, 'PadNumber'))).filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
    const cx = list.reduce((s, p) => s + p.x, 0) / (list.length || 1); const cy = list.reduce((s, p) => s + p.y, 0) / (list.length || 1);
    for (const p of list) { p.cx = cx; p.cy = cy; p.padCount = list.length; pads.push(p); seen.add(p.id); }
  }
  for (const p of (await eda.pcb_PrimitivePad.getAll()) || []) { // free pads (mounting holes, test points)
    const pd = padGeom(p, 'PAD.' + g(p, 'PadNumber'));
    if (seen.has(pd.id) || !Number.isFinite(pd.x)) continue;
    pd.cx = pd.x; pd.cy = pd.y; pd.padCount = 1; pads.push(pd);
  }
  const readVias = async () => ((await eda.pcb_PrimitiveVia.getAll()) || []).map((v) => ({ id: g(v, 'PrimitiveId'), x: g(v, 'X'), y: g(v, 'Y'), d: g(v, 'Diameter') || dia, net: g(v, 'Net') || '', type: g(v, 'ViaType') }));
  const tracks = ((await eda.pcb_PrimitiveLine.getAll()) || []).filter((l) => isCopper(g(l, 'Layer')) && (g(l, 'Net') || '') !== net)
    .map((l) => ({ x1: g(l, 'StartX'), y1: g(l, 'StartY'), x2: g(l, 'EndX'), y2: g(l, 'EndY'), w: g(l, 'LineWidth') || 0 }));

  // ---- DRC before ----
  const drcBrief = (r) => ({ state: r && r.state, total: r && r.totalCount, failedRules: r && r.failedItems });
  const vKey = (x) => [x.ruleName, x.errorType, x.obj1, x.obj2].join('|');
  const runDrc = async () => { try { return await eda.pcb_Drc.checkDetailed({ includeGroups: false }); } catch (e) { return { state: 'error', totalCount: null, violations: [], message: String(e && e.message || e) }; } };
  let before = null;
  if (drcGate) {
    before = await runDrc();
    if (before.state === 'error') return fail('DRC_FAILED', 'checkDetailed threw before any edit, nothing was changed (fix the DRC run or pass drcGate:false): ' + before.message);
  }

  // ---- edit, inside one command group so it is one undo step and can be rolled back ----
  let groupId = null;
  try { const r = await eda.pcb_Document.beginCommandGroup('cli-stitch ' + net); groupId = r && r.groupId; } catch (e) { groupId = null; }
  const created = []; const skipped = []; let cleared = 0; let removedByDrc = []; let marker = null; let vt = viaType;
  const deleteCreated = async () => {
    const live = new Set((await readVias()).map((v) => v.id));
    const ids = created.map((c) => c.id).filter((id) => live.has(id));
    if (ids.length) await eda.pcb_PrimitiveVia.delete(ids);
  };
  const rollback = async () => {
    let done = false;
    if (groupId) { try { done = !!(await eda.pcb_Document.rollbackCommandGroup(groupId)); } catch (e) { done = false; } groupId = null; }
    await deleteCreated(); // leftovers if the group rollback did not take (cleared vias are then not restored)
    return done;
  };
  try {
    let vias = await readVias();
    if (A.clear || (A.removeIds && A.removeIds.length)) {
      const want = new Set(A.removeIds || []);
      const smd = pads.filter((p) => p.net === net && !p.hasHole && p.sized && padLayers.includes(p.layer));
      const mine = (v) => v.net === net && v.type === 2 && (A.clear === 'all' || smd.some((p) => Math.abs(padDist(p, v.x, v.y) - offset) <= 1));
      const ids = vias.filter((v) => want.has(v.id) || (A.clear && mine(v))).map((v) => v.id);
      if (ids.length) { await eda.pcb_PrimitiveVia.delete(ids); cleared = ids.length; vias = vias.filter((v) => !ids.includes(v.id)); }
    }
    const targets = pads.filter((p) => p.net === net && !p.hasHole && padLayers.includes(p.layer));
    const DIRS = [['right', 1, 0], ['left', -1, 0], ['up', 0, 1], ['down', 0, -1]];
    for (const p of maxPerPad > 0 ? targets : []) {
      if (!p.sized) { skipped.push({ pad: p.ref, reason: 'PAD_SHAPE', detail: 'polygon or special pad: size unknown' }); continue; }
      const reach = Math.max(p.hw, p.hh) + offset + viaR;
      let have = vias.filter((v) => v.net === net && Math.hypot(v.x - p.x, v.y - p.y) <= reach).length;
      if (have >= maxPerPad) { skipped.push({ pad: p.ref, reason: 'HAS_VIA', detail: have + ' via(s) of ' + net + ' within ' + mil2mm(reach) + ' mm' }); continue; }
      const ol = Math.hypot(p.x - p.cx, p.y - p.cy);
      if (p.padCount > 1 && ol < 1) { skipped.push({ pad: p.ref, reason: 'CENTER_PAD', detail: 'pad sits at the centre of the part: no side faces away from the body' }); continue; }
      const out = ol >= 1 ? [(p.x - p.cx) / ol, (p.y - p.cy) / ol] : null;
      const why = {};
      const evalDir = ([name, dx, dy]) => {
        const dot = out ? dx * out[0] + dy * out[1] : 0;
        if (dot < -0.3) { why[name] = 'under body'; return null; }
        const x = p.x + dx * (padExtent(p, [dx, dy]) + offset); const y = p.y + dy * (padExtent(p, [dx, dy]) + offset);
        if (!inRing(board, x, y)) { why[name] = 'outside board'; return null; }
        let free = Infinity;
        for (const r of rings) free = Math.min(free, ringDist(r, x, y) - edge);
        if (free < 0) { why[name] = 'board edge'; return null; }
        for (const q of pads) {
          if (q === p) continue;
          const gap = padDist(q, x, y) - viaR - clr;
          if (gap < 0) { why[name] = 'pad ' + q.ref; return null; }
          free = Math.min(free, gap);
        }
        for (const v of vias) {
          const gap = Math.hypot(v.x - x, v.y - y) - viaR - v.d / 2 - clr;
          if (gap < 0) { why[name] = 'via'; return null; }
          free = Math.min(free, gap);
        }
        for (const t of tracks) {
          const gap = segDist(x, y, t.x1, t.y1, t.x2, t.y2) - viaR - t.w / 2 - clr;
          if (gap < 0) { why[name] = 'track'; return null; }
          free = Math.min(free, gap);
        }
        return { name, x, y, score: Math.min(free, 500) + 10 * dot };
      };
      let placed = 0;
      while (have < maxPerPad) {
        const cands = DIRS.filter((d) => !why[d[0]]).map(evalDir).filter(Boolean).sort((a, b) => b.score - a.score);
        if (!cands.length) break;
        const c = cands[0]; why[c.name] = 'used';
        let via = null; let err = null;
        try { via = vt === 0 ? await eda.pcb_PrimitiveVia.create(net, c.x, c.y, hole, dia) : await eda.pcb_PrimitiveVia.create(net, c.x, c.y, hole, dia, vt); } catch (e) { err = e; }
        if (!via && vt !== 0 && !created.length) { // this client may not take the SUTURE type: plain vias from here on, ids only
          try { via = await eda.pcb_PrimitiveVia.create(net, c.x, c.y, hole, dia); if (via) { vt = 0; marker = 'none'; } } catch (e) { err = e; }
        }
        if (!via) { why[c.name] = 'create failed: ' + String(err && err.message || 'returned nothing'); continue; }
        const id = via.getState_PrimitiveId();
        if (marker === null) marker = g(via, 'ViaType') === 2 ? 'viaType=2' : 'none';
        created.push({ id, pad: p.ref, dir: c.name, atMm: [mil2mm(c.x - ox), mil2mm(c.y - oy)] });
        vias.push({ id, x: c.x, y: c.y, d: dia, net, type: vt });
        have++; placed++;
      }
      if (!placed) skipped.push({ pad: p.ref, reason: 'NO_SPACE', detail: why });
    }

    // ---- pours, then the DRC gate on the final copper ----
    let poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
    let after = null; let rolledBack = false; let rollbackWhy = null;
    if (drcGate) {
      after = await runDrc();
      const old = new Set((before.violations || []).map(vKey));
      const mine = new Set(created.map((c) => c.id));
      const bad = new Set();
      for (const x of after.violations || []) if (!old.has(vKey(x))) for (const id of [x.obj1, x.obj2, x.globalIndex]) if (mine.has(id)) bad.add(id);
      if (bad.size) {
        await eda.pcb_PrimitiveVia.delete([...bad]);
        removedByDrc = created.filter((c) => bad.has(c.id));
        for (const c of removedByDrc) { created.splice(created.indexOf(c), 1); skipped.push({ pad: c.pad, reason: 'DRC', detail: 'via ' + c.id + ' at ' + c.atMm.join(', ') + ' mm removed: named in a new violation' }); }
        poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
        after = await runDrc();
      }
      if (after.state === 'error' || after.totalCount > before.totalCount) {
        rollbackWhy = after.state === 'error' ? 'DRC after the edit threw: ' + after.message : 'violations rose from ' + before.totalCount + ' to ' + after.totalCount;
        const byGroup = await rollback(); rolledBack = true;
        poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
        const last = await runDrc();
        return {
          ok: false, net, rolledBack: true, rolledBackByCommandGroup: byGroup, attempted: created.length + removedByDrc.length, skipped,
          drc: { before: drcBrief(before), after: drcBrief(after), afterRollback: drcBrief(last) },
          newViolations: (after.violations || []).filter((x) => !old.has(vKey(x))).slice(0, 20).map((x) => ({ rule: x.ruleName, type: x.errorType, at: x.position ? [mil2mm(x.position.x - ox), mil2mm(x.position.y - oy)] : undefined, obj1: x.obj1, obj2: x.obj2, why: x.explanation })),
          error: { code: 'STITCH_ROLLED_BACK', message: rollbackWhy + '; all stitching vias of this run were removed' },
        };
      }
    }
    if (groupId) { try { await eda.pcb_Document.commitCommandGroup(groupId); } catch (e) { /* edits stay, only the undo grouping is lost */ } groupId = null; }
    const reasons = {};
    for (const s of skipped) reasons[s.reason] = (reasons[s.reason] || 0) + 1;
    return {
      ok: !rolledBack, net, pads: targets.length, created: created.length, createdIds: created.map((c) => c.id), vias: created,
      marker: marker || (created.length ? 'none' : undefined), cleared, removedByDrc: removedByDrc.map((c) => c.id),
      skippedCount: skipped.length, skippedReasons: reasons, skipped,
      drc: drcGate ? { before: drcBrief(before), after: drcBrief(after) } : 'not run (drcGate:false)',
      pouredRegions: (poured || []).length,
    };
  } catch (e) {
    try { await rollback(); } catch (e2) { /* report the first error */ }
    throw e;
  }
});
