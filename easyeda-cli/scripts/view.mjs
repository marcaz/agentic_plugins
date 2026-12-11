#!/usr/bin/env node
// Cheap visual feedback from a pcb-dump (docs/dump-format.md): text summary, ASCII map, SVG, PNG.
// Zero npm dependencies. Everything is derived locally from the dump evidence; the editor is not called.
//
//   node eda.mjs view <text|ascii|svg|png> [--from <evidence.json> | --latest] [--view place|top|bottom|all|ratlines|drc]
//        [--net NAME] [--region x0,y0,x1,y1] [--px 700] [--cell 1] [--ascii] [--out file] [--workdir DIR]
//
// Prints the text (text/ascii modes) and then one JSON line {ok, file, px, bytes, ...}.
// Exit: 0 ok | 2 no dump / bad dump | 4 usage.

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const CLEARANCE_MM = 0.2; // padBox gap below this is reported as an overlap
const VIEWS = ['place', 'top', 'bottom', 'all', 'ratlines', 'drc'];
const MODES = ['text', 'ascii', 'svg', 'png'];
const r1 = (n) => Math.round(n * 10) / 10;
const r2 = (n) => Math.round(n * 100) / 100;
const fwd = (p) => String(p).replace(/\\/g, '/');
const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const natural = (a, b) => String(a).localeCompare(String(b), undefined, { numeric: true });

// ---------- loading ----------
export function loadDump(file) {
  const j = JSON.parse(fs.readFileSync(file, 'utf8'));
  const d = j && j.value && j.value.board ? j.value : j;
  if (!d || !d.board || d.units !== 'mm') throw new Error(`${file} is not a pcb-dump (no board / units mm): run \`eda.mjs run pcb-dump --step pcb-dump\` first`);
  return d;
}

// Newest NNN-*pcb-dump*.json evidence (highest number) that holds a good dump.
export function findLatestDump(workdir) {
  const dir = path.join(workdir, '.easyeda-cli', 'evidence');
  let files = [];
  try { files = fs.readdirSync(dir).filter((f) => /^\d+-.*pcb-dump.*\.json$/i.test(f)); } catch { return null; }
  files.sort((a, b) => parseInt(b, 10) - parseInt(a, 10));
  for (const f of files) {
    try { const j = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8')); if (j.ok !== false && j.value && j.value.ok && j.value.board) return path.join(dir, f); } catch { /* next */ }
  }
  return null;
}

// ---------- geometry ----------
const boxGap = (a, b) => Math.hypot(Math.max(a[0] - b[2], b[0] - a[2], 0), Math.max(a[1] - b[3], b[1] - a[3], 0));
const boxHit = (a, b) => !(a[2] < b[0] || a[0] > b[2] || a[3] < b[1] || a[1] > b[3]);
function inPoly(pts, x, y) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i]; const [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function polyArea(pts) { let a = 0; for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) a += pts[j][0] * pts[i][1] - pts[i][0] * pts[j][1]; return Math.abs(a) / 2; }
function arcLen(t) {
  const chord = Math.hypot(t.x2 - t.x1, t.y2 - t.y1); const a = Math.abs(t.angle || 0) * Math.PI / 180;
  const s = Math.sin(a / 2);
  return a > 1e-9 && Math.abs(s) > 1e-9 ? chord / (2 * s) * a : chord;
}
const partBox = (p) => p.padBox || p.bbox || [p.x, p.y, p.x, p.y];
const hasTht = (p) => (p.pads || []).some((q) => q.layer === 12 || q.hole > 0);
export function shortFp(fp) {
  if (!fp) return '-';
  const t = String(fp).split('_');
  let s = t[0];
  if (s.length < 5 && t[1]) s += '_' + t[1];
  return s.length > 16 ? s.slice(0, 15) + '~' : s;
}
function parseRegion(s) {
  if (!s) return null;
  const v = (Array.isArray(s) ? s : String(s).split(',')).map(Number);
  if (v.length !== 4 || !v.every(Number.isFinite)) throw new Error('--region must be x0,y0,x1,y1 in mm');
  return [Math.min(v[0], v[2]), Math.min(v[1], v[3]), Math.max(v[0], v[2]), Math.max(v[1], v[3])];
}

// ---------- analysis (shared by text and tests) ----------
export function analyze(d, { clearance = CLEARANCE_MM } = {}) {
  const parts = (d.parts || []).slice().sort((a, b) => natural(a.ref, b.ref));
  const B = d.board || {};
  const hasBoard = B.w > 0 && B.h > 0;
  const outline = Array.isArray(B.outline) && B.outline.length >= 3 ? B.outline : null;
  const rows = parts.map((p) => {
    const b = partBox(p);
    const near = parts.filter((o) => o !== p).map((o) => ({ ref: o.ref, gap: r2(boxGap(b, partBox(o))) })).sort((x, y) => x.gap - y.gap).slice(0, 2);
    const edge = hasBoard ? r2(Math.min(b[0], b[1], B.w - b[2], B.h - b[3])) : null;
    let outside = false;
    if (hasBoard) {
      outside = edge < 0;
      if (!outside && outline) outside = [[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]].some(([x, y]) => !inPoly(outline, x, y));
    }
    return { ref: p.ref, fp: shortFp(p.fp), x: p.x, y: p.y, rot: p.rot, side: p.side || 'top', locked: !!p.locked, w: r2(b[2] - b[0]), h: r2(b[3] - b[1]), box: b, near, edge, outside, pads: (p.pads || []).length };
  });
  const overlaps = [];
  for (let i = 0; i < parts.length; i++) for (let j = i + 1; j < parts.length; j++) {
    const a = parts[i]; const b = parts[j];
    if ((a.side || 'top') !== (b.side || 'top') && !hasTht(a) && !hasTht(b)) continue;
    const gap = boxGap(partBox(a), partBox(b));
    if (gap < clearance - 1e-9) overlaps.push({ a: a.ref, b: b.ref, gap: r2(gap) });
  }
  const names = new Set(d.nets || []);
  const nets = {};
  const net = (n) => { if (!n) return null; names.add(n); return (nets[n] = nets[n] || { net: n, pads: 0, refs: [], len: {}, total: 0, vias: 0, unrouted: 0, segs: 0 }); };
  for (const n of names) net(n);
  for (const p of parts) for (const q of p.pads || []) { const e = net(q.net); if (e) { e.pads++; if (e.refs.length < 40) e.refs.push(p.ref + '.' + q.num); } }
  for (const t of d.tracks || []) { const e = net(t.net); if (e) { const l = Math.hypot(t.x2 - t.x1, t.y2 - t.y1); e.len[t.layer] = (e.len[t.layer] || 0) + l; e.total += l; e.segs++; } }
  for (const t of d.arcs || []) { const e = net(t.net); if (e) { const l = arcLen(t); e.len[t.layer] = (e.len[t.layer] || 0) + l; e.total += l; e.segs++; } }
  for (const v of d.vias || []) { const e = net(v.net); if (e) e.vias++; }
  for (const r of d.ratlines || []) { const e = net(r.net); if (e) e.unrouted++; }
  const padArea = rows.reduce((s, r) => s + r.w * r.h, 0);
  const boardArea = hasBoard ? (outline ? polyArea(outline) : B.w * B.h) : null;
  return {
    board: { w: B.w ?? null, h: B.h ?? null, area: boardArea ? r2(boardArea) : null, holes: (B.holes || []).length },
    rows, overlaps, outside: rows.filter((r) => r.outside).map((r) => r.ref),
    nets: Object.values(nets).sort((a, b) => b.pads - a.pads || natural(a.net, b.net)),
    unrouted: d.unrouted ?? (d.ratlines ? d.ratlines.length : null),
    utilisation: boardArea ? r1(100 * padArea / boardArea) : null,
    counts: { parts: parts.length, top: rows.filter((r) => r.side !== 'bottom').length, bottom: rows.filter((r) => r.side === 'bottom').length, pads: rows.reduce((s, r) => s + r.pads, 0), tracks: (d.tracks || []).length + (d.arcs || []).length, vias: (d.vias || []).length, stitch: (d.vias || []).filter((v) => v.type === 2).length, pours: (d.pours || []).length, keepouts: (d.keepouts || []).length },
  };
}

// ---------- text summary ----------
export function textSummary(d, opt = {}) {
  const a = analyze(d, opt);
  const region = parseRegion(opt.region);
  const T = [];
  const c = a.counts;
  T.push(`board ${a.board.w === null ? 'NO OUTLINE' : a.board.w + ' x ' + a.board.h + ' mm'}${d.pcb ? ' (' + d.pcb + ')' : ''}; frame: outline lower-left, X right, Y up, mm; ${a.board.holes} holes`);
  T.push(`${c.parts} parts (${c.top} top, ${c.bottom} bottom), ${c.pads} pads, ${a.nets.length} nets, ${c.tracks} track segs, ${c.vias} vias (${c.stitch} stitching), ${c.pours} pours, ${c.keepouts} keep-outs`);
  T.push(`unrouted ${a.unrouted === null ? 'n/a' : a.unrouted}; DRC ${d.drc ? d.drc.state + ' (' + (d.drc.total ?? d.drc.violations.length) + ' violations)' : 'not in dump'}; utilisation ${a.utilisation === null ? 'n/a' : a.utilisation + '%'} (pad boxes / board area)`);
  if (d.filter) T.push('dump filter: ' + JSON.stringify(d.filter) + ' (lengths and counts cover the filtered copper only)');
  for (const p of d.pours || []) T.push(`pour ${p.name || p.id}: ${p.net} L${p.layer}${p.fills ? ' ' + p.fills.length + ' fill rings' : ''}`);
  let rows = a.rows;
  if (region) { rows = rows.filter((r) => boxHit(r.box, region)); T.push(`region ${region.join(',')}: ${rows.length} of ${a.rows.length} parts`); }
  if (opt.net) T.push(`net ${opt.net}: parts with a pad on it are marked *`);
  const onNet = new Set(); if (opt.net) for (const p of d.parts || []) if ((p.pads || []).some((q) => q.net === opt.net)) onNet.add(p.ref);
  T.push('');
  T.push('PART   footprint        x      y      rot side size(mm)     edge   nearest (gap mm)');
  for (const r of rows) {
    T.push(`${(r.ref + (onNet.has(r.ref) ? '*' : '')).padEnd(6)} ${r.fp.padEnd(16)} ${String(r2(r.x)).padStart(6)} ${String(r2(r.y)).padStart(6)} ${String(r1(r.rot)).padStart(5)} ${(r.side === 'bottom' ? 'bot' : 'top').padEnd(4)} ${(r.w + 'x' + r.h).padEnd(12)} ${String(r.edge ?? '-').padStart(6)}  ${r.near.map((n) => n.ref + ' ' + n.gap).join(', ')}${r.locked ? '  [locked]' : ''}${r.outside ? '  [OUTSIDE]' : ''}`);
  }
  T.push('');
  T.push(`overlaps (pad box gap < ${opt.clearance ?? CLEARANCE_MM} mm): ${a.overlaps.length ? a.overlaps.map((o) => `${o.a}/${o.b} ${o.gap}`).join(', ') : 'none'}`);
  T.push(`outside board: ${a.board.w === null ? 'n/a (no outline)' : a.outside.length ? a.outside.join(', ') : 'none'}`);
  T.push('');
  const layerName = (l) => (l === 1 ? 'top' : l === 2 ? 'bot' : 'L' + l);
  const layers = [...new Set([...(d.tracks || []), ...(d.arcs || [])].map((t) => t.layer))].sort((x, y) => x - y);
  T.push(`NET          pads  len mm (${layers.map(layerName).join('/') || '-'})  vias unrouted  pads`);
  for (const n of a.nets) {
    if (opt.net && n.net !== opt.net) continue;
    const len = layers.length ? layers.map((l) => r2(n.len[l] || 0)).join('/') : '0';
    T.push(`${n.net.padEnd(12)} ${String(n.pads).padStart(4)}  ${len.padEnd(16)} ${String(n.vias).padStart(4)} ${String(n.unrouted).padStart(8)}  ${n.refs.slice(0, 8).join(' ')}${n.pads > 8 ? ' +' + (n.pads - 8) : ''}`);
  }
  if (d.drc && d.drc.violations && d.drc.violations.length) {
    T.push('');
    T.push('DRC violations (first 20):');
    d.drc.violations.slice(0, 20).forEach((v, i) => T.push(`${String(i + 1).padStart(2)} ${v.rule || v.type || '?'} at ${v.x},${v.y}${v.why ? ': ' + String(v.why).slice(0, 100) : ''}`));
  }
  if (d.drc && d.drc.error) T.push('DRC error: ' + d.drc.error);
  if (opt.ascii) { T.push(''); T.push(asciiMap(d, opt)); }
  return T.join('\n');
}

// ---------- ASCII map ----------
// One character per cell: part pad boxes by key, tracks - (top) = (bottom) ~ (inner), * via, + stitching via,
// O hole, x ratline end, ! DRC violation. Later items overwrite earlier ones.
export function asciiMap(d, opt = {}) {
  const region = parseRegion(opt.region);
  const B = d.board || {};
  const ext = region || extent(d, false);
  let cell = Number(opt.cell) > 0 ? Number(opt.cell) : 1;
  while ((ext[2] - ext[0]) / cell > 200) cell *= 2;
  const W = Math.max(1, Math.ceil((ext[2] - ext[0]) / cell - 1e-9)); const H = Math.max(1, Math.ceil((ext[3] - ext[1]) / cell - 1e-9));
  const g = Array.from({ length: H }, () => Array(W).fill(' '));
  const put = (x, y, ch) => { const cx = Math.floor((x - ext[0]) / cell + 2e-3); const cy = Math.floor((y - ext[1]) / cell + 2e-3); if (cx >= 0 && cx < W && cy >= 0 && cy < H) g[cy][cx] = ch; };
  const outline = Array.isArray(B.outline) && B.outline.length >= 3 ? B.outline : null;
  for (let cy = 0; cy < H; cy++) for (let cx = 0; cx < W; cx++) {
    const x = ext[0] + (cx + 0.5) * cell; const y = ext[1] + (cy + 0.5) * cell;
    const inside = outline ? inPoly(outline, x, y) : (B.w > 0 ? x >= 0 && x <= B.w && y >= 0 && y <= B.h : true);
    if (inside) g[cy][cx] = '.';
  }
  const line = (t, ch) => { const n = Math.ceil(Math.hypot(t.x2 - t.x1, t.y2 - t.y1) / (cell / 2)) || 1; for (let i = 0; i <= n; i++) put(t.x1 + (t.x2 - t.x1) * i / n, t.y1 + (t.y2 - t.y1) * i / n, ch); };
  const tch = (l) => (l === 2 ? '=' : l === 1 ? '-' : '~');
  const copper = [...(d.tracks || []), ...(d.arcs || [])].filter((t) => !opt.net || t.net === opt.net);
  for (const t of copper.filter((t) => t.layer !== 1)) line(t, tch(t.layer));
  for (const t of copper.filter((t) => t.layer === 1)) line(t, tch(1));
  const KEYS = '123456789ABCDEFGHIJKLMNPQRSTUVWXYZabcdefghijklmnopqrstuvwyz';
  const parts = (d.parts || []).slice().sort((a, b) => natural(a.ref, b.ref));
  const legend = [];
  parts.forEach((p, i) => {
    const ch = KEYS[i] || '#'; const b = partBox(p);
    if (region && !boxHit(b, region)) return;
    legend.push(ch + '=' + p.ref);
    for (let y = b[1]; y <= b[3] + 1e-6; y += cell / 2) for (let x = b[0]; x <= b[2] + 1e-6; x += cell / 2) put(x, y, ch);
  });
  for (const h of B.holes || []) put(h.x, h.y, 'O');
  for (const v of d.vias || []) if (!opt.net || v.net === opt.net) put(v.x, v.y, v.type === 2 ? '+' : '*');
  for (const r of d.ratlines || []) if (!opt.net || r.net === opt.net) { put(r.x1, r.y1, 'x'); put(r.x2, r.y2, 'x'); }
  for (const v of (d.drc && d.drc.violations) || []) if (Number.isFinite(v.x)) put(v.x, v.y, '!');
  const lab = (v) => String(Math.round(v * 10) / 10);
  const yw = Math.max(...[ext[1], ext[1] + (H - 1) * cell].map((v) => lab(v).length));
  const rows = g.map((r, i) => lab(ext[1] + i * cell).padStart(yw) + ' ' + r.join('').replace(/\s+$/, '')).reverse();
  let axis = ''; // x labels every 5 cells
  for (let cx = 0; cx < W; cx++) { if (cx % 5 === 0 && axis.length <= cx) axis = axis.padEnd(cx) + lab(ext[0] + cx * cell); }
  return rows.join('\n') + '\n' + ' '.repeat(yw + 1) + axis + '  (x mm)\n'
    + `cell ${cell} mm; y label = lower edge of the row; parts ${legend.join(' ') || '-'}${parts.length > KEYS.length ? ' (#: more parts than keys)' : ''}\n`
    + `- top track, = bottom track, ~ inner, * via, + stitching via, O hole, x unrouted end, ! DRC, . board${opt.net ? '; copper of net ' + opt.net + ' only' : ''}`;
}

// Extent of everything worth showing (board outline, parts, copper), mm.
function extent(d, withMargin) {
  const b = [Infinity, Infinity, -Infinity, -Infinity];
  const add = (x, y) => { if (Number.isFinite(x) && Number.isFinite(y)) { b[0] = Math.min(b[0], x); b[1] = Math.min(b[1], y); b[2] = Math.max(b[2], x); b[3] = Math.max(b[3], y); } };
  const B = d.board || {};
  if (B.w > 0 && B.h > 0) { add(0, 0); add(B.w, B.h); }
  for (const p of B.outline || []) add(p[0], p[1]);
  for (const p of d.parts || []) { const x = partBox(p); add(x[0], x[1]); add(x[2], x[3]); }
  for (const t of [...(d.tracks || []), ...(d.arcs || []), ...(d.ratlines || [])]) { add(t.x1, t.y1); add(t.x2, t.y2); }
  for (const v of d.vias || []) add(v.x, v.y);
  if (b[0] === Infinity) return [0, 0, 10, 10];
  const m = withMargin ? 1 : 0;
  return [b[0] - m, b[1] - m, b[2] + m, b[3] + m];
}

// ---------- SVG ----------
const COL = {
  bg: '#111', grid: '#2c2c2c', gridText: '#999', outline: '#d0d', hole: '#888', top: '#e2413b', bottom: '#3b6cff', inner: '#3aa655',
  padTop: '#ff8f87', padBottom: '#8fb0ff', padMulti: '#d8b84a', padNoNet: '#7a5552', box: '#fc0', boxBottom: '#6cf', label: '#fff', silk: '#f0f0a0',
  via: '#fff', stitch: '#0c8', rat: '#ffe600', drc: '#ff2bd6', keepout: '#f80', hi: '#ffd400', dim: '#4a4a4a',
};

export function renderSvg(d, opt = {}) {
  const view = opt.view || 'all';
  if (!VIEWS.includes(view)) throw new Error(`unknown view "${view}" (have: ${VIEWS.join(', ')})`);
  const px = Math.max(200, Math.min(4096, Number(opt.px) || 700));
  const region = parseRegion(opt.region);
  const hi = opt.net || null;
  const B = d.board || {};
  const E = region || extent(d, true);
  const wmm = Math.max(E[2] - E[0], 0.1); const hmm = Math.max(E[3] - E[1], 0.1);
  const ML = 26; const MB = 14; const MT = 13; const MR = 4;
  const S = (px - ML - MR) / wmm;
  const PW = r1(wmm * S); const PH = r1(hmm * S);
  const W = Math.round(ML + PW + MR); const H = Math.round(MT + PH + MB);
  const X = (x) => r1(ML + (x - E[0]) * S); const Y = (y) => r1(MT + (E[3] - y) * S);
  const vis = (x0, y0, x1, y1) => !(Math.max(x0, x1) < E[0] || Math.min(x0, x1) > E[2] || Math.max(y0, y1) < E[1] || Math.min(y0, y1) > E[3]);
  const showLayer = (l) => (view === 'top' ? l === 1 : view === 'bottom' ? l === 2 : true);
  const showSide = (side) => (view === 'top' ? side !== 'bottom' : view === 'bottom' ? side === 'bottom' : true);
  const showCu = view === 'all' || view === 'top' || view === 'bottom' || view === 'drc';
  const showRat = view !== 'drc';
  const dimAll = view === 'drc';
  const layerCol = (l) => (l === 1 ? COL.top : l === 2 ? COL.bottom : COL.inner);
  const netCol = (net, base) => (dimAll ? COL.dim : hi ? (net === hi ? COL.hi : COL.dim) : base);
  const pathOf = (pts) => 'M' + pts.map((p) => X(p[0]) + ' ' + Y(p[1])).join('L') + 'Z';
  const o = [];
  const title = `${d.pcb || 'PCB'} ${B.w ?? '?'}x${B.h ?? '?'} mm  view=${view}${hi ? '  net=' + hi : ''}${region ? '  region=' + region.join(',') : ''}${view === 'bottom' ? '  (seen from the top, not mirrored)' : ''}`;
  o.push(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" font-family="Helvetica,Arial,sans-serif" font-size="9">`);
  o.push(`<title>${esc(title)}</title><rect width="${W}" height="${H}" fill="${COL.bg}"/>`);
  // grid, mm labelled
  let step = 5; if (wmm > 150 || hmm > 150) step = 10; if (Math.max(wmm, hmm) > 400) step = 50; if (Math.max(wmm, hmm) <= 12) step = 1;
  let grid = ''; let labels = '';
  for (let gx = Math.ceil(E[0] / step - 1e-9) * step; gx <= E[2] + 1e-9; gx += step) { grid += `M${X(gx)} ${MT}V${r1(MT + PH)}`; labels += `<text x="${X(gx)}" y="${r1(MT + PH + 10)}" text-anchor="middle">${r1(gx)}</text>`; }
  for (let gy = Math.ceil(E[1] / step - 1e-9) * step; gy <= E[3] + 1e-9; gy += step) { grid += `M${ML} ${Y(gy)}H${r1(ML + PW)}`; labels += `<text x="${ML - 3}" y="${r1(Y(gy) + 3)}" text-anchor="end">${r1(gy)}</text>`; }
  o.push(`<path id="grid" d="${grid}" stroke="${COL.grid}" stroke-width=".5" fill="none"/>`);
  o.push('<g id="plot">');

  // pours: fill rings when the dump has them, else the pour boundary
  if (showCu) for (const p of d.pours || []) {
    if (!showLayer(p.layer)) continue;
    const c = netCol(p.net, layerCol(p.layer));
    if (p.fills && p.fills.length) o.push(`<path class="pour" d="${p.fills.filter((r) => r.length >= 3).map(pathOf).join('')}" fill="${c}" fill-rule="evenodd" opacity="${hi && p.net === hi ? 0.3 : 0.16}"/>`);
    else if (p.poly && p.poly.length >= 3) o.push(`<path class="pour" d="${pathOf(p.poly)}" fill="none" stroke="${c}" stroke-width="1" stroke-dasharray="6 3" opacity=".6"/>`);
  }
  for (const k of d.keepouts || []) if (k.poly && k.poly.length >= 3 && showLayer(k.layer)) o.push(`<path class="keepout" d="${pathOf(k.poly)}" fill="${COL.keepout}" fill-opacity=".08" stroke="${COL.keepout}" stroke-width="1" stroke-dasharray="3 2"/>`);
  // outline + holes
  if (Array.isArray(B.outline) && B.outline.length >= 3) o.push(`<path id="outline" d="${pathOf(B.outline)}" fill="none" stroke="${COL.outline}" stroke-width="1.5"/>`);
  else if (B.w > 0) o.push(`<rect id="outline" x="${X(0)}" y="${Y(B.h)}" width="${r1(B.w * S)}" height="${r1(B.h * S)}" fill="none" stroke="${COL.outline}" stroke-width="1.5"/>`);
  for (const h of B.holes || []) if (vis(h.x, h.y, h.x, h.y)) o.push(`<circle class="hole" cx="${X(h.x)}" cy="${Y(h.y)}" r="${r1(Math.max(h.d / 2 * S, 2))}" fill="#000" stroke="${COL.hole}"/>`);

  // copper tracks, bottom first
  if (showCu) {
    const segs = [...(d.tracks || []).map((t) => ({ ...t, arc: false })), ...(d.arcs || []).map((t) => ({ ...t, arc: true }))].filter((t) => showLayer(t.layer) && vis(t.x1, t.y1, t.x2, t.y2));
    const order = (t) => (hi && t.net === hi ? 100 : 0) + (t.layer === 1 ? 3 : t.layer === 2 ? 1 : 2);
    segs.sort((a, b) => order(a) - order(b));
    for (const t of segs) {
      let dpath = `M${X(t.x1)} ${Y(t.y1)}L${X(t.x2)} ${Y(t.y2)}`;
      if (t.arc && t.angle) {
        const a = Math.abs(t.angle) * Math.PI / 180; const chord = Math.hypot(t.x2 - t.x1, t.y2 - t.y1); const s = Math.sin(a / 2);
        if (Math.abs(s) > 1e-6) { const r = r1(chord / (2 * s) * S); dpath = `M${X(t.x1)} ${Y(t.y1)}A${r} ${r} 0 ${Math.abs(t.angle) > 180 ? 1 : 0} ${t.angle > 0 ? 0 : 1} ${X(t.x2)} ${Y(t.y2)}`; }
      }
      o.push(`<path class="trk" data-net="${esc(t.net)}" d="${dpath}" stroke="${netCol(t.net, layerCol(t.layer))}" stroke-width="${r1(Math.max(t.w * S, 1.2))}" stroke-linecap="round" fill="none" opacity=".85"/>`);
    }
  }

  // pads and part boxes
  const boxes = []; // [x0,y0,x1,y1] px, for label collision
  const parts = (d.parts || []).filter((p) => showSide(p.side) && vis(...partBox(p))).sort((a, b) => natural(a.ref, b.ref));
  for (const p of parts) {
    for (const q of p.pads || []) {
      const base = !q.net ? COL.padNoNet : q.layer === 12 ? COL.padMulti : q.layer === 2 ? COL.padBottom : COL.padTop;
      const f = dimAll ? '#666' : hi ? (q.net === hi ? COL.hi : '#666') : base;
      const at = `class="pad" data-net="${esc(q.net || '')}" fill="${f}"`;
      if (q.poly && q.poly.length >= 3) o.push(`<path ${at} d="${pathOf(q.poly)}"/>`);
      else {
        const quarter = Math.abs(((q.rot % 180) + 180) % 180 - 90) < 0.01; const straight = quarter || Math.abs(((q.rot % 180) + 180) % 180) < 0.01 || Math.abs(((q.rot % 180) + 180) % 180 - 180) < 0.01;
        const w = quarter ? q.h : q.w; const h = quarter ? q.w : q.h;
        const round = q.shape === 'OVAL' || q.shape === 'ELLIPSE' ? ` rx="${r1(Math.min(w, h) / 2 * S)}"` : '';
        const tf = straight ? '' : ` transform="rotate(${r1(-q.rot)} ${X(q.x)} ${Y(q.y)})"`;
        o.push(`<rect ${at} x="${X(q.x - w / 2)}" y="${Y(q.y + h / 2)}" width="${r1(Math.max(w * S, 1))}" height="${r1(Math.max(h * S, 1))}"${round}${tf}/>`);
        if (q.hole > 0) o.push(`<circle cx="${X(q.x)}" cy="${Y(q.y)}" r="${r1(Math.max(Math.min(q.hole, Math.min(w, h) * 0.8) / 2 * S, 0.8))}" fill="#000"/>`);
      }
    }
    const b = partBox(p); const m = CLEARANCE_MM / 2;
    const bx = [X(b[0] - m), Y(b[3] + m), X(b[2] + m), Y(b[1] - m)];
    boxes.push({ ref: p.ref, bx, p });
    const onNet = hi && (p.pads || []).some((q) => q.net === hi);
    o.push(`<rect class="part" data-ref="${esc(p.ref)}" x="${bx[0]}" y="${bx[1]}" width="${r1(bx[2] - bx[0])}" height="${r1(bx[3] - bx[1])}" fill="none" stroke="${dimAll || (hi && !onNet) ? '#777' : p.side === 'bottom' ? COL.boxBottom : COL.box}" stroke-width="1"${p.side === 'bottom' ? ' stroke-dasharray="4 2"' : ''}/>`);
  }

  // silkscreen designator boxes (pcb-dump include "silk"): dashed, so placed labels can be checked here
  for (const t of d.silk || []) if (t.box && vis(...t.box) && showSide(t.layer === 4 ? 'bottom' : 'top')) o.push(`<rect class="silk" data-ref="${esc(t.ref)}" x="${X(t.box[0])}" y="${Y(t.box[3])}" width="${r1((t.box[2] - t.box[0]) * S)}" height="${r1((t.box[3] - t.box[1]) * S)}" fill="none" stroke="${COL.silk}" stroke-width="1" stroke-dasharray="2 2"/>`);

  // vias
  if (showCu) for (const v of d.vias || []) if (vis(v.x, v.y, v.x, v.y)) o.push(`<circle class="via" data-net="${esc(v.net)}" cx="${X(v.x)}" cy="${Y(v.y)}" r="${r1(Math.max(v.d / 2 * S, 2.5))}" fill="${netCol(v.net, v.type === 2 ? COL.stitch : COL.via)}" stroke="#000"/>`);
  // unrouted connections
  if (showRat) for (const r of d.ratlines || []) if (vis(r.x1, r.y1, r.x2, r.y2)) o.push(`<path class="rat" data-net="${esc(r.net)}" d="M${X(r.x1)} ${Y(r.y1)}L${X(r.x2)} ${Y(r.y2)}" stroke="${hi ? (r.net === hi ? COL.hi : COL.dim) : COL.rat}" stroke-width="${view === 'ratlines' ? 1.4 : 0.9}" stroke-dasharray="4 3" fill="none"/>`);

  // designators: inside the box when it fits, else beside it where nothing else is
  const taken = boxes.map((b) => ({ ref: b.ref, bx: b.bx }));
  const hit = (a, b) => !(a[2] <= b[0] || a[0] >= b[2] || a[3] <= b[1] || a[1] >= b[3]);
  const texts = [];
  for (const { ref, bx, p } of boxes) {
    const fs_ = 10; const tw = ref.length * 6.1 + 2; const th = fs_ + 1;
    const cx = (bx[0] + bx[2]) / 2; const cy = (bx[1] + bx[3]) / 2;
    const cand = [];
    if (bx[2] - bx[0] >= tw + 2 && bx[3] - bx[1] >= th + 2) cand.push({ r: [cx - tw / 2, cy - th / 2, cx + tw / 2, cy + th / 2], inside: true });
    cand.push({ r: [cx - tw / 2, bx[1] - th - 1, cx + tw / 2, bx[1] - 1] }, { r: [cx - tw / 2, bx[3] + 1, cx + tw / 2, bx[3] + th + 1] },
      { r: [bx[2] + 2, cy - th / 2, bx[2] + 2 + tw, cy + th / 2] }, { r: [bx[0] - 2 - tw, cy - th / 2, bx[0] - 2, cy + th / 2] });
    const inPlot = (c) => c.r[0] >= ML && c.r[2] <= ML + PW && c.r[1] >= MT && c.r[3] <= MT + PH;
    // inside its own box a label only has to miss other labels; outside it must miss other boxes too
    const free = (c) => inPlot(c) && !taken.some((t) => t.ref !== ref && (t.label || !c.inside) && hit(c.r, t.bx));
    const pick = cand.find(free) || cand[0];
    taken.push({ ref, bx: pick.r, label: true });
    const onNet = hi && (p.pads || []).some((q) => q.net === hi);
    // a dark plate instead of a text halo: MuPDF paints a text stroke over the fill
    texts.push(`<rect x="${r1(pick.r[0])}" y="${r1(pick.r[1])}" width="${r1(tw)}" height="${th}" fill="#000" opacity=".55"/><text class="ref" x="${r1((pick.r[0] + pick.r[2]) / 2)}" y="${r1(pick.r[3] - 2)}" text-anchor="middle" font-size="${fs_}" font-weight="bold" fill="${dimAll || (hi && !onNet) ? '#aaa' : COL.label}">${esc(ref)}</text>`);
  }
  o.push(texts.join(''));

  // DRC markers
  if (d.drc && d.drc.violations && (view === 'drc' || view === 'all')) d.drc.violations.forEach((v, i) => {
    if (!Number.isFinite(v.x) || !Number.isFinite(v.y) || !vis(v.x, v.y, v.x, v.y)) return;
    o.push(`<circle class="drc" cx="${X(v.x)}" cy="${Y(v.y)}" r="7" fill="none" stroke="${COL.drc}" stroke-width="2"/><text x="${r1(X(v.x) + 9)}" y="${r1(Y(v.y) + 3)}" fill="${COL.drc}" font-weight="bold">${i + 1}</text>`);
  });
  // margins are masked instead of clipped (MuPDF ignores clip-path here), then the axis labels go on top
  o.push('</g>');
  o.push(`<path id="mask" fill="${COL.bg}" d="M0 0H${W}V${MT}H0ZM0 ${r1(MT + PH)}H${W}V${H}H0ZM0 0H${ML}V${H}H0ZM${r1(ML + PW)} 0H${W}V${H}H${r1(ML + PW)}Z"/>`);
  o.push(`<g fill="${COL.gridText}">${labels}<text x="${ML}" y="9">${esc(title)}</text></g>`);
  o.push('</svg>');
  return { svg: o.join('\n'), width: W, height: H, title };
}

// ---------- PNG ----------
function pngSize(file) {
  try { const b = fs.readFileSync(file); if (b.length > 24 && b.toString('latin1', 1, 4) === 'PNG') return [b.readUInt32BE(16), b.readUInt32BE(20)]; } catch { /* none */ }
  return null;
}
const PY = 'import sys,pymupdf\nd=pymupdf.open(sys.argv[1])\nd[0].get_pixmap(matrix=pymupdf.Matrix(1,1),alpha=False).save(sys.argv[2])\n';

// SVG file -> PNG file. Tries PyMuPDF, then Edge/Chrome headless. Returns {ok, method} or {ok:false, tried}.
export function svgToPng(svgFile, pngFile, { width, height, env = process.env } = {}) {
  const tried = [];
  const skip = new Set(String(env.EASYEDA_VIEW_SKIP || '').split(',').filter(Boolean)); // tests: "pymupdf,browser"
  const good = () => { const s = pngSize(pngFile); return s && s[0] > 0; };
  try { fs.rmSync(pngFile, { force: true }); } catch { /* fine */ }
  if (!skip.has('pymupdf')) {
    for (const py of [env.EASYEDA_PYTHON, 'python', 'python3', 'py'].filter(Boolean)) {
      const r = spawnSync(py, ['-c', PY, svgFile, pngFile], { encoding: 'utf8', windowsHide: true, timeout: 60000 });
      if (!r.error && r.status === 0 && good()) return { ok: true, method: 'pymupdf' };
      tried.push(`${py}: ${r.error ? r.error.code : String(r.stderr || '').trim().split('\n').pop().slice(0, 120) || 'exit ' + r.status}`);
    }
  }
  if (!skip.has('browser')) {
    const pf = env['ProgramFiles'] || 'C:/Program Files'; const pf86 = env['ProgramFiles(x86)'] || 'C:/Program Files (x86)';
    const bins = process.platform === 'win32'
      ? [`${pf86}/Microsoft/Edge/Application/msedge.exe`, `${pf}/Microsoft/Edge/Application/msedge.exe`, `${pf}/Google/Chrome/Application/chrome.exe`, `${pf86}/Google/Chrome/Application/chrome.exe`]
      : process.platform === 'darwin'
        ? ['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge']
        : ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/microsoft-edge'];
    for (const bin of bins) {
      if (!fs.existsSync(bin)) continue;
      const prof = path.join(os.tmpdir(), 'easyeda-cli-headless');
      const r = spawnSync(bin, ['--headless', '--disable-gpu', '--hide-scrollbars', `--user-data-dir=${prof}`, `--screenshot=${pngFile}`, `--window-size=${width},${height}`, pathToFileURL(svgFile).href], { encoding: 'utf8', windowsHide: true, timeout: 60000 });
      if (good()) return { ok: true, method: path.basename(bin).replace(/\.exe$/i, '') + ' headless' };
      tried.push(`${path.basename(bin)}: ${r.error ? r.error.code : 'no screenshot (exit ' + r.status + ')'}`);
    }
  }
  return { ok: false, tried };
}

// ---------- CLI ----------
const HELP = `view <text|ascii|svg|png> [--from <pcb-dump evidence.json> | --latest] [--view place|top|bottom|all|ratlines|drc]
     [--net NAME] [--region x0,y0,x1,y1 (mm)] [--px 700] [--cell 1] [--ascii] [--out FILE] [--workdir DIR]
  text   board size, part table, overlaps, parts outside, per-net length/vias, unrouted, utilisation (--ascii adds the map)
  ascii  character map, 1 mm cells (--cell)
  svg    drawing of the chosen view; png: the same, rasterised (PyMuPDF, else Edge/Chrome headless, else SVG only)
The dump comes from \`run pcb-dump --step pcb-dump\`; --latest (default) takes the newest one in the workdir.`;
const BOOL = new Set(['latest', 'ascii', 'help', 'quiet']);

export function viewCli(argv, { workdir: wd0, stdout = process.stdout, stderr = process.stderr } = {}) {
  const pos = []; const opt = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) { pos.push(a); continue; }
    const eq = a.indexOf('=');
    if (eq > 0) { opt[a.slice(2, eq)] = a.slice(eq + 1); continue; }
    const k = a.slice(2); const next = argv[i + 1];
    if (BOOL.has(k) || next === undefined || (next.startsWith('--') && !/^--?\d/.test(next))) opt[k] = true; else { opt[k] = next; i++; }
  }
  const mode = pos[0];
  if (opt.help || !mode) { stdout.write(HELP + '\n'); return mode || opt.help ? 0 : 4; }
  if (!MODES.includes(mode)) { stderr.write(`view: unknown mode "${mode}"\n${HELP}\n`); return 4; }
  const workdir = path.resolve(opt.workdir || wd0 || process.env.EASYEDA_CLI_WORKDIR || process.cwd());
  const view = opt.view === undefined ? 'all' : String(opt.view);
  if (!VIEWS.includes(view)) { stderr.write(`view: unknown --view "${view}" (have: ${VIEWS.join(', ')})\n`); return 4; }
  const out = (o, code) => { stdout.write(JSON.stringify(o) + '\n'); return code; };
  let region;
  try { region = parseRegion(opt.region === true ? '' : opt.region); } catch (e) { stderr.write(e.message + '\n'); return 4; }
  const from = opt.from && opt.from !== true ? path.resolve(String(opt.from)) : findLatestDump(workdir);
  if (!from) return out({ ok: false, error: `no pcb-dump evidence in ${fwd(path.join(workdir, '.easyeda-cli', 'evidence'))}: run \`eda.mjs run pcb-dump --step pcb-dump\` first, or pass --from` }, 2);
  let d;
  try { d = loadDump(from); } catch (e) { return out({ ok: false, error: e.message }, 2); }
  const net = opt.net && opt.net !== true ? String(opt.net) : undefined;
  if (net && !(d.nets || []).includes(net) && !(d.parts || []).some((p) => (p.pads || []).some((q) => q.net === net))) {
    return out({ ok: false, error: `net "${net}" is not in the dump (nets: ${(d.nets || []).slice(0, 40).join(', ')})` }, 2);
  }
  const o = { view, net, region, px: opt.px, cell: opt.cell, ascii: !!opt.ascii };
  const tag = [path.basename(from).replace(/\.json$/i, '').replace(/-?pcb-dump/i, '') || 'dump', mode === 'text' || mode === 'ascii' ? mode : view,
    net ? net.replace(/[^A-Za-z0-9+_-]/g, '_') : '', region ? 'r' + region.join('_') : ''].filter(Boolean).join('-');
  const dir = path.join(workdir, '.easyeda-cli', 'views');
  const target = (ext) => {
    const f = opt.out && opt.out !== true ? path.resolve(String(opt.out)) : path.join(dir, `${tag}.${ext}`);
    fs.mkdirSync(path.dirname(f), { recursive: true });
    return f;
  };
  try {
    if (mode === 'text' || mode === 'ascii') {
      const text = mode === 'text' ? textSummary(d, o) : asciiMap(d, o);
      const file = target('txt');
      fs.writeFileSync(file, text + '\n');
      if (!opt.quiet) stdout.write(text + '\n');
      return out({ ok: true, mode, file: fwd(file), bytes: Buffer.byteLength(text) + 1, lines: text.split('\n').length, from: fwd(from) }, 0);
    }
    const r = renderSvg(d, o);
    if (mode === 'svg') {
      const file = target('svg');
      fs.writeFileSync(file, r.svg);
      return out({ ok: true, mode, file: fwd(file), px: [r.width, r.height], bytes: Buffer.byteLength(r.svg), view, from: fwd(from) }, 0);
    }
    const png = target('png');
    const svgFile = png.replace(/\.png$/i, '') + '.svg';
    fs.writeFileSync(svgFile, r.svg);
    const c = svgToPng(svgFile, png, { width: r.width, height: r.height });
    if (!c.ok) return out({ ok: true, mode, file: fwd(svgFile), px: [r.width, r.height], bytes: Buffer.byteLength(r.svg), view, png: false, note: 'no PNG converter worked (PyMuPDF: `pip install pymupdf`; or Edge/Chrome): this is the SVG', tried: c.tried, from: fwd(from) }, 0);
    const size = pngSize(png);
    return out({ ok: true, mode, file: fwd(png), px: size, bytes: fs.statSync(png).size, view, method: c.method, svg: fwd(svgFile), approxTokens: size ? Math.round(size[0] * size[1] / 750) : undefined, from: fwd(from) }, 0);
  } catch (e) {
    return out({ ok: false, error: String(e && e.message || e) }, 2);
  }
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) process.exitCode = viewCli(process.argv.slice(2));
