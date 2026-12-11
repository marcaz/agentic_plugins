// Read-only "tightness" score of the routed board, to compare one routing run with another.
// Per net and in total: routed length vs an octile-MST reference over the pad centres (ratio), vias,
// segments, bends, 90-degree and acute corners, off-angle segments, parallel runs, minimum width, and the
// track length left on the skipped (pour) nets. Verified on 4.1.128: coordinates and getNetLength are mil.
// A metric, not a gate: ok is true unless the API fails. Higher score (0-100) is better.
// args: { pcbName?: string, nets?: ["NET1", ...] (default: every net with track copper or vias),
//         skipNets?: ["GND"] (nets carried by a pour; default ["GND"]), detail?: boolean (per-net table) }
// Notes: the reference is a spanning tree, not a Steiner tree, and pour copper is not measured, so a
// ratio below 1 is possible. The parallel-run gap is measured centre line to centre line.

// Score = 100 * completion * (1 - sum(weight * penalty)); each penalty is value / full, clamped to 0..1.
const SCORE = {
  weights: { detour: 0.35, vias: 0.20, corners: 0.15, bends: 0.10, offAngle: 0.05, parallel: 0.05, pourTracks: 0.10 }, // sum 1.0
  full: {
    detour: 1.0,        // (total length / total reference) - 1; ratio 2.0 gives the full penalty
    vias: 2,            // vias per connection (a net with n pads has n-1 connections)
    corners: 0.25,      // (90-degree corners + acuteFactor * acute corners) per segment
    bends: 6,           // bends per connection
    offAngle: 0.25,     // off-angle length / total length
    parallel: 0.5,      // parallel-run length / total length
    pourTracks: 0.5,    // track length of the skipped (pour) nets / all track length: ground drawn as tracks instead of pour
  },
  acuteFactor: 2,       // one acute corner counts as two 90-degree corners
  // completion = 1 - unrouted ratlines / all connections on the board (1 when ratlines are unavailable)
};
const OPT = {
  angleTolDeg: 1,       // tolerance for "straight", "90 degrees", "multiple of 45", "parallel"
  snapMil: 0.05,        // endpoints closer than this are the same node
  tinyMil: 3,           // segments shorter than this are pad-entry jogs of the router (grid point to pad centre,
                        // seen at about 1.2 mil on 4.1.128): their two ends count as one node, no bend, no off-angle
  parallelGapFactor: 3, // parallel when the centre lines are closer than this times the wider width
  minOverlapMil: 1,     // shorter overlaps are ignored
};

// ===== geometry (pure JS, no editor API; units are whatever the inputs use, mil here) =====
const GEO = (() => {
  const RAD = Math.PI / 180;
  // Shortest path length when only 0/45/90-degree moves are allowed.
  function octile(a, b) {
    const dx = Math.abs(a[0] - b[0]); const dy = Math.abs(a[1] - b[1]);
    return Math.max(dx, dy) + (Math.SQRT2 - 1) * Math.min(dx, dy);
  }
  function uniquePoints(pts, snap) {
    const seen = new Set(); const out = [];
    for (const p of pts) {
      const k = Math.round(p[0] / snap) + ',' + Math.round(p[1] / snap);
      if (!seen.has(k)) { seen.add(k); out.push(p); }
    }
    return out;
  }
  // Minimum spanning tree length (Prim, O(n^2)).
  function mstLength(pts, dist) {
    const n = pts.length; if (n < 2) return 0;
    const d = dist || octile;
    const best = new Array(n).fill(Infinity); const used = new Array(n).fill(false);
    best[0] = 0; let total = 0;
    for (let k = 0; k < n; k++) {
      let u = -1;
      for (let i = 0; i < n; i++) if (!used[i] && (u < 0 || best[i] < best[u])) u = i;
      used[u] = true; total += best[u];
      for (let i = 0; i < n; i++) if (!used[i]) { const w = d(pts[u], pts[i]); if (w < best[i]) best[i] = w; }
    }
    return total;
  }
  const segLength = (s) => Math.hypot(s.x2 - s.x1, s.y2 - s.y1);
  // Arc given by its two ends and the swept angle in degrees (sign = direction, not needed for length).
  function arcLength(x1, y1, x2, y2, angleDeg) {
    const chord = Math.hypot(x2 - x1, y2 - y1);
    const a = Math.abs(angleDeg) * RAD;
    if (!(a > 1e-9)) return chord;
    const s = Math.sin(a / 2);
    if (Math.abs(s) < 1e-9) return chord; // 360 degrees cannot be expressed by two points
    return (chord / (2 * s)) * a;
  }
  // Length of straight segments with collinear overlaps on one layer counted once. The router leaves a kept
  // fan-out stub in place and draws its own track over it (seen on 4.1.128), which would double the length.
  function mergedLength(segs, snap) {
    const groups = new Map(); let total = 0;
    for (const s of segs) {
      const len = segLength(s); if (!(len > 0)) continue;
      let ux = (s.x2 - s.x1) / len; let uy = (s.y2 - s.y1) / len;
      if (ux < -1e-9 || (Math.abs(ux) <= 1e-9 && uy < 0)) { ux = -ux; uy = -uy; }
      const off = s.x1 * uy - s.y1 * ux;
      const k = s.layer + '|' + Math.round(Math.atan2(uy, ux) / RAD * 2) + '|' + Math.round(off / snap);
      const t1 = s.x1 * ux + s.y1 * uy; const t2 = s.x2 * ux + s.y2 * uy;
      let g = groups.get(k); if (!g) { g = []; groups.set(k, g); }
      g.push([Math.min(t1, t2), Math.max(t1, t2)]);
    }
    for (const g of groups.values()) {
      g.sort((a, b) => a[0] - b[0]);
      let [lo, hi] = g[0];
      for (let i = 1; i < g.length; i++) { if (g[i][0] <= hi) hi = Math.max(hi, g[i][1]); else { total += hi - lo; [lo, hi] = g[i]; } }
      total += hi - lo;
    }
    return total;
  }
  // Deviation in degrees of a segment's direction from the nearest multiple of 45.
  function offAngleDeg(s) {
    const a = Math.atan2(s.y2 - s.y1, s.x2 - s.x1) / RAD;
    const m = ((a % 45) + 45) % 45;
    return Math.min(m, 45 - m);
  }
  // Interior angle (0..180 degrees) between two direction vectors leaving the same point. 180 = straight on.
  function interiorAngle(ax, ay, bx, by) {
    return Math.abs(Math.atan2(ax * by - ay * bx, ax * bx + ay * by)) / RAD;
  }
  // Corners of one net. segs: [{layer, x1, y1, x2, y2, arc?}]. Segments meet where their ends coincide
  // on the same layer. A node with two straight ends is a bend when the direction changes; a node with
  // three or more ends is a junction (only its acute pairs are counted). Each arc counts as one bend.
  function cornerStats(segs, opt) {
    const tol = opt.angleTolDeg; const snap = opt.snapMil;
    const tiny = opt.tinyMil || 0;
    const nodes = new Map();
    const out = { bends: 0, corners90: 0, acute: 0, junctions: 0 };
    const key = (layer, x, y) => layer + '|' + Math.round(x / snap) + '|' + Math.round(y / snap);
    // Tiny straight segments join their two end nodes into one (union-find over node keys).
    const parent = new Map();
    const find = (k) => { let r = k; while (parent.has(r)) r = parent.get(r); return r; };
    const isTiny = (s) => !s.arc && Math.hypot(s.x2 - s.x1, s.y2 - s.y1) < tiny;
    for (const s of segs) if (isTiny(s)) { const a = find(key(s.layer, s.x1, s.y1)); const b = find(key(s.layer, s.x2, s.y2)); if (a !== b) parent.set(a, b); }
    const add = (layer, x, y, dx, dy, arc) => {
      const k = find(key(layer, x, y));
      let n = nodes.get(k); if (!n) { n = []; nodes.set(k, n); }
      n.push({ dx, dy, arc });
    };
    for (const s of segs) {
      if (s.arc) out.bends++;
      const dx = s.x2 - s.x1; const dy = s.y2 - s.y1;
      if ((dx === 0 && dy === 0) || isTiny(s)) continue;
      add(s.layer, s.x1, s.y1, dx, dy, !!s.arc);
      add(s.layer, s.x2, s.y2, -dx, -dy, !!s.arc);
    }
    for (const ends of nodes.values()) {
      if (ends.length < 2) continue;
      if (ends.length > 2) out.junctions++;
      for (let i = 0; i < ends.length; i++) for (let j = i + 1; j < ends.length; j++) {
        const a = ends[i]; const b = ends[j];
        if (a.arc || b.arc) continue; // the chord is not the tangent: no angle for arc ends
        const ang = interiorAngle(a.dx, a.dy, b.dx, b.dy);
        if (ang <= tol) continue; // same direction: one track drawn over another, not a corner
        if (ends.length === 2) {
          if (ang >= 180 - tol) continue;
          out.bends++;
          if (Math.abs(ang - 90) <= tol) out.corners90++;
          else if (ang < 90 - tol) out.acute++;
        } else if (ang < 90 - tol) out.acute++;
      }
    }
    return out;
  }
  // Parallel runs between different nets on one layer. segs: [{net, layer, x1, y1, x2, y2, w}] (straight only).
  // Returns the total overlap length, the overlap per net and the pair count.
  function parallelRuns(segs, opt) {
    const sinTol = Math.sin(opt.angleTolDeg * RAD);
    const byLayer = new Map();
    for (const s of segs) {
      const len = segLength(s); if (!(len > 0)) continue;
      const e = {
        s, len, ux: (s.x2 - s.x1) / len, uy: (s.y2 - s.y1) / len,
        minX: Math.min(s.x1, s.x2), maxX: Math.max(s.x1, s.x2), minY: Math.min(s.y1, s.y2), maxY: Math.max(s.y1, s.y2),
      };
      let l = byLayer.get(s.layer); if (!l) { l = []; byLayer.set(s.layer, l); }
      l.push(e);
    }
    const byNet = {}; let total = 0; let pairs = 0; const list = [];
    for (const l of byLayer.values()) {
      l.sort((p, q) => p.minX - q.minX);
      for (let i = 0; i < l.length; i++) {
        const a = l[i];
        for (let j = i + 1; j < l.length; j++) {
          const b = l[j];
          const reach = opt.parallelGapFactor * Math.max(a.s.w || 0, b.s.w || 0);
          if (b.minX - a.maxX >= reach) { if (b.minX - a.maxX >= opt.maxReach) break; continue; }
          if (a.s.net === b.s.net) continue;
          if (b.minY - a.maxY >= reach || a.minY - b.maxY >= reach) continue;
          if (Math.abs(a.ux * b.uy - a.uy * b.ux) > sinTol) continue;
          const mx = (b.s.x1 + b.s.x2) / 2 - a.s.x1; const my = (b.s.y1 + b.s.y2) / 2 - a.s.y1;
          const gap = Math.abs(mx * a.uy - my * a.ux);
          if (gap >= reach) continue;
          const t1 = (b.s.x1 - a.s.x1) * a.ux + (b.s.y1 - a.s.y1) * a.uy;
          const t2 = (b.s.x2 - a.s.x1) * a.ux + (b.s.y2 - a.s.y1) * a.uy;
          const ov = Math.min(Math.max(t1, t2), a.len) - Math.max(Math.min(t1, t2), 0);
          if (!(ov > opt.minOverlapMil)) continue;
          total += ov; pairs++;
          byNet[a.s.net] = (byNet[a.s.net] || 0) + ov;
          byNet[b.s.net] = (byNet[b.s.net] || 0) + ov;
          list.push({ a: a.s.net, b: b.s.net, layer: a.s.layer, overlap: ov, gap });
        }
      }
    }
    return { total, pairs, byNet, list };
  }
  const clamp01 = (v) => (v > 0 ? (v < 1 ? v : 1) : 0);
  // t: { length, bound (both over the nets that have a reference), lengthAll (all scored copper), vias, segments,
  //      bends, corners90, acute, offAngleLength, parallelLength, connections, completion }
  function scoreOf(t, S) {
    const per = (v, n) => (n > 0 ? v / n : 0);
    const all = t.lengthAll === undefined ? t.length : t.lengthAll;
    const raw = {
      detour: t.bound > 0 ? t.length / t.bound - 1 : 0,
      vias: per(t.vias, t.connections),
      corners: per(t.corners90 + S.acuteFactor * t.acute, t.segments),
      bends: per(t.bends, t.connections),
      offAngle: per(t.offAngleLength, all),
      parallel: per(t.parallelLength, all),
      pourTracks: per(t.pourTrackLength || 0, all + (t.pourTrackLength || 0)),
    };
    const penalties = {}; let sum = 0;
    for (const k of Object.keys(S.weights)) { penalties[k] = clamp01(raw[k] / S.full[k]); sum += S.weights[k] * penalties[k]; }
    const completion = t.completion === undefined ? 1 : clamp01(t.completion);
    return { score: Math.round(100 * completion * (1 - sum) * 10) / 10, penalties, raw, completion };
  }
  return { octile, uniquePoints, mstLength, segLength, mergedLength, arcLength, offAngleDeg, interiorAngle, cornerStats, parallelRuns, scoreOf };
})();
// ===== end geometry =====

return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const MM = 0.0254;
  const r3 = (v) => Math.round(v * 1000) / 1000;
  const mm = (mil) => r3(mil * MM);
  const isCopper = (l) => l === 1 || l === 2 || (l >= 15 && l <= 44); // top, bottom, inner 1..30
  const skip = new Set(A.skipNets || ['GND']);
  const notes = [];
  const note = (s) => { if (notes.length < 60) notes.push(s); };

  // --- copper: straight tracks, arc tracks, vias (filtered from getAll(); getAllPrimitivesByNet has no getters)
  const segs = []; let netless = 0; let badGetters = 0;
  const rawLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
  for (const p of rawLines) {
    let s;
    try { s = { net: p.getState_Net(), layer: p.getState_Layer(), x1: p.getState_StartX(), y1: p.getState_StartY(), x2: p.getState_EndX(), y2: p.getState_EndY(), w: p.getState_LineWidth() }; }
    catch (e) { badGetters++; continue; }
    if (!isCopper(s.layer)) continue;
    if (![s.x1, s.y1, s.x2, s.y2].every(Number.isFinite)) { badGetters++; continue; }
    if (!s.net) { netless++; continue; }
    s.len = GEO.segLength(s);
    segs.push(s);
  }
  if (rawLines.length && badGetters === rawLines.length) return fail('GETTER_MISSING', 'pcb_PrimitiveLine.getAll() returned ' + rawLines.length + ' objects without usable getState_* getters');
  let rawArcs = [];
  try { rawArcs = (await eda.pcb_PrimitiveArc.getAll()) || []; } catch (e) { note('pcb_PrimitiveArc.getAll failed, arcs not measured: ' + String(e.message || e)); }
  for (const p of rawArcs) {
    try {
      const s = { net: p.getState_Net(), layer: p.getState_Layer(), x1: p.getState_StartX(), y1: p.getState_StartY(), x2: p.getState_EndX(), y2: p.getState_EndY(), w: p.getState_LineWidth(), arc: true };
      if (!isCopper(s.layer)) continue;
      if (!s.net) { netless++; continue; }
      s.len = GEO.arcLength(s.x1, s.y1, s.x2, s.y2, p.getState_ArcAngle());
      if (Number.isFinite(s.len)) segs.push(s);
    } catch (e) { badGetters++; }
  }
  const viaCount = {}; let viaTotalAll = 0;
  for (const v of (await eda.pcb_PrimitiveVia.getAll()) || []) {
    let n; try { n = v.getState_Net(); } catch (e) { badGetters++; continue; }
    viaTotalAll++;
    if (n) viaCount[n] = (viaCount[n] || 0) + 1;
  }

  // --- pads: component pads plus free pads, grouped by net
  const padsByNet = {}; let padTotal = 0;
  const addPad = (p) => {
    try {
      const n = p.getState_Net(); const x = p.getState_X(); const y = p.getState_Y();
      if (!n || !Number.isFinite(x) || !Number.isFinite(y)) return;
      (padsByNet[n] = padsByNet[n] || []).push([x, y]); padTotal++;
    } catch (e) { badGetters++; }
  };
  for (const c of (await eda.pcb_PrimitiveComponent.getAll()) || []) {
    const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())) || [];
    for (const p of pins) addPad(p);
  }
  try { for (const p of (await eda.pcb_PrimitivePad.getAll()) || []) addPad(p); }
  catch (e) { note('pcb_PrimitivePad.getAll failed, free pads not counted: ' + String(e.message || e)); }
  const padPts = {}; let connectionsAll = 0;
  for (const n of Object.keys(padsByNet)) { padPts[n] = GEO.uniquePoints(padsByNet[n], OPT.snapMil); connectionsAll += Math.max(0, padPts[n].length - 1); }

  // --- which nets are scored
  const segsByNet = {};
  for (const s of segs) (segsByNet[s.net] = segsByNet[s.net] || []).push(s);
  const routed = new Set([...Object.keys(segsByNet), ...Object.keys(viaCount)]);
  let names;
  if (Array.isArray(A.nets) && A.nets.length) {
    names = A.nets.filter((n) => !skip.has(n));
    for (const n of names) if (!routed.has(n)) note(n + ': no track copper or vias' + (padPts[n] ? '' : ' and no pads (unknown net name?)'));
  } else {
    names = [...routed].filter((n) => !skip.has(n)).sort();
    for (const n of Object.keys(padPts).sort()) if (!skip.has(n) && !routed.has(n) && padPts[n].length > 1) note(n + ': ' + padPts[n].length + ' pads but no track copper (unrouted or carried by a pour); not scored');
  }
  const scored = new Set(names);

  // --- parallel runs over all non-skipped straight copper; a pair counts when either net is scored
  const straight = segs.filter((s) => !s.arc && !skip.has(s.net));
  let maxW = 0; for (const s of straight) if (s.w > maxW) maxW = s.w;
  const par = GEO.parallelRuns(straight, Object.assign({ maxReach: OPT.parallelGapFactor * maxW }, OPT));
  let parallelTotal = 0; let parallelPairs = 0;
  for (const p of par.list) if (scored.has(p.a) || scored.has(p.b)) { parallelTotal += p.overlap; parallelPairs++; }

  // --- per net
  const perNet = [];
  const T = { length: 0, bound: 0, lengthAll: 0, vias: 0, segments: 0, arcs: 0, bends: 0, corners90: 0, acute: 0, junctions: 0, offAngle: 0, offAngleLength: 0, connections: 0 };
  let minWidthAll = Infinity;
  for (const n of names) {
    const ss = segsByNet[n] || [];
    const pts = padPts[n] || [];
    let len = 0; let rawLen = 0; let off = 0; let offLen = 0; let arcs = 0; let minW = Infinity; const layers = new Set();
    for (const s of ss) {
      rawLen += s.len; if (s.arc) len += s.len; layers.add(s.layer);
      if (Number.isFinite(s.w) && s.w > 0 && s.w < minW) minW = s.w;
      if (s.arc) { arcs++; continue; }
      if (s.len >= OPT.tinyMil && GEO.offAngleDeg(s) > OPT.angleTolDeg) { off++; offLen += s.len; }
    }
    len += GEO.mergedLength(ss.filter((s) => !s.arc), 0.5); // 0.5 mil: same line
    if (rawLen - len > 1) note(n + ': ' + mm(rawLen - len) + ' mm of track lies on top of other track of the same net (counted once)');
    const cs = GEO.cornerStats(ss, OPT);
    const bound = GEO.mstLength(pts, GEO.octile);
    const vias = viaCount[n] || 0;
    const ratio = bound > 0 && len > 0 ? len / bound : null;
    if (!pts.length) note(n + ': copper but no pads found');
    else if (pts.length === 1) note(n + ': single pad, no reference length');
    else if (!ss.length) note(n + ': vias only, no tracks');
    else if (ratio !== null && ratio < 0.98) note(n + ': ratio ' + r3(ratio) + ' below 1 (partly carried by a pour, unrouted, or Steiner routing)');
    T.lengthAll += len; T.vias += vias; T.segments += ss.filter((s) => s.arc || s.len >= OPT.tinyMil).length; T.arcs += arcs;
    T.bends += cs.bends; T.corners90 += cs.corners90; T.acute += cs.acute; T.junctions += cs.junctions;
    T.offAngle += off; T.offAngleLength += offLen; T.connections += Math.max(0, pts.length - 1);
    // A net shorter than its reference (big pads entered at the edge, pour help) must not hide the detours
    // of the other nets in the total: its reference is capped at its own length.
    if (ratio !== null) { T.length += len; T.bound += Math.min(bound, len); }
    if (minW < minWidthAll) minWidthAll = minW;
    perNet.push({
      net: n, pads: pts.length, lengthMm: mm(len), boundMm: mm(bound), ratio: ratio === null ? null : r3(ratio), excessMm: ratio === null ? null : mm(len - bound),
      vias, segments: ss.length, arcs, bends: cs.bends, corners90: cs.corners90, acute: cs.acute, junctions: cs.junctions,
      offAngle: off, offAngleMm: mm(offLen), parallelMm: mm(par.byNet[n] || 0), minWidthMm: minW === Infinity ? null : mm(minW), layers: [...layers].sort((a, b) => a - b),
    });
  }

  // --- track copper of the skipped (pour) nets: with a pour these should have none
  const skippedNets = []; let pourTrackLength = 0;
  for (const n of [...skip].sort()) {
    if (!routed.has(n) && !padPts[n]) continue;
    const ss = segsByNet[n] || []; let len = 0; for (const s of ss) len += s.len;
    pourTrackLength += len;
    skippedNets.push({ net: n, pads: (padPts[n] || []).length, trackMm: mm(len), segments: ss.length, vias: viaCount[n] || 0 });
    if (len > 0) note(n + ': ' + mm(len) + ' mm of track on a skipped (pour) net: let the pour carry it (pcb-route skipNets, pcb-track clear, pcb-pour)');
  }

  // --- completion from the ratlines (read-only API)
  let unrouted = null; let completion;
  try {
    const r = await eda.pcb_Document.getRatlines({ limit: 1 });
    unrouted = r && r.total !== undefined ? r.total : null;
    if (unrouted === null) note('getRatlines gave no total: completion not applied');
    else completion = connectionsAll > 0 ? 1 - Math.min(1, unrouted / connectionsAll) : 1;
  } catch (e) { note('getRatlines unavailable, completion not applied: ' + String(e.message || e)); }

  // --- optional cross-check with the editor's own net length (mil on 4.1.128: equals lengthMm / 0.0254)
  if (A.detail) {
    for (const row of perNet) {
      try { row.apiNetLengthRaw = await eda.pcb_Net.getNetLength(row.net); } catch (e) { row.apiNetLengthRaw = 'unavailable'; break; }
    }
  }

  const sc = GEO.scoreOf({
    length: T.length, bound: T.bound, lengthAll: T.lengthAll, vias: T.vias, segments: T.segments, bends: T.bends,
    corners90: T.corners90, acute: T.acute, offAngleLength: T.offAngleLength, parallelLength: parallelTotal,
    connections: T.connections, completion, pourTrackLength,
  }, SCORE);

  const worstNets = perNet.filter((x) => x.ratio !== null).sort((a, b) => b.ratio - a.ratio).slice(0, 5)
    .map((x) => ({ net: x.net, ratio: x.ratio, lengthMm: x.lengthMm, boundMm: x.boundMm, excessMm: x.excessMm, vias: x.vias, bends: x.bends }));
  if (netless) note(netless + ' copper track segments without a net were ignored');
  if (badGetters) note(badGetters + ' primitives could not be read (getter threw or returned no number)');
  const rnd = (o) => { const out = {}; for (const k of Object.keys(o)) out[k] = r3(o[k]); return out; };
  return {
    ok: true,
    pcb: pcb.name,
    score: sc.score,
    scoreBreakdown: { penalties: rnd(sc.penalties), raw: rnd(sc.raw), completion: r3(sc.completion), weights: SCORE.weights, full: SCORE.full },
    totals: {
      nets: perNet.length, pads: padTotal, connections: T.connections,
      lengthMm: mm(T.lengthAll), boundMm: mm(T.bound), ratio: T.bound > 0 ? r3(T.length / T.bound) : null,
      vias: T.vias, segments: T.segments, arcs: T.arcs, bends: T.bends, corners90: T.corners90, acute: T.acute, junctions: T.junctions,
      offAngle: T.offAngle, offAngleMm: mm(T.offAngleLength), parallelMm: mm(parallelTotal), parallelPairs,
      minWidthMm: minWidthAll === Infinity ? null : mm(minWidthAll),
      pourTrackMm: mm(pourTrackLength), unroutedRatlines: unrouted, boardConnections: connectionsAll, viasOnBoard: viaTotalAll,
    },
    worstNets,
    skippedNets,
    nets: A.detail ? perNet : undefined,
    notes,
  };
});
