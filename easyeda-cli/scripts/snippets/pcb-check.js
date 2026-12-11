// PCB gate: full DRC (flattened), unrouted ratlines, outline present. ok only when the DRC state is
// "passed" with 0 violations and nothing is unrouted. An "incomplete" DRC is never a pass.
// padsOnPour: every pad of the pour net (pourNet, default "GND" when a pour of that net exists) must be
// connected. Read from the ratlines of that net (0 = all connected); if ratlines cannot be read, from
// the pour fill polygons under each pad (through-hole pads count on either layer). An unconnected pad
// is an open circuit: ok is false even with allowUnrouted.
// args: { pcbName?: string, maxItems?: number (default 40), allowUnrouted?: boolean,
//         pourNet?: string | false (false = skip padsOnPour), originMm?: [0, 0] (for padsOnPour positions) }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const max = A.maxItems || 40;
  let res;
  try { res = await eda.pcb_Drc.checkDetailed({ includeGroups: true }); }
  catch (e) { return fail(e.code || 'DRC_FAILED', 'checkDetailed threw (INCOMPLETE_RESULT means some rules failed to run; not a pass): ' + String(e.message || e)); }
  let unrouted = null;
  try { const r = await eda.pcb_Document.getRatlines({ limit: 200 }); unrouted = r.total !== undefined ? r.total : (r.items || []).length + (r.hasMore ? '+' : ''); } catch (e) { unrouted = 'unavailable'; }
  const outline = ((await eda.pcb_PrimitivePolyline.getAll()) || []).filter((p) => { try { return p.getState_Layer() === 11; } catch (e) { return false; } }).length;
  const v = (res && res.violations) || [];
  const brief = (x) => ({ rule: x.ruleName, type: x.errorType, at: x.position ? [mil2mm(x.position.x), mil2mm(x.position.y)] : undefined, obj1: x.obj1, obj2: x.obj2, why: x.explanation });
  const drcPass = res && res.state === 'passed' && (res.totalCount || 0) === 0;
  const routePass = A.allowUnrouted || unrouted === 0;
  let padsOnPour;
  try { padsOnPour = await checkPadsOnPour(); }
  catch (e) { padsOnPour = { ok: false, net: A.pourNet || 'GND', error: 'padsOnPour check threw (not a pass): ' + String(e && e.message || e) }; }
  const pourPass = !padsOnPour || padsOnPour.ok;
  const ok = !!(drcPass && routePass && outline > 0 && pourPass);
  return {
    ok,
    state: res && res.state, totalViolations: res && res.totalCount, failedRules: res && res.failedItems,
    groups: res && res.groups, violations: v.slice(0, max).map(brief), unroutedRatlines: unrouted, outlinePolylines: outline,
    padsOnPour: padsOnPour || undefined,
    error: ok ? undefined : { code: 'PCB_CHECK_FAILED', message: 'DRC ' + (res && res.state) + ' with ' + (res && res.totalCount) + ' violations; unrouted ' + unrouted + '; outline polylines ' + outline
      + (padsOnPour && !padsOnPour.ok ? '; ' + padsOnPour.net + ' pads not on the pour: ' + (padsOnPour.error || padsOnPour.unconnectedCount) : '') },
  };

  // ---- padsOnPour ----
  async function checkPadsOnPour() {
    if (A.pourNet === false) return null;
    const net = A.pourNet || 'GND';
    const g = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
    const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
    let pours = [];
    try { pours = ((await eda.pcb_PrimitivePour.getAll(net)) || []).filter((p) => g(p, 'Net') === net); } catch (e) { pours = []; }
    if (!A.pourNet && !pours.length) return null; // no pour of the default net: nothing to check
    // Pads of the net: component pads (with designator) and free pads.
    const pads = []; const seen = new Set();
    const add = (p, ref) => {
      const id = g(p, 'PrimitiveId');
      if (seen.has(id) || (g(p, 'Net') || '') !== net) return;
      seen.add(id);
      const shape = g(p, 'Pad'); const sized = Array.isArray(shape) && typeof shape[1] === 'number' && typeof shape[2] === 'number';
      const layer = g(p, 'Layer');
      pads.push({ id, ref, x: g(p, 'X'), y: g(p, 'Y'), layer, through: layer === 12 || !!g(p, 'Hole'), r: sized ? Math.max(shape[1], shape[2]) / 2 : 40 });
    };
    for (const c of (await eda.pcb_PrimitiveComponent.getAll()) || []) {
      const brief = g(c, 'Pads');
      if (Array.isArray(brief) && brief.length && !brief.some((b) => b && b.net === net)) continue;
      const des = g(c, 'Designator') || g(c, 'PrimitiveId');
      for (const p of (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(g(c, 'PrimitiveId'))) || []) add(p, des + '.' + g(p, 'PadNumber'));
    }
    for (const p of (await eda.pcb_PrimitivePad.getAll()) || []) add(p, 'PAD.' + g(p, 'PadNumber'));
    const at = (p) => [mil2mm(p.x - ox), mil2mm(p.y - oy)];
    const base = { net, pours: pours.length, pourLayers: [...new Set(pours.map((p) => g(p, 'Layer')))], pads: pads.length };

    // 1. Ratlines of the net: none left means every pad is connected (by pour, track or via).
    let rat = null;
    try {
      const items = []; let cursor; let complete = false;
      for (let page = 0; page < 25; page++) {
        const r = await eda.pcb_Document.getRatlines(cursor ? { net, limit: 200, cursor } : { net, limit: 200 });
        for (const it of (r && r.items) || []) items.push(it);
        if (!r || !r.hasMore || !r.nextCursor) { complete = true; break; }
        cursor = r.nextCursor;
      }
      rat = { items: items.filter((it) => it.net === undefined || it.net === net), complete };
    } catch (e) { rat = null; }
    if (rat) {
      const byId = {}; for (const p of pads) byId[p.id] = p;
      const open = {}; const other = [];
      const end = (id, pt) => {
        let p = byId[id];
        if (!p && pt) p = pads.find((q) => Math.hypot(q.x - pt.x, q.y - pt.y) <= q.r + 1);
        if (p) open[p.ref] = p; else if (pt) other.push({ id, atMm: [mil2mm(pt.x - ox), mil2mm(pt.y - oy)] });
      };
      for (const it of rat.items) { end(it.startId, it.start); end(it.endId, it.end); }
      const list = Object.values(open).map((p) => ({ pad: p.ref, atMm: at(p), layer: p.layer }));
      return Object.assign(base, {
        ok: rat.items.length === 0 && rat.complete, method: 'ratlines', ratlines: rat.items.length + (rat.complete ? '' : '+'),
        unconnectedCount: list.length, unconnected: list.slice(0, max), otherOpenEnds: other.length ? other.slice(0, max) : undefined,
        note: rat.items.length ? 'each ratline names one pad of each copper island: more pads of the same island may be open' : undefined,
      });
    }

    // 2. Fallback: is there pour fill of the net under the pad (centre or just outside the pad)?
    const ring = (src) => {
      if (!Array.isArray(src) || !src.length) return [];
      if (src[0] === 'R') { const [, x, y, w, h] = src; return [[x, y], [x + w, y], [x + w, y - h], [x, y - h]]; }
      if (src[0] === 'CIRCLE') { const [, cx, cy, r] = src; const o = []; for (let i = 0; i < 24; i++) o.push([cx + r * Math.cos(i * Math.PI / 12), cy + r * Math.sin(i * Math.PI / 12)]); return o; }
      const pts = []; let mode = 'L'; let i = 0;
      while (i < src.length) {
        if (typeof src[i] === 'string') { mode = src[i]; i++; continue; }
        if (mode === 'ARC' || mode === 'CARC') { pts.push([src[i + 1], src[i + 2]]); i += 3; }
        else if (mode === 'C') { pts.push([src[i + 4], src[i + 5]]); i += 6; }
        else { pts.push([src[i], src[i + 1]]); i += 2; }
      }
      return pts.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
    };
    const inRing = (pts, x, y) => {
      let inside = false;
      for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
        const [xi, yi] = pts[i]; const [xj, yj] = pts[j];
        if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
      }
      return inside;
    };
    const bbox = (rs) => { const b = [Infinity, Infinity, -Infinity, -Infinity]; for (const r of rs) for (const [x, y] of r) { b[0] = Math.min(b[0], x); b[1] = Math.min(b[1], y); b[2] = Math.max(b[2], x); b[3] = Math.max(b[3], y); } return b; };
    const pourIds = new Set(pours.map((p) => g(p, 'PrimitiveId')));
    const outlines = [];
    for (const p of pours) { try { const s = p.getState_ComplexPolygon().getSource(); for (const one of (Array.isArray(s[0]) ? s : [s])) outlines.push(ring(one)); } catch (e) { /* no outline */ } }
    const fills = {}; // layer -> rings, raw units
    for (const pd of (await eda.pcb_PrimitivePoured.getAll()) || []) {
      if (!pourIds.has(g(pd, 'PourPrimitiveId'))) continue;
      const layer = g(pd, 'Layer');
      for (const f of g(pd, 'PourFills') || []) {
        if (!f || !f.path || f.fill === false) continue;
        let srcs = [];
        try { srcs = f.path.getSourceStrictComplex(); } catch (e) { try { const s = f.path.getSource(); srcs = Array.isArray(s[0]) ? s : [s]; } catch (e2) { srcs = []; } }
        for (const s of srcs) { const r = ring(s); if (r.length >= 3) (fills[layer] = fills[layer] || []).push(r); }
      }
    }
    const allFill = [].concat(...Object.values(fills));
    if (!allFill.length) return Object.assign(base, { ok: false, method: 'fill-polygon', error: 'ratlines unavailable and the pours of ' + net + ' have no fill (rebuild the pours)', unconnectedCount: pads.length, unconnected: pads.slice(0, max).map((p) => ({ pad: p.ref, atMm: at(p), layer: p.layer })) });
    // Fill units are not documented (10 mil seen before, Y may be mirrored): take the scale and Y sign
    // that put the fill on top of the pour outline.
    let tf = { k: 1, sy: 1 };
    if (outlines.length) {
      const o = bbox(outlines); const f = bbox(allFill); let best = -Infinity;
      for (const k of [1, 10]) for (const sy of [1, -1]) {
        const y1 = Math.min(f[1] * k * sy, f[3] * k * sy); const y2 = Math.max(f[1] * k * sy, f[3] * k * sy);
        const ix = Math.min(o[2], f[2] * k) - Math.max(o[0], f[0] * k); const iy = Math.min(o[3], y2) - Math.max(o[1], y1);
        const union = (Math.max(o[2], f[2] * k) - Math.min(o[0], f[0] * k)) * (Math.max(o[3], y2) - Math.min(o[1], y1));
        const score = ix > 0 && iy > 0 && union > 0 ? ix * iy / union : -1;
        if (score > best) { best = score; tf = { k, sy }; }
      }
    }
    const covered = (layer, x, y) => { let n = 0; for (const r of fills[layer] || []) if (inRing(r, x / tf.k, y * tf.sy / tf.k)) n++; return n % 2 === 1; };
    const onLayer = (p, layer) => [[0, 0], [1, 0], [-1, 0], [0, 1], [0, -1]].some(([dx, dy]) => covered(layer, p.x + dx * (p.r + 3), p.y + dy * (p.r + 3)));
    const fillLayers = Object.keys(fills).map(Number);
    const open = pads.filter((p) => !(p.through ? fillLayers : [p.layer]).some((l) => onLayer(p, l)));
    return Object.assign(base, {
      ok: open.length === 0, method: 'fill-polygon', fillScale: tf.k, fillYSign: tf.sy, fillLayers,
      unconnectedCount: open.length, unconnected: open.slice(0, max).map((p) => ({ pad: p.ref, atMm: at(p), layer: p.layer })),
      note: 'ratlines unavailable: judged from pour fill near the pad, less exact than ratlines',
    });
  }
});
