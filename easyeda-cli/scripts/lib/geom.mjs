// 2D geometry for copper shapes, in mil. A shape is a core (point, segment or polygon) grown by radius r:
//   { core: [[x, y], ...], closed: bool, r: number, bb: [x0, y0, x1, y1] }
// Tracks and round vias are exact; ellipses that are not circles are approximated by 48-point polygons.

export function shape(core, r = 0, closed = false) {
  let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
  for (const [x, y] of core) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; }
  return { core, r, closed, bb: [x0 - r, y0 - r, x1 + r, y1 + r] };
}
export const disc = (x, y, d) => shape([[x, y]], d / 2);
export const capsule = (x1, y1, x2, y2, w) => (Math.hypot(x2 - x1, y2 - y1) < 1e-6 ? disc(x1, y1, w) : shape([[x1, y1], [x2, y2]], w / 2));
export const rectBox = (x0, y0, x1, y1) => shape([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], 0, true);

export function ptSeg(px, py, ax, ay, bx, by) {
  const dx = bx - ax; const dy = by - ay; const l2 = dx * dx + dy * dy;
  let t = l2 > 0 ? ((px - ax) * dx + (py - ay) * dy) / l2 : 0;
  t = t < 0 ? 0 : t > 1 ? 1 : t;
  return Math.hypot(px - ax - t * dx, py - ay - t * dy);
}
function segCross(a, b, c, d) {
  const o = (p, q, r) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
  const d1 = o(c, d, a); const d2 = o(c, d, b); const d3 = o(a, b, c); const d4 = o(a, b, d);
  return ((d1 > 0) !== (d2 > 0)) && ((d3 > 0) !== (d4 > 0)) && (d1 !== d2) && (d3 !== d4);
}
function segSeg(a, b, c, d) {
  if (segCross(a, b, c, d)) return 0;
  return Math.min(ptSeg(...a, ...c, ...d), ptSeg(...b, ...c, ...d), ptSeg(...c, ...a, ...b), ptSeg(...d, ...a, ...b));
}
export function inPoly(core, x, y) {
  let inside = false;
  for (let i = 0, j = core.length - 1; i < core.length; j = i++) {
    const [xi, yi] = core[i]; const [xj, yj] = core[j];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function edges(s) {
  const c = s.core; const out = [];
  if (c.length === 1) return [[c[0], c[0]]];
  for (let i = 0; i + 1 < c.length; i++) out.push([c[i], c[i + 1]]);
  if (s.closed) out.push([c[c.length - 1], c[0]]);
  return out;
}
// Copper-to-copper gap; 0 when the shapes touch or overlap.
export function gap(a, b) {
  const r = a.r + b.r;
  if (a.core.length === 1 && b.core.length === 1) return Math.max(0, Math.hypot(a.core[0][0] - b.core[0][0], a.core[0][1] - b.core[0][1]) - r);
  if (a.closed && inPoly(a.core, ...b.core[0])) return 0;
  if (b.closed && inPoly(b.core, ...a.core[0])) return 0;
  let m = Infinity;
  for (const [p, q] of edges(a)) for (const [s, t] of edges(b)) { const d = segSeg(p, q, s, t); if (d < m) m = d; if (m === 0) return 0; }
  return Math.max(0, m - r);
}
// Signed distance from a point to the edge of the copper: negative inside.
export function ptGap(s, x, y) {
  const c = s.core; const n = c.length; if (n === 1) return Math.hypot(x - c[0][0], y - c[0][1]) - s.r;
  let m = Infinity; const last = s.closed ? n : n - 1;
  for (let i = 0; i < last; i++) { const p = c[i]; const q = c[i + 1 === n ? 0 : i + 1]; const d = ptSeg(x, y, p[0], p[1], q[0], q[1]); if (d < m) m = d; }
  return (s.closed && inPoly(c, x, y) ? -m : m) - s.r;
}
export const bbGap = (a, b) => Math.hypot(Math.max(a[0] - b[2], b[0] - a[2], 0), Math.max(a[1] - b[3], b[1] - a[3], 0));
export const center = (s) => [(s.bb[0] + s.bb[2]) / 2, (s.bb[1] + s.bb[3]) / 2];

// EasyEDA polygon source ([x, y, 'L', ..., 'ARC', angle, x, y, ...]) -> ring of points.
export function ring(src) {
  if (!Array.isArray(src) || !src.length) return [];
  if (src[0] === 'R') { // [x, y (top left), w, h, rotation, corner radius]
    const [, x, y, w, h, rot, rad] = src; const r = Math.max(0, Math.min(rad || 0, w / 2, h / 2)); let pts = [];
    if (r > 0) { const c = (cx, cy, a0) => { for (let i = 0; i <= 9; i++) pts.push([cx + r * Math.cos((a0 + 10 * i) * Math.PI / 180), cy + r * Math.sin((a0 + 10 * i) * Math.PI / 180)]); }; c(x + r, y - h + r, 180); c(x + w - r, y - h + r, 270); c(x + w - r, y - r, 0); c(x + r, y - r, 90); } else pts = [[x, y - h], [x + w, y - h], [x + w, y], [x, y]];
    if (rot) { const a = rot * Math.PI / 180; pts = pts.map(([px, py]) => [x + (px - x) * Math.cos(a) - (py - y) * Math.sin(a), y + (px - x) * Math.sin(a) + (py - y) * Math.cos(a)]); } return pts;
  }
  if (src[0] === 'CIRCLE') { const [, cx, cy, r] = src; return Array.from({ length: 48 }, (_, i) => [cx + r * Math.cos(i * Math.PI / 24), cy + r * Math.sin(i * Math.PI / 24)]); }
  const pts = []; let mode = 'L'; let i = 0;
  while (i < src.length) {
    if (typeof src[i] === 'string') { mode = src[i]; i++; continue; }
    if (mode === 'ARC' || mode === 'CARC') {
      const a = src[i] * Math.PI / 180; const [x1, y1] = pts[pts.length - 1] || [src[i + 1], src[i + 2]]; const x2 = src[i + 1]; const y2 = src[i + 2];
      const cl = Math.hypot(x2 - x1, y2 - y1);
      if (cl > 1e-9 && Math.abs(Math.sin(a / 2)) > 1e-9) {
        const h = (cl / 2) / Math.tan(a / 2); const cx = (x1 + x2) / 2 - (y2 - y1) / cl * h; const cy = (y1 + y2) / 2 + (x2 - x1) / cl * h;
        const r = Math.hypot(x1 - cx, y1 - cy); const a0 = Math.atan2(y1 - cy, x1 - cx); const n = Math.max(2, Math.ceil(Math.abs(src[i]) / 15));
        for (let k = 1; k < n; k++) pts.push([cx + r * Math.cos(a0 + a * k / n), cy + r * Math.sin(a0 + a * k / n)]);
      }
      pts.push([x2, y2]); i += 3;
    } else { pts.push([src[i], src[i + 1]]); i += 2; }
  }
  return pts.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
}

// Pad shape from the editor: ["RECT", w, h, cornerRadius] | ["OVAL", w, h] | ["ELLIPSE", w, h] | ["POLYGON", src] (absolute).
export function padShape(x, y, rot, def) {
  const [kind, w0, h0, cr] = def || []; const a = (rot || 0) * Math.PI / 180; const c = Math.cos(a); const s = Math.sin(a);
  const at = (px, py) => [x + px * c - py * s, y + px * s + py * c];
  if (kind === 'POLYGON') return shape(ring(w0), 0, true);
  const w = Number(w0) || 0; const h = Number(h0) || w;
  if (kind === 'ELLIPSE') {
    if (Math.abs(w - h) < 0.01) return disc(x, y, w);
    return shape(Array.from({ length: 48 }, (_, i) => at(w / 2 * Math.cos(i * Math.PI / 24), h / 2 * Math.sin(i * Math.PI / 24))), 0, true);
  }
  if (kind === 'OVAL') { const r = Math.min(w, h) / 2; return w >= h ? capsule(...at(-(w / 2 - r), 0), ...at(w / 2 - r, 0), 2 * r) : capsule(...at(0, -(h / 2 - r)), ...at(0, h / 2 - r), 2 * r); }
  if (kind !== 'RECT') return disc(x, y, Math.max(w, Number(h0) > 12 ? h : 0) || 60); // unknown shape (regular polygon...): its outer circle
  // RECT; EasyEDA stores the corner radius as a percentage of half the short side when it is above 0 in newer files,
  // so a rounded pad is treated as a full rectangle here (never optimistic).
  void cr;
  return shape([at(-w / 2, -h / 2), at(w / 2, -h / 2), at(w / 2, h / 2), at(-w / 2, h / 2)], 0, true);
}
