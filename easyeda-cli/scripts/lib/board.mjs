// Offline board model built from the `board-model` snippet (all lengths in mil, editor data origin, Y up).
import { shape, disc, capsule, rectBox, padShape, gap, bbGap, center, ring } from './geom.mjs';
import { normalizeRules } from './rules.mjs';

export const isCopper = (l) => l === 1 || l === 2 || (l >= 15 && l <= 46);
export const layerName = (l) => (l === 1 ? 'top' : l === 2 ? 'bottom' : l >= 15 ? 'inner' + (l - 14) : 'layer' + l);
// 0.001 keeps values such as x.x5 on one side: a reload adds noise in the 13th digit.
const f1 = (n) => (Math.round(n * 10 + 0.001) / 10 + 0).toFixed(1);

// Geometry hash: independent of object ids (the editor re-creates ids) and of track direction.
export function boardRev(raw) {
  const rows = [];
  for (const [, net, l, w, x1, y1, x2, y2] of raw.lines) { const a = f1(x1) + ',' + f1(y1); const b = f1(x2) + ',' + f1(y2); rows.push(['L', net, l, f1(w), ...(a < b ? [a, b] : [b, a])].join('|')); }
  for (const [, net, x, y, h, d, t] of raw.vias) rows.push(['V', net, f1(x), f1(y), f1(h), f1(d), t || 0].join('|'));
  for (const c of raw.comps) rows.push(['C', c.ref, f1(c.x), f1(c.y), f1(((c.rot % 360) + 360) % 360), c.layer].join('|'));
  if (raw.sig) rows.push('S|' + raw.sig);
  const s = rows.sort().join('\n'); let h1 = 0x811c9dc5; let h2 = 0x1000193;
  for (let i = 0; i < s.length; i++) { const c = s.charCodeAt(i); h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0; h2 = Math.imul(h2 + c, 0x85ebca6b) >>> 0; h2 ^= h2 >>> 13; }
  return (h1 >>> 0).toString(16).padStart(8, '0') + (h2 >>> 0).toString(16).padStart(8, '0');
}

export function trackItem(id, net, layer, w, x1, y1, x2, y2, extra) {
  return { id, net: net || '', kind: 'track', layers: [layer], s: capsule(x1, y1, x2, y2, w), w, a: [x1, y1], b: [x2, y2], label: net + ' track', ...extra };
}
export function viaItem(id, net, x, y, h, d, layers, extra) {
  return { id, net: net || '', kind: 'via', layers, s: disc(x, y, d), hole: disc(x, y, h), h, d, x, y, label: net + ' via', ...extra };
}
function rotAbout(p, ox, oy, deg) { const a = deg * Math.PI / 180; const c = Math.cos(a); const s = Math.sin(a); const x = p[0] - ox; const y = p[1] - oy; return [ox + x * c - y * s, oy + x * s + y * c]; }

// Items of one component, optionally moved to {x, y, rot}.
export function compItems(c, layers, to) {
  const dr = to && to.rot !== undefined ? to.rot - c.rot : 0; const nx = to && to.x !== undefined ? to.x : c.x; const ny = to && to.y !== undefined ? to.y : c.y;
  const mv = (s) => (to ? shape(s.core.map((p) => { const q = rotAbout(p, c.x, c.y, dr); return [q[0] + nx - c.x, q[1] + ny - c.y]; }), s.r, s.closed) : s);
  const out = [];
  for (const [pid, num, net, layer, x, y, rot, def, hole, off] of c.pads) {
    const th = layer === 12; const it = { id: c.id + '/' + pid, pid, comp: c.ref, net: net || '', kind: th ? 'thpad' : 'pad', layers: th ? layers : [layer], s: mv(padShape(x, y, rot, def)), num: String(num), label: c.ref + '.' + num };
    if (th && Array.isArray(hole)) { const hw = Number(hole[1]) || 0; const hh = Number(hole[2]) || hw; const [ox, oy, hr] = off || [0, 0, 0]; const a = (rot || 0) * Math.PI / 180; const hx = x + ox * Math.cos(a) - oy * Math.sin(a); const hy = y + ox * Math.sin(a) + oy * Math.cos(a); it.hole = mv(hole[0] === 'SLOT' && hw !== hh ? padShape(hx, hy, (rot || 0) + (hr || 0), ['OVAL', hw, hh]) : disc(hx, hy, Math.max(hw, hh))); }
    it.at = center(it.s);
    out.push(it);
  }
  for (const [layer, net, x0, y0, x1, y1] of c.fills || []) { if (isCopper(layer)) out.push({ id: c.id + '/fill' + out.length, comp: c.ref, net: net || '', kind: 'fill', layers: [layer], s: mv(rectBox(x0, y0, x1, y1)), label: c.ref + ' copper' }); }
  return out;
}

export function buildBoard(raw, { moves = {}, remove = new Set() } = {}) {
  const layers = (raw.layers && raw.layers.length ? raw.layers : [1, 2]).slice();
  const order = [1, ...layers.filter((l) => l !== 1 && l !== 2).sort((a, b) => a - b), 2].filter((l) => layers.includes(l));
  const items = [];
  for (const [id, net, l, w, x1, y1, x2, y2, lock] of raw.lines) if (isCopper(l) && !remove.has(id)) items.push(trackItem(id, net, l, w, x1, y1, x2, y2, lock ? { locked: true } : undefined));
  // The API does not tell which layers a blind via spans: it blocks all layers and is never edited (type 1). Type 2 is a stitching via.
  for (const [id, net, x, y, h, d, type, lock] of raw.vias) if (!remove.has(id)) items.push(viaItem(id, net, x, y, h, d, order, { type: type || 0, ...(lock ? { locked: true } : {}), ...(type === 1 ? { fixed: true } : {}) }));
  for (const c of raw.comps) items.push(...compItems(c, order, moves[c.ref]));
  for (const [id, num, net, layer, x, y, rot, def, hole] of raw.free || []) {
    const th = layer === 12; const it = { id, net: net || '', kind: th ? 'thpad' : 'pad', layers: th ? order : [layer], s: padShape(x, y, rot, def), num: String(num), label: 'free pad ' + num, at: [x, y] };
    if (th && Array.isArray(hole)) it.hole = disc(x, y, Math.max(Number(hole[1]) || 0, Number(hole[2]) || 0));
    items.push(it);
  }
  // Arc tracks and copper drawn outside parts are obstacles only: they are never deleted or redrawn.
  for (const [id, net, l, w, x1, y1, x2, y2] of raw.arcLines || []) items.push(trackItem(id, net, l, w, x1, y1, x2, y2, { fixed: true }));
  for (const [l, net, x0, y0, x1, y1] of raw.looseFills || []) items.push({ id: 'fill' + items.length, net: net || '', kind: 'fill', layers: [l], s: rectBox(x0, y0, x1, y1), label: 'loose copper', fixed: true });
  // The largest closed ring is the board edge, the others are cutouts.
  const size = (r) => Math.abs(r.reduce((s, p, i) => { const q = r[(i + 1) % r.length]; return s + p[0] * q[1] - q[0] * p[1]; }, 0)); const rings = (raw.outline || []).map(ring).filter((r) => r.length > 2).sort((a, b) => size(b) - size(a));
  return {
    raw, items, layers: order, rules: normalizeRules(raw.rules, raw.netRules), rev: boardRev(raw), outline: rings[0] || null, cutouts: rings.slice(1).map((r) => shape(r, 0, true)), incomplete: raw.incomplete || [],
    ownRules: new Set(normalizeRules(raw.rules, raw.netRules).special),
    comps: Object.fromEntries(raw.comps.map((c) => [c.ref, c])),
    pourNets: Object.fromEntries((raw.pours || []).map(([net, l]) => [net + '|' + l, true])),
  };
}

// Uniform grid over item boxes for neighbour queries.
export class Index {
  constructor(items, cell = 60) { this.cell = cell; this.m = new Map(); this.items = []; for (const it of items) this.add(it); }
  keys(bb, pad = 0) { const c = this.cell; const out = []; for (let x = Math.floor((bb[0] - pad) / c); x <= Math.floor((bb[2] + pad) / c); x++) for (let y = Math.floor((bb[1] - pad) / c); y <= Math.floor((bb[3] + pad) / c); y++) out.push(x + ',' + y); return out; }
  add(it) { this.items.push(it); for (const k of this.keys(it.s.bb)) { const a = this.m.get(k); if (a) a.push(it); else this.m.set(k, [it]); } }
  near(bb, pad) { const s = new Set(); for (const k of this.keys(bb, pad)) for (const it of this.m.get(k) || []) if (bbGap(it.s.bb, bb) <= pad) s.add(it); return s; }
}
export const sharesLayer = (a, b) => a.layers.some((l) => b.layers.includes(l));

// Copper islands of one net (pours are ignored). Each island is an array of items.
export function islands(items, net) {
  const x = items.filter((o) => o.net === net); const p = x.map((_, i) => i);
  const f = (i) => { while (p[i] !== i) { p[i] = p[p[i]]; i = p[i]; } return i; };
  const idx = new Index([]); const at = new Map();
  x.forEach((o, i) => { for (const q of idx.near(o.s.bb, 0.1)) if (sharesLayer(o, q) && gap(o.s, q.s) < 0.05) p[f(i)] = f(at.get(q)); idx.add(o); at.set(o, i); });
  const m = new Map(); x.forEach((o, i) => { const r = f(i); if (!m.has(r)) m.set(r, []); m.get(r).push(o); });
  return [...m.values()];
}
export const hasPad = (isl) => isl.some((o) => o.kind === 'pad' || o.kind === 'thpad');
export function netLength(items, net) { return items.reduce((s, o) => s + (o.net === net && o.kind === 'track' ? Math.hypot(o.b[0] - o.a[0], o.b[1] - o.a[1]) : 0), 0); }

// Track ends that touch nothing of their net, and vias that connect a single layer (poured nets excepted for vias).
export function looseEnds(board) {
  const out = []; const idx = new Index(board.items); const poured = new Set(Object.keys(board.pourNets).map((k) => k.slice(0, k.lastIndexOf('|'))));
  for (const t of board.items) {
    if (t.kind === 'track') { const o = [...idx.near(t.s.bb, 1)].filter((x) => x !== t && x.net === t.net && sharesLayer(x, t)); for (const p of [t.a, t.b]) if (!o.some((x) => gap(x.s, { core: [p], r: 0.05, closed: false }) <= 0)) out.push({ item: t, at: p }); }
    if (t.kind === 'via' && !poured.has(t.net)) { const l = new Set([...idx.near(t.s.bb, 1)].filter((x) => x !== t && x.net === t.net && gap(x.s, t.s) <= 0).flatMap((x) => x.layers)); if (l.size < 2) out.push({ item: t, at: [t.x, t.y] }); }
  }
  return out;
}
