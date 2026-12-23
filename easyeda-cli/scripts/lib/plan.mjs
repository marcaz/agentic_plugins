// Builds a repair proposal: what to delete, move and draw. Nothing here touches the editor.
import { buildBoard, islands, hasPad, compItems, isCopper, Index, sharesLayer, viaItem, trackItem } from './board.mjs';
import { gap, center, bbGap } from './geom.mjs';
import { checkBoard, describe, isHard, pairFault } from './check.mjs';
import { connectNet, connectOnce, escape, masks, legal, newId } from './router.mjs';

const r3 = (n) => Math.round(n * 1000) / 1000;
const now = () => Date.now();
const boxOf = (it) => it.reduce((a, o) => [Math.min(a[0], o.s.bb[0]), Math.min(a[1], o.s.bb[1]), Math.max(a[2], o.s.bb[2]), Math.max(a[3], o.s.bb[3])], [Infinity, Infinity, -Infinity, -Infinity]);

export function viaFor(rules, v) {
  const d = v === 'min' ? { d: rules.via.minD, h: rules.via.minH } : Array.isArray(v) ? { d: v[0], h: v[1] } : { d: rules.via.defD, h: rules.via.defH };
  if (d.d < rules.via.minD - 0.02 || d.h < rules.via.minH - 0.02) throw Object.assign(new Error(`via ${r3(d.d)}/${r3(d.h)} mil is below the board minimum ${r3(rules.via.minD)}/${r3(rules.via.minH)}`), { code: 'RULE_CONFLICT', next: `use ${r3(rules.via.defD)}/${r3(rules.via.defH)} (default) or via:"min"` });
  if (!(d.d > d.h)) throw Object.assign(new Error('via diameter must be larger than its hole'), { code: 'RULE_CONFLICT' });
  return d;
}
const isPourNet = (board, net) => Object.keys(board.pourNets).some((k) => k.startsWith(net + '|'));
const copper = (o) => (o.kind === 'track' || o.kind === 'via') && !o.fixed;

// Removes what no longer leads anywhere after a rip-up: islands without a pad and track ends that hang free.
function prune(items, nets, removed, keepPour) {
  for (const net of nets) {
    if (keepPour(net)) continue;
    for (const isl of islands(items, net)) if (!hasPad(isl) && isl.every(copper)) for (const o of isl) { items.splice(items.indexOf(o), 1); removed.push(o); }
    for (let go = true; go;) {
      go = false; const mine = items.filter((o) => o.net === net);
      for (const t of mine) {
        if (!copper(t)) continue; const others = mine.filter((o) => o !== t && sharesLayer(o, t));
        const hit = (p) => others.some((o) => gap(o.s, { core: [p], r: 0.05, closed: false }) <= 0);
        const loose = t.kind === 'track' ? !hit(t.a) || !hit(t.b) : new Set(others.filter((o) => gap(o.s, t.s) <= 0).flatMap((o) => (o.kind === 'track' || o.kind === 'pad' ? o.layers : board0))).size < 2;
        if (loose) { items.splice(items.indexOf(t), 1); removed.push(t); go = true; break; }
      }
    }
  }
}
const board0 = [1, 2]; // a through-hole object counts as reaching both sides

// Pads of poured nets whose way to the rest of the pour is closed by the new copper. Heuristic (pours re-flow in the editor).
export function pourRisk(board, before, after, changed) {
  const out = []; const via = { d: board.rules.via.defD, h: board.rules.via.defH }; const seen = new Set();
  const reach = (items, pad) => {
    const [cx, cy] = pad.at || center(pad.s); const R = 150; const win = [Math.floor(cx - R), Math.floor(cy - R), Math.ceil(cx + R), Math.ceil(cy + R)];
    const m = masks(board, items, pad.net, win, { w: 18, via, pitch: 2 }); const l = board.layers.indexOf(pad.layers[0]); const { W, H, P } = m; const st = []; const s = new Uint8Array(P);
    const mates = items.filter((o) => o !== pad && o.net === pad.net && (o.kind === 'via' || o.kind === 'thpad') && o.layers.includes(pad.layers[0]));
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) { const X = win[0] + 2 * x; const Y = win[1] + 2 * y; if (X >= pad.s.bb[0] && X <= pad.s.bb[2] && Y >= pad.s.bb[1] && Y <= pad.s.bb[3]) { s[y * W + x] = 1; st.push(y * W + x); } }
    const goal = new Uint8Array(P); for (const o of mates) { const x = Math.round((o.s.bb[0] + o.s.bb[2]) / 2 - win[0]) / 2 | 0; const y = Math.round((o.s.bb[1] + o.s.bb[3]) / 2 - win[1]) / 2 | 0; if (x >= 0 && y >= 0 && x < W && y < H) goal[y * W + x] = 1; }
    while (st.length) { const i = st.pop(); const x = i % W; const y = (i - x) / W; if (goal[i] || x === 0 || y === 0 || x === W - 1 || y === H - 1) return true; for (const e of [i - 1, i + 1, i - W, i + W]) if (!s[e] && m.T[l * P + e]) { s[e] = 1; st.push(e); } }
    return false;
  };
  for (const c of changed) for (const p of after) {
    if (p.kind !== 'pad' || !board.pourNets[p.net + '|' + p.layers[0]] || seen.has(p.id) || !p.layers.some((l) => c.layers.includes(l)) || gap(c.s, p.s) > 60) continue; seen.add(p.id);
    if (islands(after.filter((o) => o.net === p.net && gap(o.s, p.s) < 400), p.net).find((i) => i.includes(p)).some((o) => o.kind === 'via' || o.kind === 'thpad')) continue; // wired to a via already
    if (!reach(after, p)) { const q = before.find((o) => o.id === p.id); if (q && reach(before, q)) out.push(p.label); }
  }
  return out;
}

// Copper of a poured net is not rerouted as a whole: a removed via gets a legal one close by, and what hung on the removed pieces is
// joined to it again. Returns null or a failure.
function repairPour(board, base, st, net, gone, movedParts, o) {
  const mine = () => st.items.filter((x) => x.net === net); const put = (r, w) => { for (const [l, ww, x1, y1, x2, y2] of r.segs) st.items.push(trackItem(newId(), net, l, ww, x1, y1, x2, y2, { fresh: true })); for (const [x, y] of r.vias) st.items.push(viaItem(newId(), net, x, y, o.via.h, o.via.d, board.layers, { fresh: true })); void w; };
  const isl = (x) => islands(mine(), net).find((i) => i.includes(x)); const plane = (i) => i.some((x) => x.kind === 'via' || x.kind === 'thpad');
  const join = (A, B) => { let best = null; for (const window of [120, 260]) { const r = connectOnce(board, st.items, net, A, B, { ...o, window }); if (!r.fail) { best = r; break; } } if (!best) return false; put(best); return true; };
  for (const v of gone.filter((x) => x.kind === 'via')) {
    const R = 90; const win = [Math.floor(v.x - R), Math.floor(v.y - R), Math.ceil(v.x + R), Math.ceil(v.y + R)]; const m = masks(board, st.items, net, win, { w: o.w, via: o.via }); const c = [];
    for (let i = 0; i < m.P; i++) if (m.V[i]) { const x = win[0] + (i % m.W); const y = win[1] + Math.floor(i / m.W); c.push([Math.hypot(x - v.x, y - v.y), x, y]); } c.sort((a, b) => a[0] - b[0]); let done = null;
    const exact = viaItem(newId(), net, v.x, v.y, o.via.h, o.via.d, board.layers, { fresh: true, ...(v.type ? { type: v.type } : {}) }); if (!legal(board, st.items, [exact])) done = exact; else if (c.length) done = viaItem(newId(), net, c[0][1], c[0][2], o.via.h, o.via.d, board.layers, { fresh: true, ...(v.type ? { type: v.type } : {}) });
    if (!done) return { net, why: 'no place for a legal via near (' + [v.x, v.y].map(Math.round) + ')', island: [net + ' via'], pads: [] }; const touched = mine().filter((x) => gap(x.s, v.s) <= 0); st.items.push(done);
    for (const t of touched) if (st.items.includes(t) && !isl(t).includes(done) && !join(isl(t), [done])) return { net, why: 'its replacement via cannot be connected', island: [t.label], pads: [] };
  }
  const wired = new Map(); for (const i of islands(base.items, net)) if (plane(i)) for (const x of i) if (x.kind === 'pad') wired.set(x.id, true);
  for (const p of mine().filter((x) => x.kind === 'pad' && wired.has(x.id))) { const i = isl(p); if (plane(i)) continue; const to = mine().filter((x) => !i.includes(x) && (x.kind === 'via' || x.kind === 'thpad')).sort((a, b) => bbGap(a.s.bb, p.s.bb) - bbGap(b.s.bb, p.s.bb)).slice(0, 4); let ok = false; for (const t of to) if (join(i, [t])) { ok = true; break; } if (!ok) return { net, why: 'the pad lost its connection to the plane', island: [p.label], pads: [p] }; }
  return null;
}
const VARIANTS = [{}, { layerCost: { 1: 1, 2: 2.5 } }, { layerCost: { 1: 2.5, 2: 1 } }, { viaCost: 25 }, { layerCost: { 1: 3, 2: 1, 15: 1.3, 16: 1.3 }, viaCost: 40 }, { layerCost: { 15: 1.2, 16: 1.2 }, viaCost: 30 }];
const rng = (s) => () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; };

// req: { nets: [], rip?: "all"|"faulty"|"none" (default "all"), ripNets?: [] (reroute them completely), fixNets?: [] (redo only their faulty copper), remove?: [ids], moves?: {REF: {x, y, rot}}, allowMove?: ["REF"],
//        width?: mil | {net: mil}, via?: "default"|"min"|[d, h], budgetMs? }
export function propose(raw, req) {
  const t0 = now(); const ids = new Set([...raw.lines, ...raw.vias].map((x) => x[0])); const lost = (req.remove || []).filter((i) => !ids.has(i)); if (lost.length) throw Object.assign(new Error('no such track or via: ' + lost.join(', ')), { code: 'NOT_FOUND' }); const budget = req.budgetMs || 20000; const base = buildBoard(raw); const nets = [...new Set(req.nets || [])]; const known = new Set(base.items.map((o) => o.net));
  const bad = nets.filter((n) => !known.has(n)); for (const n of [...(req.fixNets || []), ...(req.ripNets || [])]) if (!known.has(n)) bad.push(n); if (bad.length) throw Object.assign(new Error('unknown net: ' + bad.join(', ')), { code: 'NOT_FOUND', next: 'take net names from board_brief or explain_drc' });
  for (const r of [...Object.keys(req.moves || {}), ...(req.allowMove || [])]) if (!base.comps[r]) throw Object.assign(new Error('unknown part: ' + r), { code: 'NOT_FOUND' });
  const locked = Object.keys(req.moves || {}).concat(req.allowMove || []).filter((r) => base.comps[r].locked); if (locked.length) throw Object.assign(new Error('locked in the editor: ' + locked.join(', ')), { code: 'LOCKED', next: 'ask the user before unlocking' });
  if (base.incomplete.length) throw Object.assign(new Error('the board could not be read completely: ' + base.incomplete.join('; ')), { code: 'MODEL_INCOMPLETE', next: 'do not route offline on this board; tell the user' });
  const via = viaFor(base.rules, req.via); const warnings = [...base.rules.warnings, ...(raw.notes || [])];
  for (const [r, m] of Object.entries(req.moves || {})) { const it = compItems(base.comps[r], base.layers, m); const bb = boxOf(it); for (const k of raw.comps) if (k.ref !== r && k.layer === base.comps[r].layer && k.pads.length && !(req.moves || {})[k.ref]) { const b = boxOf(compItems(k, base.layers)); if (b[2] > bb[0] && b[0] < bb[2] && b[3] > bb[1] && b[1] < bb[3]) throw Object.assign(new Error(`${r} would lie on ${k.ref}`), { code: 'PARTS_OVERLAP', next: 'choose another position' }); } }
  const first = attempt(raw, base, nets, req, via, req.moves || {}, t0 + budget * (req.allowMove && req.allowMove.length ? 0.4 : 1));
  let best = first.ok ? first : null; let tried = null;
  if (!best && req.allowMove && req.allowMove.length) { tried = searchPlacement(raw, base, nets, req, via, t0 + budget); best = tried.best; }
  if (!best) return { ok: false, code: 'NO_ROUTE', rev: base.rev, ...explainFail(base, first, req, via), placementsTried: tried ? tried.count : undefined, ms: now() - t0 };
  return finish(base, best, req, via, warnings, now() - t0);
}

function attempt(raw, base, nets, req, via, moves, until) {
  const board = Object.keys(moves).length ? buildBoard(raw, { moves }) : base; const rip = req.rip || 'all'; const removed = []; let items = board.items.slice(); const drop = new Set(req.remove || []);
  const poured = (n) => isPourNet(board, n); const movedParts = new Set(Object.keys(moves)); const ripSet = new Set([...(req.ripNets || []), ...(rip === 'all' ? nets : [])].filter((n) => !poured(n)));
  const fix = new Set([...(req.fixNets || []), ...(rip === 'faulty' ? nets : []), ...[...nets, ...(req.ripNets || [])].filter(poured)]);
  if (fix.size) for (const f of checkBoard(board, { only: (o) => fix.has(o.net) })) if (isHard(f)) for (const o of [f.a, f.b]) if (o && copper(o) && fix.has(o.net)) drop.add(o.id);
  const oldPads = base.items.filter((o) => movedParts.has(o.comp)); // tracks that ended on a moved pad go too
  for (const o of items) if (copper(o) && (ripSet.has(o.net) || drop.has(o.id) || oldPads.some((p) => p.net === o.net && sharesLayer(p, o) && gap(p.s, o.s) <= 0))) removed.push(o);
  const lock = removed.filter((o) => o.locked); if (lock.length) throw Object.assign(new Error('locked copper is in the way: ' + lock.slice(0, 4).map((o) => o.label + ' ' + o.id).join(', ')), { code: 'LOCKED', next: 'ask the user to unlock it, or leave that net out' });
  const all = [...new Set([...nets, ...removed.map((o) => o.net)])].filter((n) => n && !poured(n)); const pourGone = [...new Set(removed.map((o) => o.net))].filter((n) => n && poured(n));
  const gone = new Set(removed); items = items.filter((o) => !gone.has(o)); if (removed.length) prune(items, [...new Set(removed.map((o) => o.net))], removed, (n) => isPourNet(board, n));
  const widthOf = (n) => { const w = req.width && typeof req.width === 'object' ? req.width[n] : req.width; if (w) return Math.max(board.rules.track.min, w); const old = base.items.filter((o) => o.kind === 'track' && o.net === n).map((o) => o.w).sort((a, b) => a - b); return Math.max(board.rules.track.min, old.length ? old[old.length >> 1] : board.rules.track.def); };
  let best = null; let fail = null; let runs = 0; const todo = all.filter((n) => islands(items, n).filter(hasPad).length > 1); const score = Object.fromEntries(todo.map((n) => [n, 0])); const rand = rng(7);
  const span = (n) => { const p = items.filter((o) => o.net === n && (o.kind === 'pad' || o.kind === 'thpad')).map((o) => center(o.s)); return Math.max(...p.map((q) => q[0])) - Math.min(...p.map((q) => q[0])) + Math.max(...p.map((q) => q[1])) - Math.min(...p.map((q) => q[1])); };
  let order = todo.slice().sort((a, b) => span(a) - span(b)); const maxRuns = todo.length < 2 ? VARIANTS.length : req.maxAttempts || 400; const seen = new Set(); let dry = 0;
  while (runs < maxRuns && dry < 60) {
    if (runs && now() > until) break; const pickV = Object.fromEntries(todo.map((n) => [n, runs === 0 ? 0 : todo.length < 2 ? runs : Math.floor(rand() * VARIANTS.length)])); const sig = order.map((n) => n + pickV[n]).join(); runs++;
    if (!seen.has(sig)) {
      seen.add(sig); dry = 0; const st = { items: items.slice(), removed: removed.slice() }; let cost = 0; let bad = null; const nets_ = {};
      for (const n of pourGone) { const f = repairPour(board, base, st, n, removed.filter((o) => o.net === n), movedParts, { w: widthOf(n), via, bend: 10, viaCost: 60 }); if (f) { bad = { ok: false, ...f, st }; score[n] = 0; break; } }
      if (!bad) for (const n of order) { const r = connectNet(board, st, n, { w: widthOf(n), via, bend: 10, viaCost: 60, ...VARIANTS[pickV[n]], ...(req.engine || {}) }); cost += r.len + 80 * r.vias; nets_[n] = { len: Math.round(r.len), vias: r.vias, necked: r.necked }; if (!r.ok) { bad = { net: n, ...r, st }; break; } if (best && cost >= best.cost) { bad = { worse: true }; break; } }
      if (bad && pourGone.includes(bad.net)) { fail = { ...bad, done: 99 }; break; }
      if (bad && !bad.worse) { score[bad.net] += 1; const done = Object.keys(nets_).length; if (!fail || done > fail.done) fail = { ...bad, done }; if (done === 1 && todo.length > 1) { fail = { ...bad, done: 99 }; score[bad.net] += 1; } } // failed as the very first net: no order can help
      if (!bad) best = { ok: true, board, st, cost, order, moves, nets: nets_ };
    } else { dry++; runs--; }
    // The net that failed most goes first, with some noise so that other orders are tried too.
    order = todo.slice().sort((a, b) => score[b] + rand() * 2.2 - score[a] - rand() * 2.2); if (best && runs > 25 && todo.length > 1 && best.at && runs - best.at > 25) break; if (best && !best.at) best.at = runs;
  }
  if (best) { best.runs = runs; return best; } return { ok: false, board, fail, runs, items };
}

function explainFail(base, first, req, via) {
  const f = first.fail; if (!f) return { summary: 'nothing to route', next: 'check the net names' };
  const pads = (f.pads || []).slice(0, 2); const w = Math.max(base.rules.track.min, 7.874); const items = f.st ? f.st.items : first.items; const stuck = [];
  for (const p of pads) {
    const e = escape(first.board, items, p, { w, via }); stuck.push({ pad: p.label, net: p.net, viaSites: e.sites, canLeaveArea: e.edge, blockers: e.blockers.filter((b) => b.part || !String(b.item.id).startsWith('new')).slice(0, 4).map((b) => ({ what: b.part ? 'part ' + b.part : b.item.label + ' ' + b.item.id, id: b.part ? undefined : b.item.id, part: b.part || undefined, viaSitesIfGone: b.sites })) });
  }
  const parts = [...new Set((first.board.items || []).filter((o) => o.kind === 'pad' && (req.nets || []).includes(o.net)).map((o) => o.comp))].filter((r) => r && base.comps[r].pads.length <= 3 && !(req.allowMove || []).includes(r)).slice(0, 5);
  const top = stuck[0] && stuck[0].blockers[0];
  return { summary: `no legal route for ${f.net} from ${(f.island || []).slice(0, 3).join(', ') || 'its start'} (${f.why}) after ${first.runs} attempts`, stuck, next: [top ? `free the way: ${top.what}` : null, parts.length ? `let a small part move: allowMove ${JSON.stringify(parts)}` : null, 'or allow another net to be rerouted: ripNets'].filter(Boolean).join('; ') };
}

function searchPlacement(raw, base, nets, req, via, until) {
  const ref = req.allowMove[0]; const c = base.comps[ref]; const mine = new Set(c.pads.map((p) => p[2]).filter(Boolean)); const rest = base.items.filter((o) => o.comp !== ref && !(copper(o) && (mine.has(o.net) || nets.includes(o.net))));
  const idx = new Index(rest); const mates = base.items.filter((o) => o.comp && o.comp !== ref && (o.kind === 'pad' || o.kind === 'thpad') && mine.has(o.net) && !isPourNet(base, o.net)); if (!mates.length) return { best: null, count: 0 };
  let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity; for (const m of mates) { x0 = Math.min(x0, m.s.bb[0]); y0 = Math.min(y0, m.s.bb[1]); x1 = Math.max(x1, m.s.bb[2]); y1 = Math.max(y1, m.s.bb[3]); }
  const R = req.moveRadius || 300; const step = 10; const cand = []; const side = c.layer; const bodies = base.raw.comps.filter((k) => k.ref !== ref && k.layer === side && k.pads.length).map((k) => { const it = compItems(k, base.layers); return [Math.min(...it.map((o) => o.s.bb[0])) - 6, Math.min(...it.map((o) => o.s.bb[1])) - 6, Math.max(...it.map((o) => o.s.bb[2])) + 6, Math.max(...it.map((o) => o.s.bb[3])) + 6]; });
  const edge = base.outline ? base.outline.reduce((a, p) => [Math.min(a[0], p[0]), Math.min(a[1], p[1]), Math.max(a[2], p[0]), Math.max(a[3], p[1])], [Infinity, Infinity, -Infinity, -Infinity]) : null;
  for (const dr of [0, 90, 180, 270]) for (let x = Math.floor((x0 - R) / step) * step; x <= x1 + R; x += step) for (let y = Math.floor((y0 - R) / step) * step; y <= y1 + R; y += step) {
    const it = compItems(c, base.layers, { x, y, rot: c.rot + dr }); const bb = it.reduce((a, o) => [Math.min(a[0], o.s.bb[0]), Math.min(a[1], o.s.bb[1]), Math.max(a[2], o.s.bb[2]), Math.max(a[3], o.s.bb[3])], [Infinity, Infinity, -Infinity, -Infinity]);
    if (edge && (bb[0] < edge[0] + 20 || bb[1] < edge[1] + 20 || bb[2] > edge[2] - 20 || bb[3] > edge[3] - 20)) continue; if (bodies.some((b) => b[2] > bb[0] && b[0] < bb[2] && b[3] > bb[1] && b[1] < bb[3])) continue;
    // The whole area under the part must be free of foreign copper on its side: tracks or vias between its pads are asking for trouble.
    const env = { net: '', kind: 'pad', layers: [side], s: { core: [[bb[0], bb[1]], [bb[2], bb[1]], [bb[2], bb[3]], [bb[0], bb[3]]], r: 0, closed: true, bb } }; let ok = true; for (const o of idx.near(bb, 14)) { if ((o.layers.includes(side) && pairFault(base.rules, env, o)) || it.some((p) => { const f = pairFault(base.rules, p, o); return f && isHard(f); })) { ok = false; break; } } if (!ok) continue;
    let s = 0; for (const n of mine) { const p = it.find((o) => o.net === n); const m = mates.filter((o) => o.net === n); if (p && m.length) s += Math.min(...m.map((o) => gap(o.s, p.s))); } cand.push([s, { x, y, rot: ((c.rot + dr) % 360 + 360) % 360 }]);
  }
  cand.sort((a, b) => a[0] - b[0]); const picked = []; let best = null; let count = 0;
  for (const [, m] of cand) {
    if (picked.some((p) => p.rot === m.rot && Math.abs(p.x - m.x) + Math.abs(p.y - m.y) < 40)) continue; if (count && now() > until) break; picked.push(m); count++; if (count > 24) break;
    const slice = Math.max(1500, (until - now()) / Math.max(4, 12 - count)); const r = attempt(raw, base, [...new Set([...nets, ...[...mine].filter((n) => !isPourNet(base, n))])], req, via, { ...(req.moves || {}), [ref]: m }, Math.min(until, now() + slice)); if (r.ok && (!best || r.cost < best.cost)) best = r;
  }
  return { best, count, legal: cand.length };
}

function finish(base, best, req, via, warnings, ms) {
  const { st, board } = best; const gone = new Set(st.removed.map((o) => o.id)); const items = st.items.filter((o) => !gone.has(o.id)); const fresh = items.filter((o) => o.fresh);
  const moved = new Set(Object.keys(best.moves)); const edgePads = (o) => moved.has(o.comp); const all1 = checkBoard({ ...board, items }, { edgePads }); const all0 = checkBoard(base, { edgePads }); const after = all1.filter(isHard); const before = all0.filter(isHard); const key = (f) => [f.type, f.a.id, f.b ? f.b.id : ''].sort().join(); const old = new Set(all0.map(key));
  const created = after.filter((f) => !old.has(key(f))); const review = all1.filter((f) => f.approx && !old.has(key(f)) && (f.a.fresh || f.b.fresh || moved.has(f.a.comp) || moved.has(f.b.comp))); const changed = [...fresh, ...items.filter((o) => moved.has(o.comp) && isCopper(o.layers[0]))];
  const risk = pourRisk(board, base.items, items, changed); if (risk.length) warnings.push('new copper may cut these pads off their pour: ' + risk.join(', ') + '. Check unrouted after applying; a ground via beside the pad fixes it');
  for (const [n, v] of Object.entries(best.nets)) if (v.necked) warnings.push(`${n}: a connection uses ${r3(v.necked)} mil track because the normal width does not fit`);
  const len = (list, n) => Math.round(list.filter((o) => o.kind === 'track' && o.net === n).reduce((s, o) => s + Math.hypot(o.b[0] - o.a[0], o.b[1] - o.a[1]), 0)); const touched = [...new Set([...fresh, ...st.removed].map((o) => o.net))];
  const rec = (o) => (o.kind === 'track' ? ['T', o.net, o.layers[0], r3(o.w), ...[...o.a, ...o.b].map(r3)] : ['V', o.net, r3(o.x), r3(o.y), r3(o.h), r3(o.d), ...(o.type ? [o.type] : [])]);
  const own = touched.filter((n) => board.ownRules.has(n)); if (own.length) warnings.push('these nets have their own design rules, which are NOT checked offline: ' + own.join(', ') + '. Only the editor DRC can confirm them');
  return {
    ok: !created.length && !review.length, code: created.length ? 'NEW_VIOLATIONS' : review.length ? 'NEEDS_REVIEW' : undefined, rev: base.rev,
    ops: { delete: st.removed.filter((o) => !o.fresh).map((o) => o.id), move: Object.entries(best.moves).map(([ref, m]) => ({ ref, id: base.comps[ref].id, from: { x: base.comps[ref].x, y: base.comps[ref].y, rot: base.comps[ref].rot }, to: { x: base.comps[ref].x, y: base.comps[ref].y, rot: base.comps[ref].rot, ...m } })), create: fresh.map(rec) },
    inverse: { create: st.removed.filter((o) => !o.fresh).map(rec), remove: fresh.map(rec) },
    report: {
      nets: Object.fromEntries(touched.map((n) => [n, { lengthMil: [len(base.items, n), len(items, n)], vias: [base.items.filter((o) => o.kind === 'via' && o.net === n).length, items.filter((o) => o.kind === 'via' && o.net === n).length], open: isPourNet(board, n) ? 'pour' : islands(items, n).filter(hasPad).length > 1 }])),
      violations: { before: before.length, after: after.length, new: [...created, ...review].map(describe) }, via: [r3(via.d), r3(via.h)], attempts: best.runs,
    },
    warnings, ms, request: req,
  };
}
