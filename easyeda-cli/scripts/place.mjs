#!/usr/bin/env node
// place.mjs: automatic component placement for easyeda-cli. Zero dependencies, offline, deterministic.
//
// Input:  a pcb-dump (docs/dump-format.md, v1), or an evidence file whose `.value` is the dump.
// Output: JSON with `pcbOutlineArgs` and `pcbPlaceArgs`, ready for `run pcb-outline` and `run pcb-place`.
//
// Method
//   1. Model. Every part is brought into its own local frame (rotation 0, origin = component origin):
//      pad offsets = (pad - origin) rotated by -rot. A courtyard rectangle is derived (see COURTYARD RULE).
//   2. Classes. conn = connector (by --edge, designator J/P/CN/USB, or footprint name); two = 2-pad part
//      (satellite); ic = everything else (anchor). Connectors are edge parts unless `--edge REF:none`.
//   3. Satellites. Each 2-pad part is attached to the anchor pin it shares a signal net with (pour nets
//      such as GND do not count), placed beside that pin with the shared pad facing it. 2-pad parts that
//      only share a net with another 2-pad part are chained to it (R3 -> D1). Slot choice is greedy:
//      wire length to the pin + growth of the cluster's bounding box + a class policy (SLOT_POLICY).
//      The class policies are the "templates": connector pins get in-line parts, large ICs get in-line
//      decoupling, small regulators let the capacitors lie along the body.
//   4. Macros. An anchor with its satellites is one rigid macro. Parts left over are macros of one part.
//   5. Simulated annealing over the macros: position on the grid, 4 rotations, edge connectors slide
//      along their edge only. Several seeds, the best one is kept, then a greedy polish.
//   6. Verification from scratch (independent of the annealer's data): courtyard gap >= clearance,
//      inside the board with the edge margin, clear of mounting holes.
//   7. --auto-size: start area = sum(courtyard + clearance) / utilisation, whole millimetres, grow by
//      1 mm while the placement fails, then trim empty margins. Shrinking further is the job of the
//      route/DRC loop in the pcb-layout skill, which calls this again with --board.
//
// COURTYARD RULE (local frame, per side of the pad box):
//   conn: editor bbox, at most CONN_BODY_CAP beyond the pad box (cuts off far-away text). The bbox of a
//         connector is close to its body; the body often overhangs the pads on the mating side.
//   ic / two: a side the leads stick out of ("lead side": a pad touches the pad-box edge there with its
//         long axis across that edge) gets no margin. Other sides ("flanks") get bbox - SILK_TRIM,
//         at least FLANK_MIN, at most FLANK_CAP. Without a bbox: 0.1 mm (two) or 0.25 mm (ic).
//   The gap required between two courtyards is --clearance (default 0.25 mm).

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// Rotation sense of the editor in the Y-up board frame: +1 = a positive rotation turns the part
// counter-clockwise. Confirmed live on 4.1.128 for the top side (R0402: pad 2 at +x at 0 deg, +y at 90,
// -y at 270). Not confirmed for bottom-side parts. Re-check on a new editor version: place one part at
// 0 and at 90 and compare the pad positions in pcb-dump. Nothing else in this file depends on the sense.
export const ROT_SIGN = 1;

export const DEFAULTS = {
  clearance: 0.25,      // mm between courtyards
  grid: 0.25,           // mm, macro origins sit on this grid
  edgeMargin: 0.5,      // mm between a courtyard and the board edge (not for the flush side of an edge part)
  seeds: 8,
  seed: 1,
  aspect: 1.3,          // width / height for --auto-size
  util: 0.5,            // courtyard area / board area that --auto-size starts from
  holes: 0, holeD: 2.2, holeEdge: 1.2,   // hole inset from each edge = holeD / 2 + holeEdge
  holeClearance: 0.4,   // mm between a courtyard and the rim of a mounting hole
  corner: 1,            // outline corner radius handed to pcb-outline
  pourNets: ['GND'],
  trim: true,
};

// Cost weights of the annealer. Lengths in mm, areas in mm2.
export const WEIGHTS = {
  hpwl: 1,          // per mm of half-perimeter wire length, times the net weight
  powerNet: 2,      // default net weight of power nets (others 1, pour nets 0)
  hard: 1000,       // courtyards overlapping (area + 0.1 x depth)
  soft: 50,         // courtyards closer than the clearance
  outside: 200,     // courtyard beyond the board edge margin
  hole: 1000,       // courtyard inside a mounting-hole keep-out
  crossing: 3,      // per pair of crossing ratlines of different nets
  padExit: 1.5,     // per ratline end whose partner lies behind the pad's body side
  congestion: 5,    // per (ratlines over capacity) squared in a 2 mm cell
  compact: 1,       // per mm of (width + height) of the bounding box of all parts
};

// Slot policies ("templates"): extra cost in mm for a satellite lying along the anchor's edge
// (tangential) instead of pointing away from the pin (axial).
export const SLOT_POLICY = {
  conn: { tangential: 3 },     // USB-C + CC resistors: resistor in line with the pin, straight track
  icLarge: { tangential: 1.5 },// more than 8 pads: decoupling in line with the pin keeps the escape open
  icSmall: { tangential: 0 },  // LDO + capacitors: whichever keeps the block small
  chain: { tangential: 0 },    // part attached to the free pad of another 2-pad part
};
const CLUSTER_BBOX_WEIGHT = 1;   // slot search: cost per mm of cluster half-perimeter growth
const CHAIN_MAX_FANOUT = 3;          // a 2-pad part follows another one only over a net of up to 3 pads
const SLOT_REACH = 3;              // mm a satellite may slide along or move away from its slot
const CONN_BODY_CAP = 6, FLANK_CAP = 3, FLANK_MIN = 0.1, SILK_TRIM = 0.15;
const CONGESTION_CELL = 2, EPS = 1e-6, VERIFY_EPS = 0.006;

const CONN_REF = /^(J|P|CN|CON|USB)\d/i;
const CONN_FP = /(USB|TYPE-?C|HDR|HEADER|CONN|JST|FPC|FFC|SMA|RJ45|JACK|TERMINAL|SOCKET)/i;
const POWER_NET = /^(\+.*|\d+V\d*|V(CC|DD|BUS|IN|BAT|SYS|OUT|REF|PP)\w*|PWR\w*|VM)$/i;
const SIDE_NORMAL = { bottom: [0, -1], top: [0, 1], left: [-1, 0], right: [1, 0] };
const AUTO_SIDES = ['bottom', 'top', 'left', 'right'];

// ---------- geometry ----------
const COS_SIN = [[1, 0], [0, 1], [-1, 0], [0, -1]];
const norm360 = (d) => ((d % 360) + 360) % 360;
const r3 = (v) => { const r = Math.round(v * 1000) / 1000; return r === 0 ? 0 : r; };

export function rotXY(x, y, deg) {
  const a = ROT_SIGN * deg; const k = a / 90; let c; let s;
  if (Math.abs(k - Math.round(k)) < 1e-6) [c, s] = COS_SIN[((Math.round(k) % 4) + 4) % 4];
  else { const r = a * Math.PI / 180; c = Math.cos(r); s = Math.sin(r); }
  return [x * c - y * s, x * s + y * c];
}
function rotRect(b, deg) {
  const [ax, ay] = rotXY(b[0], b[1], deg); const [bx, by] = rotXY(b[2], b[3], deg);
  return [Math.min(ax, bx), Math.min(ay, by), Math.max(ax, bx), Math.max(ay, by)];
}
const shiftRect = (b, x, y) => [b[0] + x, b[1] + y, b[2] + x, b[3] + y];
const unionRect = (a, b) => (a ? [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])] : b.slice());
// Gap between two rectangles: > 0 apart, <= 0 overlapping (then it is minus the penetration depth).
function rectGap(a, b) {
  const dx = Math.max(a[0] - b[2], b[0] - a[2]); const dy = Math.max(a[1] - b[3], b[1] - a[3]);
  if (dx > 0 && dy > 0) return Math.hypot(dx, dy);
  return Math.max(dx, dy);
}
function rectCircleGap(b, cx, cy, r) {
  const px = Math.max(b[0], Math.min(cx, b[2])); const py = Math.max(b[1], Math.min(cy, b[3]));
  return Math.hypot(cx - px, cy - py) - r;
}
function segCross(a, b) {
  const d = (px, py, qx, qy, rx, ry) => (qx - px) * (ry - py) - (qy - py) * (rx - px);
  const d1 = d(b[0], b[1], b[2], b[3], a[0], a[1]); const d2 = d(b[0], b[1], b[2], b[3], a[2], a[3]);
  const d3 = d(a[0], a[1], a[2], a[3], b[0], b[1]); const d4 = d(a[0], a[1], a[2], a[3], b[2], b[3]);
  return ((d1 > EPS && d2 < -EPS) || (d1 < -EPS && d2 > EPS)) && ((d3 > EPS && d4 < -EPS) || (d3 < -EPS && d4 > EPS));
}
function mulberry32(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6D2B79F5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
const natCmp = (a, b) => a.localeCompare(b, 'en', { numeric: true });

// ---------- model ----------
function padBoxOf(pads) {
  let b = null;
  for (const d of pads) b = unionRect(b, [d.x - d.w / 2, d.y - d.h / 2, d.x + d.w / 2, d.y + d.h / 2]);
  return b;
}

function buildPart(p, o, warnings) {
  const rot = p.rot || 0;
  if (Math.abs(rot / 90 - Math.round(rot / 90)) > 1e-6) warnings.push(`${p.ref}: rotation ${rot} in the dump is not a multiple of 90; its boxes are approximate`);
  const raw = p.pads || [];
  // Pad rotation in the dump is absolute (it follows the part). Old dumps may give it relative to the
  // part: build both and keep the one that reproduces the dump's padBox.
  const mk = (absolute) => raw.map((d) => {
    const [x, y] = rotXY(d.x - p.x, d.y - p.y, -rot);
    let w = d.w > 0 ? d.w : 0.5; let h = d.h > 0 ? d.h : 0.5;
    const rel = (d.rot === undefined || d.rot === null) ? 0 : (absolute ? d.rot - rot : d.rot);
    if (Math.abs(Math.round(rel / 90)) % 2 === 1) [w, h] = [h, w];
    return { num: String(d.num), net: d.net || '', x, y, w, h, hole: d.hole || 0 };
  });
  let pads = mk(true);
  const given = Array.isArray(p.padBox) ? rotRect(shiftRect(p.padBox, -p.x, -p.y), -rot) : null;
  if (given && pads.length) {
    const err = (ps) => { const b = padBoxOf(ps); return b.reduce((s, v, i) => s + Math.abs(v - given[i]), 0); };
    const alt = mk(false);
    if (err(alt) + 0.02 < err(pads)) pads = alt;
  }
  const bbox = Array.isArray(p.bbox) ? rotRect(shiftRect(p.bbox, -p.x, -p.y), -rot) : null;
  const padBox = padBoxOf(pads) || given || bbox || [-0.5, -0.5, 0.5, 0.5];
  if (!pads.length) warnings.push(`${p.ref}: no pads in the dump; placed by its box, without nets`);

  const edgeOpt = o.edge[p.ref];
  let cls = 'ic';
  if (edgeOpt || CONN_REF.test(p.ref) || CONN_FP.test(p.fp || '')) cls = 'conn';
  else if (pads.length === 2) cls = 'two';

  // Outward direction of every pad (local frame): the side of the part a track leaves it from.
  const cx = (padBox[0] + padBox[2]) / 2; const cy = (padBox[1] + padBox[3]) / 2;
  const hx = Math.max((padBox[2] - padBox[0]) / 2, 1e-3); const hy = Math.max((padBox[3] - padBox[1]) / 2, 1e-3);
  pads.forEach((d, i) => {
    if (cls === 'two') {
      const t = pads[1 - i]; const dx = d.x - t.x; const dy = d.y - t.y;
      d.dir = Math.abs(dx) >= Math.abs(dy) ? [dx >= 0 ? 1 : -1, 0] : [0, dy >= 0 ? 1 : -1];
      return;
    }
    const cand = [
      { dir: [1, 0], dist: padBox[2] - (d.x + d.w / 2), along: d.w >= d.h * 1.2, rel: (d.x - cx) / hx },
      { dir: [-1, 0], dist: (d.x - d.w / 2) - padBox[0], along: d.w >= d.h * 1.2, rel: -(d.x - cx) / hx },
      { dir: [0, 1], dist: padBox[3] - (d.y + d.h / 2), along: d.h >= d.w * 1.2, rel: (d.y - cy) / hy },
      { dir: [0, -1], dist: (d.y - d.h / 2) - padBox[1], along: d.h >= d.w * 1.2, rel: -(d.y - cy) / hy },
    ];
    const min = Math.min(...cand.map((c) => c.dist));
    const near = cand.filter((c) => c.dist <= min + 0.05);
    near.sort((a, b) => (b.along - a.along) || (b.rel - a.rel));
    d.dir = near[0].dir; d.edgeDist = min;
  });

  // Courtyard, see COURTYARD RULE at the top of the file.
  const court = padBox.slice();
  const sides = [[0, -1, 'x'], [1, -1, 'y'], [2, 1, 'x'], [3, 1, 'y']];   // index, sign, axis
  for (const [i, sign, axis] of sides) {
    const ext = bbox ? Math.max(0, sign * (bbox[i] - padBox[i])) : null;
    let m;
    if (cls === 'conn') m = ext === null ? 0.5 : Math.min(ext, CONN_BODY_CAP);
    else {
      const lead = pads.some((d) => {
        const edge = axis === 'x' ? d.x + sign * d.w / 2 : d.y + sign * d.h / 2;
        if (Math.abs(edge - padBox[i]) > 0.05) return false;
        const long = axis === 'x' ? d.w : d.h; const short = axis === 'x' ? d.h : d.w;
        if (long >= short * 1.2) return true;
        if (short >= long * 1.2) return false;
        const rel = axis === 'x' ? (d.x - cx) / hx : (d.y - cy) / hy;
        return sign * rel > 0.5;
      });
      if (lead) m = 0;
      else if (ext === null) m = cls === 'two' ? 0.1 : 0.25;
      else m = Math.min(Math.max(ext - SILK_TRIM, FLANK_MIN), FLANK_CAP);
    }
    court[i] += sign * m;
  }
  return { ref: p.ref, fp: p.fp || '', side: p.side === 'bottom' ? 'bottom' : 'top', locked: !!p.locked, cls, pads, padBox, bbox, court,
    dump: { x: p.x, y: p.y, rot } };
}

export function buildModel(dump, options = {}) {
  const o = normaliseOptions(options);
  if (!dump || !Array.isArray(dump.parts) || !dump.parts.length) throw Object.assign(new Error('dump has no parts (need include: parts, pads)'), { code: 'BAD_DUMP' });
  const warnings = [];
  const parts = dump.parts.filter((p) => p && p.ref).map((p) => buildPart(p, o, warnings));
  const index = new Map(parts.map((p, i) => [p.ref, i]));
  const pour = new Set(o.pourNets);
  const nets = new Map();   // signal nets only: name -> [{ pi, di }]
  parts.forEach((p, pi) => p.pads.forEach((d, di) => {
    if (!d.net || pour.has(d.net)) return;
    if (!nets.has(d.net)) nets.set(d.net, []);
    nets.get(d.net).push({ pi, di });
  }));
  const weight = (name) => (o.weights[name] !== undefined ? o.weights[name] : POWER_NET.test(name) ? WEIGHTS.powerNet : 1);
  if (parts.some((p) => p.side === 'bottom')) warnings.push('bottom-side parts: rotation sense and pad mirroring for the bottom side are not verified');
  for (const ref of Object.keys(o.edge)) if (!index.has(ref)) warnings.push(`--edge ${ref}: no such part`);
  for (const ref of Object.keys(o.fixed)) if (!index.has(ref)) warnings.push(`--fixed ${ref}: no such part`);
  return { parts, index, nets, weight, pour, warnings };
}

// ---------- options ----------
export function normaliseOptions(opt = {}) {
  if (opt.__normalised) return opt;
  const o = { ...DEFAULTS, ...Object.fromEntries(Object.entries(opt).filter(([, v]) => v !== undefined)) };
  o.edge = { ...(opt.edge || {}) }; o.fixed = { ...(opt.fixed || {}) }; o.weights = { ...(opt.weights || {}) };
  o.pourNets = opt.pourNets || DEFAULTS.pourNets;
  if (![0, 2, 4].includes(o.holes)) throw Object.assign(new Error('--holes must be 0, 2 or 4'), { code: 'BAD_ARGS' });
  for (const [ref, side] of Object.entries(o.edge)) if (side !== 'none' && !SIDE_NORMAL[side]) throw Object.assign(new Error(`--edge ${ref}: side must be bottom, top, left, right or none`), { code: 'BAD_ARGS' });
  for (const [ref, f] of Object.entries(o.fixed)) if (Math.abs(f.rot / 90 - Math.round(f.rot / 90)) > 1e-6) throw Object.assign(new Error(`--fixed ${ref}: rotation must be a multiple of 90`), { code: 'BAD_ARGS' });
  if (!(o.grid > 0) || !(o.clearance >= 0)) throw Object.assign(new Error('--grid must be > 0 and --clearance >= 0'), { code: 'BAD_ARGS' });
  Object.defineProperty(o, '__normalised', { value: true });
  return o;
}

// ---------- satellites and clusters ----------
// A cluster lives in its anchor's local frame: the anchor is at (0,0) rotation 0.
function memberRect(part, m) { return shiftRect(rotRect(part.court, m.rot), m.x, m.y); }
function memberPad(part, m, di) { const d = part.pads[di]; const [x, y] = rotXY(d.x, d.y, m.rot); const [dx, dy] = rotXY(d.dir[0], d.dir[1], m.rot); return { x: x + m.x, y: y + m.y, dir: [Math.round(dx), Math.round(dy)] }; }

function mateDir(part, model) {
  const sig = part.pads.filter((d) => d.net && !model.pour.has(d.net));
  const use = sig.length ? sig : part.pads;
  if (!use.length) return null;
  const px = use.reduce((s, d) => s + d.x, 0) / use.length; const py = use.reduce((s, d) => s + d.y, 0) / use.length;
  let vx = (part.court[0] + part.court[2]) / 2 - px; let vy = (part.court[1] + part.court[3]) / 2 - py;
  if (Math.hypot(vx, vy) < 0.3) {   // body centred on the signal pads: use the pad box instead
    vx = (part.padBox[0] + part.padBox[2]) / 2 - px; vy = (part.padBox[1] + part.padBox[3]) / 2 - py;
    if (Math.hypot(vx, vy) < 0.3) return null;
  }
  return Math.abs(vx) >= Math.abs(vy) ? [vx >= 0 ? 1 : -1, 0] : [0, vy >= 0 ? 1 : -1];
}

function buildClusters(model, o) {
  const { parts, nets } = model;
  const c = o.clearance; const g = o.grid;
  const isFixed = (pi) => !!o.fixed[parts[pi].ref];
  const isAnchor = (pi) => parts[pi].cls !== 'two' || isFixed(pi);
  const newCluster = (pi) => ({ anchor: pi, members: [{ pi, x: 0, y: 0, rot: 0, host: null }], sats: [], edge: null, mate: null, policy: 'chain' });
  const clusters = []; const clusterOf = new Map();   // pi -> cluster
  let autoSide = 0;
  parts.forEach((p, pi) => {
    if (!isAnchor(pi)) return;
    const cl = newCluster(pi);
    if (p.cls === 'conn') cl.policy = 'conn'; else if (p.cls === 'ic') cl.policy = p.pads.length > 8 ? 'icLarge' : 'icSmall';
    if (p.cls === 'conn' && !isFixed(pi) && o.edge[p.ref] !== 'none') {
      cl.mate = mateDir(p, model);
      if (!cl.mate) { cl.mate = [0, -1]; model.warnings.push(p.ref + ': mating side not recognisable from pads and box; local -Y assumed'); }
      cl.edge = o.edge[p.ref] || AUTO_SIDES[autoSide++ % 4];
    }
    clusters.push(cl); clusterOf.set(pi, cl);
  });

  // ----- step 1: which pin every satellite belongs to (no geometry yet) -----
  const satCount = new Map();       // 'pi:di' -> satellites on that pad
  const partNetCount = new Map();   // 'pi|net' -> satellites of that part on that net
  const bump = (map, k) => map.set(k, (map.get(k) || 0) + 1);
  function assign(si, net, e) {
    const cl = clusterOf.get(e.pi);
    cl.sats.push({ pi: si, sdi: parts[si].pads.findIndex((d) => d.net === net), hostPi: e.pi, hostDi: e.di, net });
    clusterOf.set(si, cl); bump(satCount, e.pi + ':' + e.di); bump(partNetCount, e.pi + '|' + net);
  }
  const area = (pi) => (parts[pi].court[2] - parts[pi].court[0]) * (parts[pi].court[3] - parts[pi].court[1]);
  // Larger parts first: a bulk capacitor then takes the regulator, the small ones the IC pins.
  const sats = parts.map((p, pi) => pi).filter((pi) => !isAnchor(pi)).sort((x, y) => (area(y) - area(x)) || natCmp(parts[x].ref, parts[y].ref));
  const sigNets = (pi) => [...new Set(parts[pi].pads.map((d) => d.net).filter((n) => n && nets.has(n)))].sort((x, y) => (nets.get(x).length - nets.get(y).length) || natCmp(x, y));
  // Anchor pin for a satellite on a net: the part with the lowest satellites/need on that net, where
  // need = 1 for parts of up to 5 pads (one capacitor per regulator terminal) and the number of pins
  // on that net for larger parts; ties go to the smaller part. Then its pin with the fewest satellites.
  function pickPin(net, self) {
    const byPart = new Map();
    for (const e of nets.get(net)) { if (e.pi === self || !isAnchor(e.pi)) continue; if (!byPart.has(e.pi)) byPart.set(e.pi, []); byPart.get(e.pi).push(e); }
    if (!byPart.size) return null;
    const ranked = [...byPart.entries()].map(([pi, list]) => {
      const need = parts[pi].pads.length <= 5 ? 1 : list.length;
      return { pi, list, load: (partNetCount.get(pi + '|' + net) || 0) / need, size: parts[pi].pads.length };
    }).sort((x, y) => (x.load - y.load) || (x.size - y.size) || natCmp(parts[x.pi].ref, parts[y.pi].ref));
    return ranked[0].list.slice().sort((x, y) => ((satCount.get(x.pi + ':' + x.di) || 0) - (satCount.get(y.pi + ':' + y.di) || 0)) || (x.di - y.di))[0];
  }
  const twoPadPartner = (net, self) => nets.get(net).some((e) => e.pi !== self && !isAnchor(e.pi));
  const pending = [];
  // Pass 1: satellites with one signal net (bypass shape). Pass 2: two signal nets, lowest fan-out net
  // first; if that net only leads to another 2-pad part, wait and chain to it (LED after its resistor).
  for (const pass of [1, 2]) for (const si of sats) {
    if (clusterOf.has(si)) continue;
    const ns = sigNets(si);
    if (pass === 1 ? ns.length !== 1 : ns.length < 2) continue;
    let waits = false;
    for (const net of ns) {
      const e = pickPin(net, si);
      if (e) { assign(si, net, e); break; }
      if (twoPadPartner(net, si)) { waits = true; break; }
    }
    if (!clusterOf.has(si) && (waits || pass === 1)) pending.push(si);
  }
  for (const si of sats) if (!clusterOf.has(si) && !pending.includes(si)) pending.push(si);
  // Pass 3: chains. When nothing moves, the first waiting part falls back to any net with an anchor.
  for (;;) {
    let progress = false;
    for (const si of pending) {
      if (clusterOf.has(si)) continue;
      const cands = [];
      for (const net of sigNets(si)) for (const e of nets.get(net)) {
        if (nets.get(net).length > CHAIN_MAX_FANOUT) break;   // not through a supply rail
        if (e.pi === si || isAnchor(e.pi) || !clusterOf.has(e.pi)) continue;
        cands.push({ ...e, net, n: satCount.get(e.pi + ':' + e.di) || 0 });
      }
      cands.sort((x, y) => (x.n - y.n) || (nets.get(x.net).length - nets.get(y.net).length) || natCmp(parts[x.pi].ref, parts[y.pi].ref));
      if (cands.length) { assign(si, cands[0].net, cands[0]); progress = true; }
    }
    if (progress) continue;
    let fell = false;
    for (const si of pending) {
      if (clusterOf.has(si)) continue;
      for (const net of sigNets(si)) { const e = pickPin(net, si); if (e) { assign(si, net, e); fell = true; break; } }
      if (fell) break;
    }
    if (!fell) break;
  }

  // ----- step 2: slots. Greedy per satellite; clusters of up to 5 satellites try every order. -----
  const hp = (b) => (b[2] - b[0]) + (b[3] - b[1]);
  function padRect(part, m, di) {
    const d = part.pads[di]; const [x, y] = rotXY(d.x, d.y, m.rot); const odd = Math.round(m.rot / 90) % 2 !== 0;
    const w = odd ? d.h : d.w; const h = odd ? d.w : d.h;
    return [m.x + x - w / 2, m.y + y - h / 2, m.x + x + w / 2, m.y + y + h / 2];
  }
  function findSlot(cl, members, a) {
    const sat = parts[a.pi]; const hm = members.find((m) => m.pi === a.hostPi); if (!hm) return null;
    const host = parts[a.hostPi]; const hostIsAnchor = a.hostPi === cl.anchor;
    const pin = memberPad(host, hm, a.hostDi); const pinRect = padRect(host, hm, a.hostDi);
    const K = memberRect(host, hm);
    const dirs = host.cls !== 'two' ? [pin.dir] : [pin.dir, [-pin.dir[1], pin.dir[0]], [pin.dir[1], -pin.dir[0]]];
    const policy = SLOT_POLICY[hostIsAnchor ? cl.policy : 'chain'];
    const s = sat.pads[a.sdi]; const t = sat.pads[1 - a.sdi];
    const rects = members.map((m) => memberRect(parts[m.pi], m));
    const bb = rects.reduce((u, r) => unionRect(u, r), null);
    const wNet = model.weight(a.net);
    const others = [];   // pads of the satellite's other signal net that are already in the cluster
    if (t.net && nets.has(t.net)) for (const m of members) parts[m.pi].pads.forEach((d, di) => { if (d.net === t.net) others.push(memberPad(parts[m.pi], m, di)); });
    const anchorRect = rects[0]; const steps = Math.round(SLOT_REACH / g);
    let best = null;
    for (const d of dirs) {
      const perp = [-d[1], d[0]];
      for (const [kind, want] of [['axial', d], ['tangential', perp], ['tangential', [-perp[0], -perp[1]]]]) {
        let rot = 0; let bestDot = -Infinity;
        for (const r of [0, 90, 180, 270]) { const [rx, ry] = rotXY(t.x - s.x, t.y - s.y, r); const dot = rx * want[0] + ry * want[1]; if (dot > bestDot + EPS) { bestDot = dot; rot = r; } }
        const R0 = rotRect(sat.court, rot); const [sx, sy] = rotXY(s.x, s.y, rot); const [tx, ty] = rotXY(t.x, t.y, rot);
        const odd = rot % 180 !== 0; const sw = (odd ? s.h : s.w) / 2; const sh = (odd ? s.w : s.h) / 2;
        let ox; let oy;
        if (d[0] === 1) { ox = K[2] + c - R0[0]; oy = pin.y - sy; } else if (d[0] === -1) { ox = K[0] - c - R0[2]; oy = pin.y - sy; } else if (d[1] === 1) { oy = K[3] + c - R0[1]; ox = pin.x - sx; } else { oy = K[1] - c - R0[3]; ox = pin.x - sx; }
        for (let u = 0; u <= steps; u++) for (let k = 0; k <= 2 * steps; k++) {
          const tt = (k % 2 ? -1 : 1) * Math.ceil(k / 2) * g;   // 0, -g, +g, -2g, ...
          const x = ox + d[0] * u * g + perp[0] * tt; const y = oy + d[1] * u * g + perp[1] * tt;
          const rect = shiftRect(R0, x, y);
          if (rects.some((r) => rectGap(r, rect) < c - EPS)) continue;
          if (cl.mate) {   // nothing beside the mating face of an edge connector: that is the board edge
            const mx = cl.mate[0]; const my = cl.mate[1]; const em = o.edgeMargin;
            if ((mx === 1 && rect[2] > anchorRect[2] - em) || (mx === -1 && rect[0] < anchorRect[0] + em) || (my === 1 && rect[3] > anchorRect[3] - em) || (my === -1 && rect[1] < anchorRect[1] + em)) continue;
          }
          // Wire: gap between the two pads, plus a little for a pad that is not in line with its pin.
          const px = x + sx; const py = y + sy;
          const gx = Math.max(0, pinRect[0] - (px + sw), (px - sw) - pinRect[2]); const gy = Math.max(0, pinRect[1] - (py + sh), (py - sh) - pinRect[3]);
          let cost = wNet * (gx + gy) + 0.3 * Math.abs((px - pin.x) * perp[0] + (py - pin.y) * perp[1]);
          if (others.length) cost += model.weight(t.net) * Math.min(...others.map((q) => Math.abs(x + tx - q.x) + Math.abs(y + ty - q.y)));
          cost += CLUSTER_BBOX_WEIGHT * (hp(unionRect(bb, rect)) - hp(bb));
          if (kind === 'tangential') cost += policy.tangential;
          cost += 0.02 * u * g + 0.01 * Math.abs(tt);
          if (!best || cost < best.cost - 1e-9) best = { cost, x, y, rot, kind };
        }
      }
    }
    return best;
  }
  function layout(cl, order) {
    const members = [cl.members[0]]; let cost = 0; const lost = [];
    for (const a of order) {
      const slot = findSlot(cl, members, a);
      if (!slot) { cost += 1e6; lost.push(a.pi); continue; }
      cost += slot.cost;
      members.push({ pi: a.pi, x: slot.x, y: slot.y, rot: slot.rot, host: { pi: a.hostPi, di: a.hostDi, net: a.net, sdi: a.sdi, kind: slot.kind } });
    }
    return { members, cost, lost };
  }
  function* orders(list) {   // permutations in which a chained part comes after its host
    if (list.length > 5) { yield list; return; }
    const used = new Array(list.length).fill(false); const cur = []; const placed = new Set();
    function* rec() {
      if (cur.length === list.length) { yield cur.slice(); return; }
      for (let i = 0; i < list.length; i++) {
        const a = list[i]; if (used[i]) continue;
        if (parts[a.hostPi].cls === 'two' && !isFixed(a.hostPi) && !placed.has(a.hostPi)) continue;
        used[i] = true; cur.push(a); placed.add(a.pi);
        yield* rec();
        used[i] = false; cur.pop(); placed.delete(a.pi);
      }
    }
    yield* rec();
  }
  const orphans = [];
  for (const cl of clusters) {
    if (!cl.sats.length) continue;
    let best = null;
    for (const ord of orders(cl.sats)) { const r = layout(cl, ord); if (!best || r.cost < best.cost - 1e-9) best = r; }
    cl.members = best.members; orphans.push(...best.lost);
  }
  // Left-overs (no shared signal net, or no free slot): macros of one part.
  for (const si of sats) if (!clusterOf.has(si) || orphans.includes(si)) { const cl = newCluster(si); clusters.push(cl); clusterOf.set(si, cl); }
  if (orphans.length) model.warnings.push('no free slot beside the pin, placed as free parts: ' + orphans.map((pi) => parts[pi].ref).join(', '));
  return clusters;
}

// ---------- macros ----------
function buildMacros(model, clusters, o) {
  const { parts, nets } = model;
  // Nets that connect at least two macros take part in the annealing.
  const macroOfPart = new Map(); clusters.forEach((cl, mi) => cl.members.forEach((m) => macroOfPart.set(m.pi, mi)));
  const active = []; const activeIdx = new Map();
  for (const [name, list] of nets) {
    const ms = new Set(list.map((e) => macroOfPart.get(e.pi)));
    if (ms.size >= 2) { activeIdx.set(name, active.length); active.push({ name, w: model.weight(name), macros: [...ms].sort((a, b) => a - b) }); }
  }
  const macros = clusters.map((cl, mi) => {
    const anchor = parts[cl.anchor];
    const v = [0, 1, 2, 3].map((k) => {
      const R = k * 90; const rects = []; let bbox = null; const netPads = new Map();
      for (const m of cl.members) {
        const part = parts[m.pi]; const [x, y] = rotXY(m.x, m.y, R); const rot = norm360(m.rot + R);
        const b = shiftRect(rotRect(part.court, rot), x, y);
        rects.push({ b, pi: m.pi, bottom: part.side === 'bottom', ex: null });
        bbox = unionRect(bbox, b);
        part.pads.forEach((d) => {
          const ni = activeIdx.get(d.net); if (ni === undefined) return;
          const [px, py] = rotXY(d.x, d.y, rot); const [dx, dy] = rotXY(d.dir[0], d.dir[1], rot);
          if (!netPads.has(ni)) netPads.set(ni, []);
          netPads.get(ni).push({ x: x + px, y: y + py, dx: Math.round(dx), dy: Math.round(dy) });
        });
      }
      return { rects, bbox, netPads };
    });
    const mac = { mi, cl, v, fixed: null, edge: null, rotFixed: null };
    const fx = o.fixed[anchor.ref];
    if (fx) mac.fixed = { x: fx.x, y: fx.y, k: norm360(fx.rot) / 90 };
    else if (cl.edge) {
      const n = SIDE_NORMAL[cl.edge];
      const k = [0, 1, 2, 3].find((q) => { const [x, y] = rotXY(cl.mate[0], cl.mate[1], q * 90); return Math.round(x) === n[0] && Math.round(y) === n[1]; });
      mac.edge = cl.edge; mac.rotFixed = k;
      v[k].rects[0].ex = cl.edge;   // the anchor's flush side is exempt from the edge margin
    }
    return mac;
  });
  return { macros, active };
}

function holePositions(o, W, H) {
  const i = o.holeD / 2 + o.holeEdge; const d = o.holeD;
  if (o.holes === 4) return [[i, i], [W - i, i], [i, H - i], [W - i, H - i]].map(([x, y]) => ({ xMm: r3(x), yMm: r3(y), diameterMm: d }));
  if (o.holes === 2) return [[i, H - i], [W - i, i]].map(([x, y]) => ({ xMm: r3(x), yMm: r3(y), diameterMm: d }));
  return [];
}

// ---------- cost ----------
function makeCtx(model, mm, o, W, H) {
  const g = o.grid; const mg = o.edgeMargin;
  const holes = holePositions(o, W, H).map((h) => ({ x: h.xMm, y: h.yMm, r: h.diameterMm / 2 + o.holeClearance }));
  const snapUp = (v) => Math.ceil(v / g - 1e-9) * g; const snapDn = (v) => Math.floor(v / g + 1e-9) * g;
  // Allowed origin range of a macro variant; the flush coordinate of an edge macro is a single value.
  function range(mac, k) {
    const b = mac.v[k].bbox; const a = mac.v[k].rects[0].b;
    let x0 = snapUp(mg - b[0]); let x1 = snapDn(W - mg - b[2]); let y0 = snapUp(mg - b[1]); let y1 = snapDn(H - mg - b[3]);
    if (x1 < x0) x0 = x1 = Math.round((W - b[0] - b[2]) / 2 / g) * g;
    if (y1 < y0) y0 = y1 = Math.round((H - b[1] - b[3]) / 2 / g) * g;
    if (mac.edge === 'bottom') y0 = y1 = snapUp(-a[1]);
    if (mac.edge === 'top') y0 = y1 = snapDn(H - a[3]);
    if (mac.edge === 'left') x0 = x1 = snapUp(-a[0]);
    if (mac.edge === 'right') x0 = x1 = snapDn(W - a[2]);
    return [x0, x1, y0, y1];
  }
  return { model, macros: mm.macros, nets: mm.active, o, W, H, g, mg, c: o.clearance, holes, range,
    cols: Math.max(1, Math.ceil(W / CONGESTION_CELL)), rows: Math.max(1, Math.ceil(H / CONGESTION_CELL)) };
}

function evalCost(ctx, X, Y, K, detail) {
  const { macros, W, H, c, mg, holes } = ctx; const n = macros.length;
  let hard = 0; let soft = 0; let out = 0; let holeP = 0; let all = null;
  const V = new Array(n);
  for (let i = 0; i < n; i++) V[i] = macros[i].v[K[i]];
  for (let i = 0; i < n; i++) {
    const ax = X[i]; const ay = Y[i]; const A = V[i];
    all = unionRect(all, shiftRect(A.bbox, ax, ay));
    for (const r of A.rects) {
      const x0 = r.b[0] + ax; const y0 = r.b[1] + ay; const x1 = r.b[2] + ax; const y1 = r.b[3] + ay;
      const dx = Math.max(0, (r.ex === 'left' ? 0 : mg) - x0) + Math.max(0, x1 - (W - (r.ex === 'right' ? 0 : mg)));
      const dy = Math.max(0, (r.ex === 'bottom' ? 0 : mg) - y0) + Math.max(0, y1 - (H - (r.ex === 'top' ? 0 : mg)));
      if (dx > EPS || dy > EPS) out += dx * (y1 - y0) + dy * (x1 - x0) + dx + dy;
      for (const h of holes) { const gap = rectCircleGap([x0, y0, x1, y1], h.x, h.y, h.r); if (gap < -EPS) holeP += gap * gap - gap; }
    }
    for (let j = i + 1; j < n; j++) {
      const B = V[j]; const bx = X[j]; const by = Y[j];
      if (A.bbox[0] + ax - c >= B.bbox[2] + bx || B.bbox[0] + bx - c >= A.bbox[2] + ax || A.bbox[1] + ay - c >= B.bbox[3] + by || B.bbox[1] + by - c >= A.bbox[3] + ay) continue;
      for (const ra of A.rects) for (const rb of B.rects) {
        if (ra.bottom !== rb.bottom) continue;
        const ox = Math.min(ra.b[2] + ax, rb.b[2] + bx) - Math.max(ra.b[0] + ax, rb.b[0] + bx);
        const oy = Math.min(ra.b[3] + ay, rb.b[3] + by) - Math.max(ra.b[1] + ay, rb.b[1] + by);
        if (ox + c <= EPS || oy + c <= EPS) continue;
        if (ox > EPS && oy > EPS) hard += ox * oy + 0.1 * Math.min(ox, oy);
        soft += (ox + c) * (oy + c) + 0.1 * Math.min(ox + c, oy + c);
      }
    }
  }
  // Nets: HPWL, ratlines (minimum spanning tree over the macros of a net, closest pads), crossings, pad exits.
  let hpwl = 0; let exit = 0; const rat = [];
  for (let ni = 0; ni < ctx.nets.length; ni++) {
    const net = ctx.nets[ni]; const groups = [];
    let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
    for (const m of net.macros) {
      const pads = V[m].netPads.get(ni); const gx = X[m]; const gy = Y[m];
      for (const p of pads) { const px = p.x + gx; const py = p.y + gy; if (px < x0) x0 = px; if (px > x1) x1 = px; if (py < y0) y0 = py; if (py > y1) y1 = py; }
      groups.push({ pads, gx, gy });
    }
    hpwl += net.w * ((x1 - x0) + (y1 - y0));
    const inTree = [0]; const left = groups.map((_, i) => i).slice(1);
    while (left.length) {
      let best = null;
      for (const a of inTree) for (let li = 0; li < left.length; li++) {
        const A = groups[a]; const B = groups[left[li]];
        for (const p of A.pads) for (const q of B.pads) {
          const d = (p.x + A.gx - q.x - B.gx) ** 2 + (p.y + A.gy - q.y - B.gy) ** 2;
          if (!best || d < best.d) best = { d, li, p, q, A, B };
        }
      }
      const { p, q, A, B } = best;
      const s = [p.x + A.gx, p.y + A.gy, q.x + B.gx, q.y + B.gy, ni];
      rat.push(s);
      const vx = s[2] - s[0]; const vy = s[3] - s[1];
      if (vx * p.dx + vy * p.dy < -0.05) exit++;
      if (-vx * q.dx - vy * q.dy < -0.05) exit++;
      inTree.push(left[best.li]); left.splice(best.li, 1);
    }
  }
  let cross = 0;
  for (let i = 0; i < rat.length; i++) for (let j = i + 1; j < rat.length; j++) if (rat[i][4] !== rat[j][4] && segCross(rat[i], rat[j])) cross++;
  // Congestion: ratlines per 2 mm cell against the tracks that fit (5 per free layer; parts block the top).
  let cong = 0;
  if (rat.length > 5) {
    const { cols, rows } = ctx; const cov = new Float32Array(cols * rows); const dem = new Float32Array(cols * rows);
    for (let i = 0; i < n; i++) for (const r of V[i].rects) {
      const b = [r.b[0] + X[i], r.b[1] + Y[i], r.b[2] + X[i], r.b[3] + Y[i]];
      for (let cx = Math.max(0, Math.floor(b[0] / CONGESTION_CELL)); cx <= Math.min(cols - 1, Math.floor(b[2] / CONGESTION_CELL)); cx++) for (let cy = Math.max(0, Math.floor(b[1] / CONGESTION_CELL)); cy <= Math.min(rows - 1, Math.floor(b[3] / CONGESTION_CELL)); cy++) {
        const w = Math.min(b[2], (cx + 1) * CONGESTION_CELL) - Math.max(b[0], cx * CONGESTION_CELL); const h = Math.min(b[3], (cy + 1) * CONGESTION_CELL) - Math.max(b[1], cy * CONGESTION_CELL);
        if (w > 0 && h > 0) cov[cy * cols + cx] += w * h / (CONGESTION_CELL * CONGESTION_CELL);
      }
    }
    for (const s of rat) {
      const len = Math.hypot(s[2] - s[0], s[3] - s[1]); const steps = Math.max(1, Math.ceil(len)); let last = -1;
      for (let t = 0; t <= steps; t++) {
        const cx = Math.floor((s[0] + (s[2] - s[0]) * t / steps) / CONGESTION_CELL); const cy = Math.floor((s[1] + (s[3] - s[1]) * t / steps) / CONGESTION_CELL);
        if (cx < 0 || cy < 0 || cx >= cols || cy >= rows) continue;
        const id = cy * cols + cx; if (id !== last) { dem[id] += 1; last = id; }
      }
    }
    for (let i = 0; i < dem.length; i++) { const over = dem[i] - (5 + 5 * (1 - Math.min(1, cov[i]))); if (over > 0) cong += over * over; }
  }
  const compact = all ? (all[2] - all[0]) + (all[3] - all[1]) : 0;
  const illegal = hard + soft + out + holeP;
  const total = WEIGHTS.hpwl * hpwl + WEIGHTS.hard * hard + WEIGHTS.soft * soft + WEIGHTS.outside * out + WEIGHTS.hole * holeP
    + WEIGHTS.crossing * cross + WEIGHTS.padExit * exit + WEIGHTS.congestion * cong + WEIGHTS.compact * compact;
  return detail ? { total, illegal, hpwl, hard, soft, out, hole: holeP, cross, exit, cong, compact } : total;
}

// ---------- annealing ----------
function anneal(ctx, seed) {
  const { macros, g } = ctx; const n = macros.length; const rng = mulberry32(seed);
  const X = new Array(n).fill(0); const Y = new Array(n).fill(0); const K = new Array(n).fill(0);
  const movable = []; const free = [];
  const clamp = (i) => { const [x0, x1, y0, y1] = ctx.range(macros[i], K[i]); X[i] = Math.min(x1, Math.max(x0, Math.round(X[i] / g) * g)); Y[i] = Math.min(y1, Math.max(y0, Math.round(Y[i] / g) * g)); };
  macros.forEach((m, i) => {
    if (m.fixed) { X[i] = m.fixed.x; Y[i] = m.fixed.y; K[i] = m.fixed.k; return; }
    movable.push(i);
    if (m.edge) K[i] = m.rotFixed; else { K[i] = Math.floor(rng() * 4); free.push(i); }
    const [x0, x1, y0, y1] = ctx.range(m, K[i]);
    X[i] = x0 + rng() * (x1 - x0); Y[i] = y0 + rng() * (y1 - y0); clamp(i);
  });
  let cost = evalCost(ctx, X, Y, K);
  if (!movable.length) return { X, Y, K, cost };
  let best = { X: X.slice(), Y: Y.slice(), K: K.slice(), cost };
  const span = Math.max(ctx.W, ctx.H);
  // One move; returns an undo closure.
  function move(scale) {
    const i = movable[Math.floor(rng() * movable.length)]; const m = macros[i]; const kind = rng();
    const ox = X[i]; const oy = Y[i]; const ok = K[i];
    if (kind < 0.2 && !m.edge) {   // rotate about the centre of the macro's box
      const b = m.v[ok].bbox; const cx = ox + (b[0] + b[2]) / 2; const cy = oy + (b[1] + b[3]) / 2;
      K[i] = (ok + 1 + Math.floor(rng() * 3)) % 4;
      const nb = m.v[K[i]].bbox; X[i] = cx - (nb[0] + nb[2]) / 2; Y[i] = cy - (nb[1] + nb[3]) / 2; clamp(i);
      return () => { X[i] = ox; Y[i] = oy; K[i] = ok; };
    }
    if (kind < 0.35 && free.length > 1 && !m.edge) {   // swap the centres of two free macros
      let j = free[Math.floor(rng() * free.length)]; if (j === i) j = free[(free.indexOf(j) + 1) % free.length];
      const pj = [X[j], Y[j]]; const bi = m.v[K[i]].bbox; const bj = macros[j].v[K[j]].bbox;
      const ci = [ox + (bi[0] + bi[2]) / 2, oy + (bi[1] + bi[3]) / 2]; const cj = [pj[0] + (bj[0] + bj[2]) / 2, pj[1] + (bj[1] + bj[3]) / 2];
      X[i] = cj[0] - (bi[0] + bi[2]) / 2; Y[i] = cj[1] - (bi[1] + bi[3]) / 2; X[j] = ci[0] - (bj[0] + bj[2]) / 2; Y[j] = ci[1] - (bj[1] + bj[3]) / 2; clamp(i); clamp(j);
      return () => { X[i] = ox; Y[i] = oy; X[j] = pj[0]; Y[j] = pj[1]; };
    }
    const r = Math.max(g, span * 0.5 * scale);
    X[i] = ox + (rng() * 2 - 1) * r; Y[i] = oy + (rng() * 2 - 1) * r; clamp(i);
    return () => { X[i] = ox; Y[i] = oy; };
  }
  // Start temperature from the mean uphill step of random moves.
  let up = 0; let ups = 0;
  for (let t = 0; t < 40; t++) { const undo = move(1); const d = evalCost(ctx, X, Y, K) - cost; if (d > 0) { up += d; ups++; } undo(); }
  const T0 = Math.max(1, ups ? up / ups : 1); const T1 = 0.02;
  const iters = Math.min(24000, 3000 + 2500 * movable.length);
  for (let it = 0; it < iters; it++) {
    const f = it / iters; const T = T0 * Math.pow(T1 / T0, f);
    const undo = move(Math.pow(1 - f, 2));
    const nc = evalCost(ctx, X, Y, K); const d = nc - cost;
    if (d <= 0 || rng() < Math.exp(-d / T)) { cost = nc; if (cost < best.cost - 1e-9) best = { X: X.slice(), Y: Y.slice(), K: K.slice(), cost }; } else undo();
  }
  return polish(ctx, { X: best.X, Y: best.Y, K: best.K }, movable);
}

// Greedy polish: single grid steps, larger steps and rotations, until nothing improves.
function polish(ctx, st, movable) {
  const { macros, g } = ctx; const { X, Y, K } = st;
  const clamp = (i) => { const [x0, x1, y0, y1] = ctx.range(macros[i], K[i]); X[i] = Math.min(x1, Math.max(x0, Math.round(X[i] / g) * g)); Y[i] = Math.min(y1, Math.max(y0, Math.round(Y[i] / g) * g)); };
  let cost = evalCost(ctx, X, Y, K);
  const stepList = [[1, 0], [-1, 0], [0, 1], [0, -1], [4, 0], [-4, 0], [0, 4], [0, -4], [1, 1], [1, -1], [-1, 1], [-1, -1]];
  for (let pass = 0, improved = true; improved && pass < 200; pass++) {
    improved = false;
    for (const i of movable) {
      for (const [sx, sy] of stepList) {
        const ox = X[i]; const oy = Y[i]; X[i] += sx * g; Y[i] += sy * g; clamp(i);
        const nc = evalCost(ctx, X, Y, K);
        if (nc < cost - 1e-9) { cost = nc; improved = true; } else { X[i] = ox; Y[i] = oy; }
      }
      if (!macros[i].edge) for (let dk = 1; dk < 4; dk++) {
        const ox = X[i]; const oy = Y[i]; const ok = K[i]; const b = macros[i].v[ok].bbox;
        K[i] = (ok + dk) % 4; const nb = macros[i].v[K[i]].bbox;
        X[i] = ox + (b[0] + b[2]) / 2 - (nb[0] + nb[2]) / 2; Y[i] = oy + (b[1] + b[3]) / 2 - (nb[1] + nb[3]) / 2; clamp(i);
        const nc = evalCost(ctx, X, Y, K);
        if (nc < cost - 1e-9) { cost = nc; improved = true; } else { X[i] = ox; Y[i] = oy; K[i] = ok; }
      }
    }
  }
  return { X, Y, K, cost };
}

// Relocation scan on the best state: every macro in turn tries every rotation at every position of a
// scan grid and keeps the best. Finds the tight fits the random walk misses (a block that fits in one
// rotation at a few positions only).
function relocate(ctx, st) {
  const { macros, g, W, H } = ctx; const { X, Y, K } = st;
  const movable = macros.map((m, i) => i).filter((i) => !macros[i].fixed);
  let cost = evalCost(ctx, X, Y, K);
  const step = g * Math.max(1, Math.ceil(Math.sqrt((W / g) * (H / g) * movable.length / 12000)));
  for (let round = 0, improved = true; improved && round < 3; round++) {
    improved = false;
    for (const i of movable) {
      let best = { x: X[i], y: Y[i], k: K[i], cost };
      for (const k of macros[i].edge ? [macros[i].rotFixed] : [0, 1, 2, 3]) {
        const [x0, x1, y0, y1] = ctx.range(macros[i], k); K[i] = k;
        for (let x = x0; x <= x1 + 1e-9; x += step) for (let y = y0; y <= y1 + 1e-9; y += step) {
          X[i] = x; Y[i] = y; const c = evalCost(ctx, X, Y, K);
          if (c < best.cost - 1e-9) best = { x, y, k, cost: c };
        }
      }
      X[i] = best.x; Y[i] = best.y; K[i] = best.k;
      if (best.cost < cost - 1e-9) { cost = best.cost; improved = true; }
    }
  }
  return polish(ctx, st, movable);
}

// ---------- result assembly and verification ----------
function partsFromState(ctx, st) {
  const { model, macros } = ctx; const out = [];
  macros.forEach((mac, i) => {
    const R = st.K[i] * 90;
    for (const m of mac.cl.members) {
      const part = model.parts[m.pi]; const [x, y] = rotXY(m.x, m.y, R);
      out.push({ pi: m.pi, designator: part.ref, xMm: r3(st.X[i] + x), yMm: r3(st.Y[i] + y), rotation: norm360(m.rot + R), side: part.side,
        edge: m.pi === mac.cl.anchor ? mac.edge : null, cluster: model.parts[mac.cl.anchor].ref, host: m.host });
    }
  });
  return out.sort((a, b) => natCmp(a.designator, b.designator));
}
const absCourt = (part, p) => shiftRect(rotRect(part.court, p.rotation), p.xMm, p.yMm);
function absPadRect(part, p, di) {
  const d = part.pads[di]; const [x, y] = rotXY(d.x, d.y, p.rotation); const odd = Math.round(p.rotation / 90) % 2 !== 0;
  const w = odd ? d.h : d.w; const h = odd ? d.w : d.h;
  return [p.xMm + x - w / 2, p.yMm + y - h / 2, p.xMm + x + w / 2, p.yMm + y + h / 2];
}

// Independent check of a placement: `placed` is [{designator, xMm, yMm, rotation, edge?}].
export function verifyPlacement(model, placed, opt) {
  const o = normaliseOptions(opt); const [W, H] = opt.boardMm; const holes = opt.holesList || holePositions(o, W, H);
  const items = placed.map((p) => { const part = model.parts[model.index.get(p.designator)]; return { p, part, b: absCourt(part, p) }; });
  const overlaps = []; const outside = []; const holeHits = [];
  for (let i = 0; i < items.length; i++) {
    const a = items[i]; const mg = o.edgeMargin; const ex = a.p.edge;
    if (a.b[0] < (ex === 'left' ? 0 : mg) - VERIFY_EPS || a.b[1] < (ex === 'bottom' ? 0 : mg) - VERIFY_EPS || a.b[2] > W - (ex === 'right' ? 0 : mg) + VERIFY_EPS || a.b[3] > H - (ex === 'top' ? 0 : mg) + VERIFY_EPS) outside.push(a.p.designator);
    for (const h of holes) if (rectCircleGap(a.b, h.xMm, h.yMm, h.diameterMm / 2 + o.holeClearance) < -VERIFY_EPS) holeHits.push(a.p.designator);
    for (let j = i + 1; j < items.length; j++) {
      const b = items[j]; if (a.part.side !== b.part.side) continue;
      const gap = rectGap(a.b, b.b);
      if (gap < o.clearance - VERIFY_EPS) overlaps.push({ a: a.p.designator, b: b.p.designator, gapMm: r3(gap) });
    }
  }
  return { ok: !overlaps.length && !outside.length && !holeHits.length, overlaps, outside, holeHits };
}

// Quality numbers over all pads: HPWL per signal net (unweighted) and crossings of the per-net spanning trees.
function metrics(model, placed) {
  const byPi = new Map(placed.map((p) => [model.index.get(p.designator), p]));
  let hpwl = 0; const segs = [];
  [...model.nets.entries()].forEach(([, list], ni) => {
    const pts = list.filter((e) => byPi.has(e.pi)).map((e) => { const p = byPi.get(e.pi); const d = model.parts[e.pi].pads[e.di]; const [x, y] = rotXY(d.x, d.y, p.rotation); return [p.xMm + x, p.yMm + y]; });
    if (pts.length < 2) return;
    hpwl += Math.max(...pts.map((q) => q[0])) - Math.min(...pts.map((q) => q[0])) + Math.max(...pts.map((q) => q[1])) - Math.min(...pts.map((q) => q[1]));
    const inT = [0]; const left = pts.map((_, i) => i).slice(1);
    while (left.length) {
      let b = null;
      for (const a of inT) for (let li = 0; li < left.length; li++) { const d = Math.hypot(pts[a][0] - pts[left[li]][0], pts[a][1] - pts[left[li]][1]); if (!b || d < b.d) b = { d, a, li }; }
      segs.push([...pts[b.a], ...pts[left[b.li]], ni]); inT.push(left[b.li]); left.splice(b.li, 1);
    }
  });
  let crossings = 0;
  for (let i = 0; i < segs.length; i++) for (let j = i + 1; j < segs.length; j++) if (segs[i][4] !== segs[j][4] && segCross(segs[i], segs[j])) crossings++;
  return { hpwlMm: r3(hpwl), crossings };
}

function solve(model, mm, o, W, H) {
  const ctx = makeCtx(model, mm, o, W, H);
  let best = null;
  for (let s = 0; s < o.seeds; s++) {
    const st = anneal(ctx, (o.seed * 7919 + s * 104729) >>> 0);
    const d = evalCost(ctx, st.X, st.Y, st.K, true);
    const key = [d.illegal > 1e-6 ? 1 : 0, d.total];
    if (!best || key[0] < best.key[0] || (key[0] === best.key[0] && key[1] < best.key[1] - 1e-9)) best = { st, d, key, seed: s };
  }
  best.st = relocate(ctx, best.st); best.d = evalCost(ctx, best.st.X, best.st.Y, best.st.K, true);
  const placed = partsFromState(ctx, best.st);
  const check = verifyPlacement(model, placed, { ...o, boardMm: [W, H] });
  return { placed, check, cost: best.d, seed: best.seed, W, H };
}

function courtArea(model, o, pad) { return model.parts.reduce((s, p) => s + (p.court[2] - p.court[0] + pad) * (p.court[3] - p.court[1] + pad), 0); }

function startSize(model, mm, o) {
  const inset = o.holeD / 2 + o.holeEdge;
  const area = (courtArea(model, o, o.clearance) + o.holes * (2 * inset) ** 2) / o.util;
  let w = Math.ceil(Math.sqrt(area * o.aspect) - 1e-9); let h = Math.ceil(area / w - 1e-9);
  // Long side >= widest edge connector + 2 mm; every macro must fit in at least one rotation.
  const mg = o.edgeMargin; let minW = 0; let minH = 0; let minShort = 0;
  for (const mac of mm.macros) {
    if (mac.fixed) continue;
    if (mac.edge) {
      const b = mac.v[mac.rotFixed].bbox; const a = mac.v[mac.rotFixed].rects[0].b; const horizontal = mac.edge === 'bottom' || mac.edge === 'top';
      if (horizontal) { minW = Math.max(minW, a[2] - a[0] + 2, b[2] - b[0] + 2 * mg); minH = Math.max(minH, b[3] - b[1] + mg); } else { minH = Math.max(minH, a[3] - a[1] + 2, b[3] - b[1] + 2 * mg); minW = Math.max(minW, b[2] - b[0] + mg); }
    } else { const b = mac.v[0].bbox; minShort = Math.max(minShort, Math.min(b[2] - b[0], b[3] - b[1]) + 2 * mg); }
  }
  w = Math.max(w, Math.ceil(minW - 1e-9), Math.ceil(minShort - 1e-9)); h = Math.max(h, Math.ceil(minH - 1e-9), Math.ceil(minShort - 1e-9));
  return [w, h];
}

// Cut away empty margins after a successful auto-size run. Sides that carry an edge part stay put.
function trim(model, o, sol) {
  const { placed, W, H } = sol; const mg = o.edgeMargin; const g = o.grid;
  const edges = new Set(placed.map((p) => p.edge).filter(Boolean));
  let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
  for (const p of placed) {
    const b = absCourt(model.parts[p.pi], p);
    x0 = Math.min(x0, b[0] - (p.edge === 'left' ? 0 : mg)); y0 = Math.min(y0, b[1] - (p.edge === 'bottom' ? 0 : mg));
    x1 = Math.max(x1, b[2] + (p.edge === 'right' ? 0 : mg)); y1 = Math.max(y1, b[3] + (p.edge === 'top' ? 0 : mg));
  }
  const lockX = edges.has('right'); const lockY = edges.has('top');
  const tightW = lockX ? W : Math.min(W, Math.ceil(x1 - (edges.has('left') ? 0 : x0) - 1e-6));
  const tightH = lockY ? H : Math.min(H, Math.ceil(y1 - (edges.has('bottom') ? 0 : y0) - 1e-6));
  const sizes = [];
  for (let nw = tightW; nw <= W; nw++) for (let nh = tightH; nh <= H; nh++) if (nw < W || nh < H) sizes.push([nw, nh]);
  sizes.sort((p, q) => (p[0] * p[1] - q[0] * q[1]) || (q[0] - p[0]));
  for (const [nw, nh] of sizes) {
    // Shift: remove the left/bottom slack, then centre what is left over (whole grid steps).
    let sx = 0; let sy = 0;
    if (!lockX && !edges.has('left')) sx = -Math.floor(x0 / g + 1e-9) * g + Math.floor((nw - (x1 - x0)) / 2 / g + 1e-9) * g;
    if (!lockY && !edges.has('bottom')) sy = -Math.floor(y0 / g + 1e-9) * g + Math.floor((nh - (y1 - y0)) / 2 / g + 1e-9) * g;
    const moved = placed.map((p) => ({ ...p, xMm: r3(p.xMm + sx), yMm: r3(p.yMm + sy) }));
    const check = verifyPlacement(model, moved, { ...o, boardMm: [nw, nh] });
    if (check.ok) return { ...sol, placed: moved, check, W: nw, H: nh, trimmedFrom: [W, H] };
  }
  return sol;
}

export function place(dump, options = {}) {
  const o = normaliseOptions(options);
  const t0 = Date.now();
  const model = buildModel(dump, o);
  const warnings = model.warnings;
  const clusters = buildClusters(model, o);
  const mm = buildMacros(model, clusters, o);
  let sol; const tried = [];
  if (o.board && !o.autoSize) {
    sol = solve(model, mm, o, o.board[0], o.board[1]); tried.push([sol.W, sol.H, sol.check.ok]);
  } else {
    let [w, h] = o.board && o.autoSize ? o.board : startSize(model, mm, o);
    for (let attempt = 0; attempt < 16; attempt++) {
      sol = solve(model, mm, o, w, h); tried.push([w, h, sol.check.ok]);
      if (sol.check.ok) break;
      if (w / h > o.aspect) h++; else w++;
    }
    if (sol.check.ok && o.trim) sol = trim(model, o, sol);
  }
  const { placed, check, W, H } = sol;
  const holes = holePositions(o, W, H);
  if (!check.ok) {
    if (check.overlaps.length) warnings.push('courtyards closer than the clearance: ' + check.overlaps.map((v) => `${v.a}/${v.b} (${v.gapMm} mm)`).join(', '));
    if (check.outside.length) warnings.push('outside the board or its edge margin: ' + check.outside.join(', '));
    if (check.holeHits.length) warnings.push('on a mounting hole: ' + [...new Set(check.holeHits)].join(', '));
    warnings.push(o.board && !o.autoSize ? 'placement does not fit: enlarge --board or use --auto-size' : 'auto-size gave up after 16 sizes');
  }
  if (model.parts.some((p) => p.locked)) warnings.push('locked parts in the dump are moved like any other; pin them with --fixed REF@x,y,rot');
  // Per-part report: courtyard, attachment and the gap between the shared pad and its pin.
  const byPi = new Map(placed.map((p) => [p.pi, p]));
  const partsOut = placed.map((p) => {
    const part = model.parts[p.pi]; const e = { designator: p.designator, xMm: p.xMm, yMm: p.yMm, rotation: p.rotation, side: p.side, class: part.cls, cluster: p.cluster, courtyardMm: absCourt(part, p).map(r3) };
    if (p.edge) e.edge = p.edge;
    if (p.host) {
      const hp = byPi.get(p.host.pi); const hostPart = model.parts[p.host.pi];
      e.attachedTo = { designator: hostPart.ref, pad: hostPart.pads[p.host.di].num, net: p.host.net, slot: p.host.kind };
      e.pinGapMm = r3(Math.max(0, rectGap(absPadRect(part, p, p.host.sdi), absPadRect(hostPart, hp, p.host.di))));
    }
    return e;
  });
  const area = W * H; const used = courtArea(model, o, 0);
  const m = metrics(model, placed);
  const result = {
    ok: check.ok, boardMm: [W, H], holes, utilisation: r3(used / area), hpwlMm: m.hpwlMm, crossings: m.crossings, warnings,
    pcbPlaceArgs: { originMm: [0, 0], boardMm: [W, H], box: 'pads', clearanceMm: o.clearance, parts: placed.map((p) => ({ designator: p.designator, xMm: p.xMm, yMm: p.yMm, rotation: p.rotation, side: p.side })) },
    pcbOutlineArgs: { widthMm: W, heightMm: H, cornerMm: o.corner, holes },
    parts: partsOut,
    macros: mm.macros.map((mac) => ({ anchor: model.parts[mac.cl.anchor].ref, policy: mac.cl.policy, edge: mac.edge || undefined, fixed: !!mac.fixed || undefined, parts: mac.cl.members.map((x) => model.parts[x.pi].ref) })),
    cost: Object.fromEntries(Object.entries(sol.cost).map(([k, v]) => [k, r3(v)])),
    search: { seeds: o.seeds, bestSeed: sol.seed, sizesTried: tried, trimmedFrom: sol.trimmedFrom, clearanceMm: o.clearance, gridMm: o.grid, edgeMarginMm: o.edgeMargin, rotSign: ROT_SIGN, ms: Date.now() - t0 },
  };
  if (!check.ok) result.error = { code: 'PLACEMENT_FAILED', message: warnings[warnings.length - 1] };
  return result;
}

// ---------- ASCII sketch ----------
// One row per `cell` mm (Y up, top row first), two characters per cell so the picture keeps its shape.
export function asciiSketch(result, cell = 1) {
  const [W, H] = result.boardMm; const cols = Math.ceil(W / cell - 1e-9); const rows = Math.ceil(H / cell - 1e-9);
  const grid = Array.from({ length: rows }, () => new Array(cols).fill(' .'));
  const put = (cx, cy, s) => { if (cx >= 0 && cy >= 0 && cx < cols && cy < rows) grid[cy][cx] = s; };
  for (const h of result.holes) put(Math.floor(h.xMm / cell), Math.floor(h.yMm / cell), '()');
  const tag = (d) => { const m = /^([A-Za-z]+)(\d+)$/.exec(d); const s = m ? m[1][0] + m[2] : d; return s.length <= 2 ? s.padEnd(2) : s.slice(0, 1) + s.slice(-1); };
  let nBig = 0;
  for (const p of result.parts) {
    const b = p.courtyardMm; const big = (b[2] - b[0]) >= 2 * cell && (b[3] - b[1]) >= 2 * cell;
    const fill = big ? ['::', '##', '++'][nBig++ % 3] : tag(p.designator);
    let any = false;
    for (let cy = 0; cy < rows; cy++) for (let cx = 0; cx < cols; cx++) {
      const mx = (cx + 0.5) * cell; const my = (cy + 0.5) * cell;
      if (mx >= b[0] && mx <= b[2] && my >= b[1] && my <= b[3]) { put(cx, cy, fill); any = true; }
    }
    const cx = Math.floor(((b[0] + b[2]) / 2) / cell); const cy = Math.floor(((b[1] + b[3]) / 2) / cell);
    if (!any || big) put(cx, cy, tag(p.designator));
  }
  const lines = ['+' + '--'.repeat(cols) + '+'];
  for (let cy = rows - 1; cy >= 0; cy--) lines.push('|' + grid[cy].join('') + '|');
  lines.push('+' + '--'.repeat(cols) + '+');
  lines.push(`${W} x ${H} mm, ${cell} mm per cell, origin lower-left; :: ## ++ = courtyards of large parts, () = hole`);
  return lines.join('\n');
}

// ---------- CLI ----------
const HELP = `place.mjs: automatic placement from a pcb-dump (offline)
  node place.mjs --dump FILE [--board WxH | --auto-size] [--aspect 1.3] [--util 0.5]
                 [--holes 0|2|4] [--hole-d 2.2] [--edge J1:bottom,...] [--fixed U1@x,y,rot,...]
                 [--clearance 0.25] [--grid 0.25] [--edge-margin 0.5] [--seeds 8] [--seed 1]
                 [--weights NET=2,...] [--pour-nets GND,...] [--corner 1] [--no-trim]
                 [--out place.json] [--ascii [mmPerCell]]
  FILE is a dump (docs/dump-format.md) or an evidence file whose .value is the dump.
  Without --board the size is chosen automatically. --edge sides: bottom top left right none.
  Apply:  eda.mjs run pcb-outline --args "$(node -p "JSON.stringify(require('./place.json').pcbOutlineArgs)")"
          eda.mjs run pcb-place   --args "$(node -p "JSON.stringify(require('./place.json').pcbPlaceArgs)")"
  Exit codes: 0 placed, 2 placed with violations (see warnings), 4 bad arguments or input.`;

export function parseCli(argv) {
  const o = {}; const bad = (m) => { throw Object.assign(new Error(m), { code: 'BAD_ARGS' }); };
  const num = (v, name) => { const n = Number(v); if (v === undefined || v === '' || !Number.isFinite(n)) bad(`${name} needs a number`); return n; };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]; const next = () => { if (i + 1 >= argv.length) bad(`${a} needs a value`); return argv[++i]; };
    switch (a) {
      case '--help': case '-h': o.help = true; break;
      case '--dump': o.dump = next(); break;
      case '--out': o.out = next(); break;
      case '--board': { const m = /^([\d.]+)x([\d.]+)$/i.exec(next()); if (!m) bad('--board needs WxH in mm, e.g. 22x16'); o.board = [Number(m[1]), Number(m[2])]; break; }
      case '--auto-size': o.autoSize = true; break;
      case '--no-trim': o.trim = false; break;
      case '--aspect': o.aspect = num(next(), a); break;
      case '--util': o.util = num(next(), a); break;
      case '--holes': o.holes = num(next(), a); break;
      case '--hole-d': o.holeD = num(next(), a); break;
      case '--clearance': o.clearance = num(next(), a); break;
      case '--grid': o.grid = num(next(), a); break;
      case '--edge-margin': o.edgeMargin = num(next(), a); break;
      case '--seeds': o.seeds = Math.max(1, Math.round(num(next(), a))); break;
      case '--seed': o.seed = Math.round(num(next(), a)); break;
      case '--corner': o.corner = num(next(), a); break;
      case '--pour-nets': o.pourNets = next().split(',').map((s) => s.trim()).filter(Boolean); break;
      case '--edge': o.edge = o.edge || {}; for (const s of next().split(',')) { const m = /^([^:]+):(\w+)$/.exec(s.trim()); if (!m) bad('--edge needs REF:side'); o.edge[m[1]] = m[2].toLowerCase(); } break;
      case '--fixed': o.fixed = o.fixed || {}; for (const m of next().matchAll(/([^@,\s]+)@(-?[\d.]+),(-?[\d.]+)(?:,(-?[\d.]+))?/g)) o.fixed[m[1]] = { x: Number(m[2]), y: Number(m[3]), rot: Number(m[4] || 0) }; if (!Object.keys(o.fixed).length) bad('--fixed needs REF@x,y,rot'); break;
      case '--weights': o.weights = o.weights || {}; for (const s of next().split(',')) { const m = /^(.+)=([\d.]+)$/.exec(s.trim()); if (!m) bad('--weights needs NET=number'); o.weights[m[1]] = Number(m[2]); } break;
      case '--ascii': o.ascii = (argv[i + 1] && /^[\d.]+$/.test(argv[i + 1])) ? Number(argv[++i]) : 1; break;
      default: bad(`unknown argument ${a}`);
    }
  }
  return o;
}

export function loadDump(file) {
  const j = JSON.parse(fs.readFileSync(file, 'utf8'));
  const d = j && j.value && Array.isArray(j.value.parts) ? j.value : j;
  if (!d || !Array.isArray(d.parts)) throw Object.assign(new Error(`${file}: not a pcb-dump (no parts array; see docs/dump-format.md)`), { code: 'BAD_DUMP' });
  return d;
}

export function main(argv) {
  let o;
  try { o = parseCli(argv); } catch (e) { process.stderr.write(`${e.message}\n${HELP}\n`); return 4; }
  if (o.help || !o.dump) { process.stdout.write(HELP + '\n'); return o.help ? 0 : 4; }
  let result;
  try { const { dump, out, ascii, help, ...opts } = o; result = place(loadDump(dump), opts); } catch (e) { process.stderr.write(`place: ${e.message}\n`); return 4; }
  const json = JSON.stringify(result, null, 1);
  const sketch = o.ascii ? asciiSketch(result, o.ascii) : '';
  if (o.out) {
    fs.mkdirSync(path.dirname(path.resolve(o.out)), { recursive: true }); fs.writeFileSync(o.out, json);
    const s = { ok: result.ok, boardMm: result.boardMm, holes: result.holes.length, utilisation: result.utilisation, hpwlMm: result.hpwlMm, crossings: result.crossings, warnings: result.warnings, out: o.out.replace(/\\/g, '/'), ms: result.search.ms };
    process.stdout.write(JSON.stringify(s) + '\n' + (sketch ? sketch + '\n' : ''));
  } else { process.stdout.write(json + '\n'); if (sketch) process.stderr.write(sketch + '\n'); }
  return result.ok ? 0 : 2;
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) process.exitCode = main(process.argv.slice(2));
