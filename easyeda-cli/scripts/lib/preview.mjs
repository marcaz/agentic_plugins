// Before/after drawing of a proposal, one row per layer that changes. SVG only; the caller rasterises it.
import { buildBoard, trackItem, viaItem, layerName } from './board.mjs';
const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const PAL = ['#d0021b', '#0a58ca', '#b35c00', '#7b2cbf', '#00796b', '#ad1457'];
export function applyOffline(raw, p) {
  const moves = Object.fromEntries((p.ops.move || []).map((m) => [m.ref, m.to])); const b = buildBoard(raw, { moves, remove: new Set(p.ops.delete) }); let n = 0;
  for (const c of p.ops.create) b.items.push(c[0] === 'T' ? trackItem('p' + (++n), c[1], c[2], c[3], c[4], c[5], c[6], c[7], { fresh: true }) : viaItem('p' + (++n), c[1], c[2], c[3], c[4], c[5], b.layers, { fresh: true, type: c[6] || 0 })); return b;
}
export function previewSvg(raw, p, { width = 1400 } = {}) {
  const A = buildBoard(raw); const B = applyOffline(raw, p); const del = new Set(p.ops.delete); const moved = new Set((p.ops.move || []).map((m) => m.ref)); const nets = Object.keys(p.report.nets); const col = Object.fromEntries(nets.map((n, i) => [n, PAL[i % PAL.length]]));
  const hot = [...A.items.filter((o) => del.has(o.id) || moved.has(o.comp)), ...B.items.filter((o) => o.fresh || moved.has(o.comp))]; let bb = [Infinity, Infinity, -Infinity, -Infinity]; for (const o of hot) bb = [Math.min(bb[0], o.s.bb[0]), Math.min(bb[1], o.s.bb[1]), Math.max(bb[2], o.s.bb[2]), Math.max(bb[3], o.s.bb[3])];
  bb = [bb[0] - 40, bb[1] - 40, bb[2] + 40, bb[3] + 40]; const layers = A.layers.filter((l) => hot.some((o) => o.layers.length === 1 && o.layers[0] === l)); const cw = (width - 30) / 2; const k = cw / (bb[2] - bb[0]); const ch = (bb[3] - bb[1]) * k; const out = [];
  const X = (x) => ((x - bb[0]) * k).toFixed(1); const Y = (y) => ((bb[3] - y) * k).toFixed(1);
  const draw = (o, fill, op = 1) => { const c = o.s.core; if (c.length === 1) return `<circle cx="${X(c[0][0])}" cy="${Y(c[0][1])}" r="${(o.s.r * k).toFixed(1)}" fill="${fill}" opacity="${op}"/>` + (o.hole ? `<circle cx="${X(c[0][0])}" cy="${Y(c[0][1])}" r="${(o.hole.r * k).toFixed(1)}" fill="#fff"/>` : ''); if (!o.s.closed) return `<line x1="${X(c[0][0])}" y1="${Y(c[0][1])}" x2="${X(c[1][0])}" y2="${Y(c[1][1])}" stroke="${fill}" stroke-width="${(2 * o.s.r * k).toFixed(1)}" stroke-linecap="round" opacity="${op}"/>`; return `<polygon points="${c.map((p2) => X(p2[0]) + ',' + Y(p2[1])).join(' ')}" fill="${fill}" opacity="${op}"/>`; };
  layers.forEach((l, i) => [A, B].forEach((b, j) => {
    const ox = 10 + j * (cw + 10); const oy = 28 + i * (ch + 30); out.push(`<text x="${ox}" y="${oy - 8}" font-size="14" font-weight="600">${j ? 'Proposed' : 'Now'}: ${layerName(l)}</text><svg x="${ox}" y="${oy}" width="${cw}" height="${ch}"><rect width="100%" height="100%" fill="#fff" stroke="#888"/>`);
    const vis = b.items.filter((o) => o.layers.includes(l) && o.s.bb[2] > bb[0] && o.s.bb[0] < bb[2] && o.s.bb[3] > bb[1] && o.s.bb[1] < bb[3]); const z = (o) => (col[o.net] ? 2 : 0) + (o.fresh ? 1 : 0); vis.sort((p1, q) => z(p1) - z(q)); for (const o of vis) out.push(draw(o, col[o.net] || (o.kind === 'pad' || o.kind === 'thpad' ? '#d5d9de' : '#aeb4bb'), col[o.net] && !o.fresh && !del.has(o.id) && o.kind === 'track' ? 0.75 : 1));
    for (const o of vis) if ((o.kind === 'pad' || o.kind === 'thpad') && k * (o.s.bb[2] - o.s.bb[0]) > 26) { const [cx, cy] = [(o.s.bb[0] + o.s.bb[2]) / 2, (o.s.bb[1] + o.s.bb[3]) / 2]; out.push(`<text x="${X(cx)}" y="${Y(cy)}" font-size="7" text-anchor="middle" fill="${col[o.net] ? '#fff' : '#222'}">${esc(o.label)}</text>`); } out.push('</svg>');
  }));
  const h = 28 + layers.length * (ch + 30) + 22; out.push(`<text x="10" y="${h - 8}" font-size="13">${nets.map((n) => `<tspan fill="${col[n]}" font-weight="600">${esc(n)}</tspan>`).join('  ')}</text>`);
  return { svg: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${Math.round(h)}" font-family="Arial, sans-serif"><rect width="100%" height="100%" fill="#f6f7f8"/>${out.join('')}</svg>`, width, height: Math.round(h) };
}
