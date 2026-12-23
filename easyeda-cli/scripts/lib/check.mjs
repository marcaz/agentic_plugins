// Exact clearance check of the offline model against the board's own rule table.
// Not covered: pours and planes (they re-flow around copper), teardrops, silkscreen. The editor DRC stays the final word.
import { gap, ptGap, center } from './geom.mjs';
import { clearance, maxClearance } from './rules.mjs';
import { Index, sharesLayer, layerName } from './board.mjs';

const EPS = 0.02; // mil
// The API rounds pad positions to 0.1 mil, so a pad gap this close to the limit cannot be decided offline (`borderline`).
const PAD_EPS = 0.1;
const r2 = (n) => Math.round(n * 100) / 100;

export function pairFault(rules, a, b) {
  if ((a.comp && a.comp === b.comp) || (a.fixed && a.id === b.id)) return null; // inside one footprint or one arc
  const same = a.net && a.net === b.net; let f = null;
  if (!same && sharesLayer(a, b)) {
    const need = clearance(rules, a.kind, b.kind); const g = gap(a.s, b.s);
    if (g < need - EPS) f = { type: g <= 0 ? 'short' : 'clearance', gap: r2(g), need: r2(need) };
    if (!f || f.type !== 'short') for (const [p, q] of [[a, b], [b, a]]) if (p.hole) {
      const n = clearance(rules, 'hole', q.kind); const h = gap(p.hole, q.s);
      if (h < n - EPS && (!f || n - h > f.need - f.gap)) f = f || { type: 'hole-clearance', gap: r2(h), need: r2(n) };
    }
  }
  if (!f && a.hole && b.hole) { const h = gap(a.hole, b.hole); if (h < rules.holeToHole - EPS) f = { type: 'hole-to-hole', gap: r2(h), need: r2(rules.holeToHole) }; }
  if (f) {
    if ((a.kind === 'pad' || b.kind === 'pad' || a.kind === 'thpad' || b.kind === 'thpad') && f.need - f.gap <= PAD_EPS) f.borderline = true;
    if (a.kind === 'fill' || b.kind === 'fill') f.approx = true; // footprint copper is modelled by its bounding box
  }
  return f;
}
export const isHard = (f) => !f.borderline && !f.approx;
// Distance to the board edge or the nearest cutout; 0 when outside.
export function edgeGap(board, s) {
  let g = Infinity; const o = board.outline; if (!o) return g; const bb = s.bb; const b = board.edgeBox || (board.edgeBox = o.reduce((a, p) => [Math.min(a[0], p[0]), Math.min(a[1], p[1]), Math.max(a[2], p[0]), Math.max(a[3], p[1])], [Infinity, Infinity, -Infinity, -Infinity]));
  if (o.length === 4 && !board.cutouts.length && bb[0] > b[0] + 60 && bb[1] > b[1] + 60 && bb[2] < b[2] - 60 && bb[3] < b[3] - 60 && !board.skew) return 60;
  for (let i = 0; i < o.length; i++) { g = Math.min(g, gap(s, { core: [o[i], o[(i + 1) % o.length]], r: 0, closed: false })); if (g === 0) return 0; }
  if (s.core.some((p) => ptGap({ core: o, r: 0, closed: true }, ...p) > 0)) return 0; for (const c of board.cutouts) g = Math.min(g, gap(s, c)); return g;
}
// Keep-outs that forbid tracks or vias; those that only ban pours (rule 7) or parts (2) do not count.
export const keepBoxes = (board) => board.keepBoxes || (board.keepBoxes = (board.raw.keepouts || []).filter((k) => (k[1] || []).some((r) => r !== 7 && r !== 2)).map((k) => ({ all: k[0] === 12, layers: [k[0]], s: { core: [[k[2], k[3]], [k[4], k[3]], [k[4], k[5]], [k[2], k[5]]], r: 0, closed: true, bb: k.slice(2, 6) } })));
export function checkBoard(board, { only, edgePads, items = board.items } = {}) {
  const { rules } = board; const idx = new Index([]); const faults = []; const reach = maxClearance(rules) + 8;
  for (const a of items) {
    for (const b of idx.near(a.s.bb, reach)) {
      if (only && !only(a) && !only(b)) continue;
      const f = pairFault(rules, a, b); if (f) faults.push({ ...f, a, b });
    }
    idx.add(a);
    if (only && !only(a)) continue;
    if (a.kind === 'via' && (a.d < rules.via.minD - EPS || a.h < rules.via.minH - EPS)) faults.push({ type: 'via-size', a, gap: r2(a.d), need: r2(rules.via.minD) });
    if (a.kind === 'track' && a.w < rules.track.min - EPS) faults.push({ type: 'track-width', a, gap: r2(a.w), need: r2(rules.track.min) });
    if (a.kind === 'fill') continue; const need = clearance(rules, a.kind, 'outline'); const part = a.kind === 'pad' || a.kind === 'thpad';
    // Pads near or over the edge are normal for edge connectors, so for pads only `edgePads` (moved parts) are judged.
    if (part && !(edgePads && edgePads(a))) continue;
    if (board.outline) { const g = edgeGap(board, a.s); if (g < need - EPS) faults.push({ type: 'outline', a, gap: r2(g), need: r2(need) }); }
    if (a.fresh || part) for (const k of keepBoxes(board)) if ((k.all || a.layers.some((l) => k.layers.includes(l))) && gap(a.s, k.s) <= 0) faults.push({ type: 'keepout', a, gap: 0, need: 0 });
  }
  const rank = { short: 0, 'via-size': 1, 'hole-to-hole': 2, 'hole-clearance': 3, clearance: 4, keepout: 2, 'track-width': 5, outline: 6 };
  return faults.sort((x, y) => rank[x.type] - rank[y.type] || x.gap - y.gap);
}
export const nameOf = (o) => (o.kind === 'pad' || o.kind === 'thpad' ? `${o.net || '(no net)'} pad ${o.label}` : o.kind === 'via' ? `${o.net || '(no net)'} via ${r2(o.d)}/${r2(o.h)}` : o.kind === 'fill' ? `${o.net || '(no net)'} copper in ${o.comp || 'a fill'}` : `${o.net || '(no net)'} track ${r2(o.w)} mil`);
export function describe(f) {
  const l = f.b ? f.a.layers.filter((x) => f.b.layers.includes(x)) : f.a.layers; const where = l.length > 2 ? 'all layers' : l.map(layerName).join('/');
  const p = center(f.b && f.b.s.bb[2] - f.b.s.bb[0] < f.a.s.bb[2] - f.a.s.bb[0] ? f.b.s : f.a.s).map((n) => Math.round(n));
  if (f.type === 'keepout') return `KEEPOUT: ${nameOf(f.a)} at (${p})`; if (f.type === 'outline') return `BOARD EDGE: ${nameOf(f.a)}, ${f.gap} mil from the edge or outside, needs ${f.need} at (${p})`;
  if (!f.b) return `${f.type.toUpperCase()}: ${nameOf(f.a)}, ${f.gap} mil, minimum ${f.need} at (${p})`;
  const v = f.type === 'short' ? 'SHORT' : f.type;
  return `${v}: ${nameOf(f.a)} ${f.type === 'short' ? 'touches' : 'near'} ${nameOf(f.b)}, gap ${f.gap}, needs ${f.need} mil, ${where} at (${p})`;
}
// Faults grouped by the object that takes part in most of them: fix that one first.
export function rootCauses(faults) {
  const left = faults.filter((f) => f.b); const out = [];
  while (left.length && out.length < 40) {
    const n = new Map(); for (const f of left) for (const o of [f.a, f.b]) n.set(o, (n.get(o) || 0) + (f.type === 'short' ? 3 : 1) + (o.kind === 'via' ? 0.5 : o.kind === 'track' ? 0.2 : 0));
    const [top] = [...n].sort((x, y) => y[1] - x[1])[0]; const mine = left.filter((f) => f.a === top || f.b === top);
    out.push({ item: top, faults: mine }); for (const f of mine) left.splice(left.indexOf(f), 1);
  }
  return out;
}
