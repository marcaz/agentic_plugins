// Multilayer grid router for repairs: A* with 45-degree moves, exact clearances from the board rules, legal vias only.
// It routes one connection at a time around frozen copper; plan.mjs decides the order and what may be ripped up.
import { gap, ptGap, ptSeg, center } from './geom.mjs';
import { clearance, maxClearance } from './rules.mjs';
import { trackItem, viaItem, islands, hasPad } from './board.mjs';
import { pairFault, isHard, edgeGap, keepBoxes } from './check.mjs';

const M = 0.12; // mil added to every clearance: covers the 0.1 mil rounding of pad positions
const DX = [1, 1, 0, -1, -1, -1, 0, 1]; const DY = [0, 1, 1, 1, 0, -1, -1, -1];

class Heap { // min-heap on typed arrays
  constructor(n = 1 << 16) { this.k = new Float32Array(n); this.v = new Int32Array(n); this.n = 0; }
  push(k, v) {
    if (this.n === this.k.length) { const a = new Float32Array(this.n * 2); a.set(this.k); this.k = a; const b = new Int32Array(this.n * 2); b.set(this.v); this.v = b; }
    let i = this.n++; const { k: K, v: V } = this;
    while (i > 0) { const p = (i - 1) >> 1; if (K[p] <= k) break; K[i] = K[p]; V[i] = V[p]; i = p; } K[i] = k; V[i] = v;
  }
  pop() {
    const { k: K, v: V } = this; const top = V[0]; this.top = K[0]; const n = --this.n; const k = K[n]; const v = V[n]; let i = 0;
    for (;;) { let c = 2 * i + 1; if (c >= n) break; if (c + 1 < n && K[c + 1] < K[c]) c++; if (K[c] >= k) break; K[i] = K[c]; V[i] = V[c]; i = c; } K[i] = k; V[i] = v; return top;
  }
}

// ---- masks: 1 = free. Track mask per layer, one via mask.
export function masks(board, items, net, win, { w, via, pitch = 1, noViaInPad = true }) {
  const [x0, y0, x1, y1] = win; const W = Math.floor((x1 - x0) / pitch) + 1; const H = Math.floor((y1 - y0) / pitch) + 1; const P = W * H; const L = board.layers.length; const { rules } = board;
  const T = new Uint8Array(L * P).fill(1); const V = new Uint8Array(P).fill(1);
  const paint = (s, R, arrs) => {
    const ax = Math.max(0, Math.ceil((s.bb[0] - R - x0) / pitch)); const bx = Math.min(W - 1, Math.floor((s.bb[2] + R - x0) / pitch)); const ay = Math.max(0, Math.ceil((s.bb[1] - R - y0) / pitch)); const by = Math.min(H - 1, Math.floor((s.bb[3] + R - y0) / pitch));
    for (let y = ay; y <= by; y++) for (let x = ax; x <= bx; x++) { const i = y * W + x; let need = false; for (const [a, o] of arrs) if (a[o + i]) { need = true; break; } if (need && ptGap(s, x0 + x * pitch, y0 + y * pitch) < R) for (const [a, o] of arrs) a[o + i] = 0; }
  };
  for (const it of items) {
    const b = it.s.bb; const reach = maxClearance(rules) + via.d; if (b[2] < x0 - reach || b[0] > x1 + reach || b[3] < y0 - reach || b[1] > y1 + reach) continue;
    const own = it.net && it.net === net;
    if (!own) {
      const lay = it.layers.map((l) => board.layers.indexOf(l)).filter((i) => i >= 0);
      paint(it.s, clearance(rules, 'track', it.kind) + w / 2 + M, lay.map((i) => [T, i * P]));
      paint(it.s, Math.max(clearance(rules, 'via', it.kind) + via.d / 2, clearance(rules, 'hole', it.kind) + via.h / 2) + M, [[V, 0]]);
      if (it.hole) { const R = clearance(rules, 'hole', 'track') + w / 2 + M; paint(it.hole, R, board.layers.map((_, i) => [T, i * P])); }
    } else if (noViaInPad && it.kind === 'pad') { const area = (b[2] - b[0]) * (b[3] - b[1]); if (area < 9 * via.d * via.d) paint(it.s, 1 + via.d / 2, [[V, 0]]); }
    if (it.hole) paint(it.hole, Math.max(rules.holeToHole + via.h / 2, clearance(rules, 'hole', 'via') + via.d / 2) + M, [[V, 0]]);
  }
  for (const k of keepBoxes(board)) { const lay = (k.all ? board.layers : k.layers).map((l) => board.layers.indexOf(l)).filter((i) => i >= 0); if (lay.length) paint(k.s, w / 2 + M, lay.map((i) => [T, i * P])); paint(k.s, via.d / 2 + M, [[V, 0]]); }
  for (const c of board.cutouts || []) { paint(c, clearance(rules, 'track', 'outline') + w / 2 + M, board.layers.map((_, i) => [T, i * P])); paint(c, clearance(rules, 'via', 'outline') + via.d / 2 + M, [[V, 0]]); }
  if (board.outline) {
    const o = board.outline; const et = clearance(rules, 'track', 'outline') + w / 2 + M; const ev = clearance(rules, 'via', 'outline') + via.d / 2 + M; const poly = { core: o, r: 0, closed: true }; const box = { core: [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], r: 0, closed: true };
    const close = []; for (let i = 0; i < o.length; i++) { const e = [o[i], o[(i + 1) % o.length]]; if (gap(box, { core: e, r: 0, closed: false }) <= ev) close.push(e); } // only edges that reach into the window matter
    if (close.length || ptGap(poly, x0, y0) > 0) for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const X = x0 + x * pitch; const Y = y0 + y * pitch; let d = Infinity; for (const [p, q] of close) { const e = ptSeg(X, Y, p[0], p[1], q[0], q[1]); if (e < d) d = e; } const out = ptGap(poly, X, Y) > 0; const i = y * W + x;
      if (out || d < et) for (let l = 0; l < L; l++) T[l * P + i] = 0; if (out || d < ev) V[i] = 0;
    }
  }
  return { T, V, W, H, P, L, x0, y0, pitch };
}
function mark(m, board, items, inset) { // cells well inside the given own-net copper
  const G = new Uint8Array(m.L * m.P); let n = 0; const { x0, y0, pitch, W, H } = m;
  for (const it of items) {
    const R = -Math.min(inset, (Math.min(it.s.bb[2] - it.s.bb[0], it.s.bb[3] - it.s.bb[1]) / 2) * 0.6); const b = it.s.bb;
    const ax = Math.max(0, Math.ceil((b[0] - x0) / pitch)); const bx = Math.min(W - 1, Math.floor((b[2] - x0) / pitch)); const ay = Math.max(0, Math.ceil((b[1] - y0) / pitch)); const by = Math.min(H - 1, Math.floor((b[3] - y0) / pitch));
    for (let y = ay; y <= by; y++) for (let x = ax; x <= bx; x++) if (ptGap(it.s, x0 + x * pitch, y0 + y * pitch) <= R) for (const l of it.layers) { const i = board.layers.indexOf(l); if (i >= 0) { G[i * m.P + y * W + x] = 1; n++; } }
  }
  return { G, n };
}
export function layerCosts(board, over = {}) {
  return board.layers.map((l) => (over[l] !== undefined ? over[l] : l === 1 || l === 2 ? 1 : Object.keys(board.pourNets).some((k) => k.endsWith('|' + l)) ? 2.5 : 1.3));
}

function search(m, S, G, { bend, viaCost, cost, maxPops }) {
  const { T, V, W, H, P, L } = m; const N = L * P; const D = new Float32Array(N * 9).fill(Infinity); const prev = new Int32Array(N * 9).fill(-1); const q = new Heap();
  let gx0 = W; let gy0 = H; let gx1 = -1; let gy1 = -1; for (let i = 0; i < N; i++) if (G[i]) { const c = i % P; const x = c % W; const y = (c - x) / W; if (x < gx0) gx0 = x; if (x > gx1) gx1 = x; if (y < gy0) gy0 = y; if (y > gy1) gy1 = y; }
  if (gx1 < 0) return null; const cm = Math.min(...cost) * 0.999;
  const h = (x, y) => { const a = x < gx0 ? gx0 - x : x > gx1 ? x - gx1 : 0; const b = y < gy0 ? gy0 - y : y > gy1 ? y - gy1 : 0; return cm * (a > b ? a + 0.41421356 * b : b + 0.41421356 * a); };
  for (let i = 0; i < N; i++) if (S[i] && T[i]) { const c = i % P; const x = c % W; D[i * 9 + 8] = 0; q.push(h(x, (c - x) / W), i * 9 + 8); }
  let pops = 0;
  while (q.n) {
    const u = q.pop(); const f = q.top; const d = u % 9; const cell = (u - d) / 9; const c = cell % P; const l = (cell - c) / P; const x = c % W; const y = (c - x) / W; const g = D[u];
    if (f > g + h(x, y) + 0.01) continue; if (++pops > maxPops) return { fail: 'budget' };
    if (G[cell]) { const path = []; for (let k = u; k >= 0; k = prev[k]) { const e = (k - (k % 9)) / 9; const cc = e % P; const xx = cc % W; path.push([(e - cc) / P, xx, (cc - xx) / W]); } return { cost: g, path: path.reverse() }; }
    for (let n = 0; n < 8; n++) {
      let b = 0; if (d < 8) { let t = Math.abs(n - d); if (t > 4) t = 8 - t; if (t > 1) continue; b = t * bend; }
      const X = x + DX[n]; const Y = y + DY[n]; if (X < 0 || Y < 0 || X >= W || Y >= H) continue; const e = l * P + Y * W + X; if (!T[e]) continue;
      const w = g + b + cost[l] * (n & 1 ? 1.41421356 : 1); const z = e * 9 + n; if (w < D[z] - 1e-4) { D[z] = w; prev[z] = u; q.push(w + h(X, Y), z); }
    }
    if (V[c]) for (let k = 0; k < L; k++) if (k !== l && T[k * P + c]) { const z = (k * P + c) * 9 + 8; const w = g + viaCost; if (w < D[z] - 1e-4) { D[z] = w; prev[z] = u; q.push(w + h(x, y), z); } }
  }
  return null;
}
function simplify(p) { const out = [p[0]]; for (let i = 1; i + 1 < p.length; i++) { const [a, b, c] = [p[i - 1], p[i], p[i + 1]]; if (a[0] === b[0] && b[0] === c[0] && b[1] - a[1] === c[1] - b[1] && b[2] - a[2] === c[2] - b[2]) continue; out.push(b); } if (p.length > 1) out.push(p[p.length - 1]); return out; }

let seq = 0; export const newId = () => 'new' + (++seq);
export function legal(board, items, fresh) { // exact check of new items against everything else
  for (const a of fresh) { if (edgeGap(board, a.s) < clearance(board.rules, a.kind, 'outline') - 0.02) return { type: 'outline', a }; for (const k of keepBoxes(board)) if ((k.all || a.layers.some((l) => k.layers.includes(l))) && gap(a.s, k.s) <= 0) return { type: 'keepout', a }; }
  for (const a of fresh) for (const b of items) { if (a === b) continue; const f = pairFault(board.rules, a, b); if (f && isHard(f)) return f; } return null;
}

// One connection from island A to island B. Returns { segs: [[layer, w, x1, y1, x2, y2]], vias: [[x, y]], cost, touch } or { fail }.
export function connectOnce(board, items, net, A, B, o) {
  const { w, via } = o; let best = Infinity; let bb = null; // closest pair of items decides the window
  for (const a of A) for (const b of B) { const d = Math.hypot(Math.max(a.s.bb[0] - b.s.bb[2], b.s.bb[0] - a.s.bb[2], 0), Math.max(a.s.bb[1] - b.s.bb[3], b.s.bb[1] - a.s.bb[3], 0)); if (d < best) { best = d; bb = [Math.min(a.s.bb[2], b.s.bb[2]), Math.min(a.s.bb[3], b.s.bb[3]), Math.max(a.s.bb[0], b.s.bb[0]), Math.max(a.s.bb[1], b.s.bb[1])]; bb = [Math.min(bb[0], bb[2]), Math.min(bb[1], bb[3]), Math.max(bb[0], bb[2]), Math.max(bb[1], bb[3])]; } }
  const pad = o.window || 150; const win = [Math.floor(bb[0] - pad), Math.floor(bb[1] - pad), Math.ceil(bb[2] + pad), Math.ceil(bb[3] + pad)];
  const area = (win[2] - win[0]) * (win[3] - win[1]); const pitch = o.pitch || (area > 480 * 480 ? 2 : 1);
  const m = masks(board, items, net, win, { w, via, pitch }); const s = mark(m, board, A, 2); const g = mark(m, board, B, 2); if (!s.n || !g.n) return { fail: 'no-start' };
  const r = search(m, s.G, g.G, { bend: o.bend ?? 10, viaCost: (o.viaCost ?? 60) / pitch, cost: layerCosts(board, o.layerCost), maxPops: o.maxPops || 6e6 });
  if (!r || r.fail) return { fail: (r && r.fail) || 'blocked' };
  const pts = simplify(r.path).map(([l, x, y]) => [board.layers[l], m.x0 + x * pitch, m.y0 + y * pitch]); const segs = []; const vias = [];
  for (let i = 0; i + 1 < pts.length; i++) { const [a, b] = [pts[i], pts[i + 1]]; if (a[0] !== b[0]) vias.push([a[1], a[2]]); else segs.push([a[0], w, a[1], a[2], b[1], b[2]]); }
  return { segs, vias, cost: r.cost * pitch, ends: [pts[0], pts[pts.length - 1]] };
}

// Pull a route end onto the centre of the pad or the centre line of the track it lands on. Returns extra segments and a split point.
function tidyEnd(board, items, net, isl, end, w) {
  const [layer, x, y] = end; const on = isl.filter((o) => o.layers.includes(layer) && ptGap(o.s, x, y) <= 0); if (!on.length) return { segs: [] };
  const via = on.find((o) => o.kind === 'via'); const pad = on.find((o) => o.kind === 'pad' || o.kind === 'thpad'); const tr = on.find((o) => o.kind === 'track');
  let to; let split = null;
  if (via) to = [via.x, via.y]; else if (pad) to = pad.at || center(pad.s);
  else if (tr) {
    const dx = tr.b[0] - tr.a[0]; const dy = tr.b[1] - tr.a[1]; const l2 = dx * dx + dy * dy; const t = l2 ? Math.max(0, Math.min(1, ((x - tr.a[0]) * dx + (y - tr.a[1]) * dy) / l2)) : 0; const L = Math.sqrt(l2);
    if (t * L < 1.5) to = tr.a; else if ((1 - t) * L < 1.5) to = tr.b; else { to = [tr.a[0] + t * dx, tr.a[1] + t * dy]; split = { item: tr, at: to }; }
  } else return { segs: [] };
  if (Math.hypot(to[0] - x, to[1] - y) < 0.01) return { segs: [], split };
  const big = pad && !tr && !via && Math.min(pad.s.bb[2] - pad.s.bb[0], pad.s.bb[3] - pad.s.bb[1]) > 60; if (big) return { segs: [] }; // inside a large pad any point is fine
  const extra = trackItem('t', net, layer, w, x, y, to[0], to[1]); if (legal(board, items.filter((o) => o.net !== net), [extra])) return tr ? { segs: [[layer, w, x, y, to[0], to[1]]], split } : { segs: [] };
  return { segs: [[layer, w, x, y, to[0], to[1]]], split };
}

// Joins all islands of a net that contain a pad. `st` = { items, add, del } is updated in place.
export function connectNet(board, st, net, o) {
  const made = { len: 0, vias: 0 };
  for (let guard = 0; guard < 60; guard++) {
    const all = islands(st.items, net).filter((i) => hasPad(i) || i.some((x) => x.fresh)); if (all.length < 2) return { ok: true, ...made };
    all.sort((a, b) => a.length - b.length); const A = all[0]; const dist = (B) => Math.min(...B.flatMap((b) => A.map((a) => Math.hypot(Math.max(a.s.bb[0] - b.s.bb[2], b.s.bb[0] - a.s.bb[2], 0), Math.max(a.s.bb[1] - b.s.bb[3], b.s.bb[1] - a.s.bb[3], 0)))));
    const near = all.slice(1).map((B) => [dist(B), B]).sort((a, b) => a[0] - b[0]).slice(0, 3).map((x) => x[1]); let best = null; let why = 'blocked'; let bestB;
    // Signals up to 10 mil may neck down to 6 mil when the normal width does not fit between fine-pitch pads.
    const thin = Math.max(board.rules.track.min, 6); const widths = o.w <= 10.01 && o.w > thin + 0.01 && o.neck !== false ? [o.w, thin] : [o.w];
    for (const w of widths) { for (const window of [o.window || 130, 350]) { for (const B of near) { const r = connectOnce(board, st.items, net, A, B, { ...o, w, window }); if (r.fail) { why = r.fail; continue; } if (!best || r.cost < best.cost) { best = r; bestB = B; } } if (best) break; } if (best) { if (w < o.w) made.necked = w; break; } }
    if (!best) return { ok: false, why, island: A.filter((x) => x.kind !== 'track').map((x) => x.label).slice(0, 6), pads: A.filter((x) => x.kind === 'pad' || x.kind === 'thpad'), ...made };
    const bw = best.segs.length ? best.segs[0][1] : o.w; const e0 = tidyEnd(board, st.items, net, A, best.ends[0], bw); const e1 = tidyEnd(board, st.items, net, bestB, best.ends[1], bw);
    for (const [l, w, x1, y1, x2, y2] of [...best.segs, ...e0.segs, ...e1.segs]) { st.items.push(trackItem(newId(), net, l, w, x1, y1, x2, y2, { fresh: true })); made.len += Math.hypot(x2 - x1, y2 - y1); }
    for (const [x, y] of best.vias) { st.items.push(viaItem(newId(), net, x, y, o.via.h, o.via.d, board.layers, { fresh: true })); made.vias++; }
    // A track that ends in the middle of another one: replace the old track by two halves. The editor splits it on screen
    // but does not save that split, so after a reload copper is missing (seen live on 4.1.128).
    for (const sp of [e0.split, e1.split]) if (sp && !sp.item.fixed && st.items.includes(sp.item)) { const t = sp.item; st.items.splice(st.items.indexOf(t), 1); if (!t.fresh) st.removed.push(t); st.items.push(trackItem(newId(), net, t.layers[0], t.w, ...t.a, ...sp.at, { fresh: true }), trackItem(newId(), net, t.layers[0], t.w, ...sp.at, ...t.b, { fresh: true })); }
  }
  return { ok: false, why: 'too many islands', island: [], pads: [], ...made };
}

// What stops a pad: free area on its own layer, legal via sites, and which single object would open the most.
export function escape(board, items, pad, { w, via, radius = 110 }) {
  const [cx, cy] = pad.at || center(pad.s); const win = [Math.floor(cx - radius), Math.floor(cy - radius), Math.ceil(cx + radius), Math.ceil(cy + radius)]; const o = { w, via, pitch: 1 };
  const units = new Map(); const reach = maxClearance(board.rules) + via.d;
  for (const it of items) { const b = it.s.bb; if (b[2] < win[0] - reach || b[0] > win[2] + reach || b[3] < win[1] - reach || b[1] > win[3] + reach) continue; const k = it.comp ? 'part ' + it.comp : it.id; if (!units.has(k)) units.set(k, []); units.get(k).push(it); }
  const bare = { ...board, keepBoxes: [], cutouts: [], outline: null }; const base = masks(board, [], pad.net, win, o); const { W, H, P, L } = base;
  const cT = new Uint16Array(L * P); const cV = new Uint16Array(P); for (let i = 0; i < cT.length; i++) cT[i] = 1 - base.T[i]; for (let i = 0; i < P; i++) cV[i] = 1 - base.V[i];
  const blk = new Map(); // unit -> cells it blocks
  for (const [k, list] of units) { const m = masks(bare, list, pad.net, win, o); const t = []; const v = []; for (let i = 0; i < m.T.length; i++) if (!m.T[i]) { t.push(i); cT[i]++; } for (let i = 0; i < P; i++) if (!m.V[i]) { v.push(i); cV[i]++; } blk.set(k, [t, v]); }
  const { G } = mark(base, board, [pad], 2); const seen = new Uint32Array(L * P); let gen = 0;
  const flood = () => {
    gen++; const st = []; for (let i = 0; i < G.length; i++) if (G[i] && !cT[i]) { seen[i] = gen; st.push(i); } let area = 0; let sites = 0; let edge = false;
    while (st.length) { const i = st.pop(); const c = i % P; const l = (i - c) / P; const x = c % W; const y = (c - x) / W; area++; if (!cV[c]) sites++; if (x === 0 || y === 0 || x === W - 1 || y === H - 1) edge = true; for (let n = 0; n < 8; n++) { const X = x + DX[n]; const Y = y + DY[n]; if (X < 0 || Y < 0 || X >= W || Y >= H) continue; const e = l * P + Y * W + X; if (!cT[e] && seen[e] !== gen) { seen[e] = gen; st.push(e); } } }
    return { area, sites, edge };
  };
  const now = flood(); const blockers = [];
  for (const [k, list] of units) {
    if (list[0].comp && list[0].comp === pad.comp) continue; const [t, v] = blk.get(k); if (!t.length && !v.length) continue;
    for (const i of t) cT[i]--; for (const i of v) cV[i]--; const r = flood(); for (const i of t) cT[i]++; for (const i of v) cV[i]++;
    if (r.sites > now.sites || (r.edge && !now.edge)) blockers.push({ key: k, item: list[0], part: list[0].comp || null, sites: r.sites, edge: r.edge, gain: r.sites - now.sites });
  }
  blockers.sort((a, b) => b.gain - a.gain || Number(b.edge) - Number(a.edge));
  return { ...now, blockers };
}
