// The high-level tools (board_brief ... undo_proposal). Shared by the MCP server (scripts/mcp.mjs) and `eda.mjs tool`.
// ctx = { run(snippet, args, timeoutMs) -> value | throws, dir: folder for proposals and pictures, png(svgFile, pngFile, size)? }
import fs from 'node:fs';
import path from 'node:path';
import { buildBoard, islands, hasPad, layerName, looseEnds } from './board.mjs';
import { checkBoard, describe, rootCauses, nameOf, isHard } from './check.mjs';
import { escape } from './router.mjs';
import { propose, viaFor } from './plan.mjs';
import { previewSvg } from './preview.mjs';
import { capsule, gap } from './geom.mjs';

const r1 = (n) => Math.round(n * 10) / 10;
export class ToolError extends Error { constructor(code, message, next, extra) { super(message); this.code = code; this.next = next; this.extra = extra; } }
const file = (ctx, ...p) => { const f = path.join(ctx.dir, ...p); fs.mkdirSync(path.dirname(f), { recursive: true }); return f; };
const LIMIT = 8000; // characters, about 2000 tokens

async function load(ctx, a) { const raw = await ctx.run('board-model', a.pcbName ? { pcbName: a.pcbName } : {}, 120000); fs.writeFileSync(file(ctx, 'board-model.json'), JSON.stringify(raw)); return raw; }
function readProposal(ctx, id) { if (!/^P\d+$/.test(String(id))) throw new ToolError('NOT_FOUND', 'proposal ids look like P7'); try { return JSON.parse(fs.readFileSync(path.join(ctx.dir, 'proposals', id + '.json'), 'utf8')); } catch { throw new ToolError('NOT_FOUND', 'no proposal ' + id, 'call propose_route first'); } }
const saveProposal = (ctx, p) => fs.writeFileSync(file(ctx, 'proposals', p.id + '.json'), JSON.stringify(p));
function nextId(ctx) { let n = 0; try { for (const f of fs.readdirSync(path.join(ctx.dir, 'proposals'))) { const m = /^P(\d+)\.json$/.exec(f); if (m) n = Math.max(n, +m[1]); } } catch { /* first one */ } return 'P' + (n + 1); }

// ---- DRC joined with the model: names instead of ids, duplicates merged
export function explainDrc(raw, drc, { nets, limit = 25 } = {}) {
  const b = buildBoard(raw); const byId = new Map(); for (const o of b.items) { byId.set(o.id, o); if (o.pid) byId.set(String(o.pid), o); const c = o.comp && b.comps[o.comp]; if (c && o.pid) byId.set(String(o.pid).startsWith(c.id) ? o.pid : c.id + o.pid, o); }
  const comp = Object.fromEntries(raw.comps.map((c) => [c.id, c.ref])); const find = (id) => byId.get(id) || null; const m = new Map(); const other = {}; let hidden = 0;
  for (const [type, layers, x, y, i1, t1, i2, t2, g, need] of drc.violations) {
    const tear = /tear/i.test(t1 + t2); const pour = /copper region|plane|pour/i.test(t1 + t2); const a = find(i1); const c = i2 ? find(i2) : null;
    const nm = (o, id, t) => (o ? nameOf(o) : comp[String(id).slice(0, 16)] ? `${t || 'object'} in ${comp[String(id).slice(0, 16)]}` : `${t || 'object'} ${String(id).slice(0, 16)}`);
    const kind = tear ? 'teardrop' : /via size/i.test(type) ? 'via-size' : /connection/i.test(type) ? 'open' : pour ? 'pour' : /netlist/i.test(type) ? 'netlist' : g === 0 ? 'short' : 'clearance'; if (tear) { other.teardrop = (other.teardrop || 0) + 1; }
    const on = [a, c].map((o) => (o ? o.net : null)); if (nets && nets.length && !on.some((n) => nets.includes(n))) { hidden++; continue; }
    const key = [kind, ...[i1, i2].sort()].join('|'); const old = m.get(key); if (old && (old.gap === null || g === null || old.gap <= g)) { old.n++; continue; }
    const text = kind === 'via-size' && a && a.kind === 'via' ? `via too small: ${nameOf(a)}, minimum ${r1(b.rules.via.minD)}/${r1(b.rules.via.minH)}` : kind === 'open' ? `open end: ${nm(a, i1, t1)}` : `${kind === 'short' ? 'SHORT ' : ''}${nm(a, i1, t1)} ${kind === 'short' ? 'touches' : 'near'} ${nm(c, i2, t2)}${g ? `, gap ${r1(g)}` : ''}${need && kind !== 'short' ? `, needs ${r1(need)}` : ''}`;
    m.set(key, { kind, gap: g, at: [x, y], layers: (layers || []).filter((l) => l !== 12).map(layerName).join('/'), text, ids: [i1, i2].filter(Boolean), objs: [a, c], n: (old ? old.n : 0) + 1 });
  }
  const rank = ['short', 'netlist', 'open', 'via-size', 'clearance', 'pour', 'teardrop']; const list = [...m.values()].sort((p, q) => rank.indexOf(p.kind) - rank.indexOf(q.kind) || (p.gap || 0) - (q.gap || 0)); const count = {}; for (const v of list) count[v.kind] = (count[v.kind] || 0) + 1;
  // A pad without a net that is tied to one is worth a second look: it can be a function pin (soft start, feedback), not a spare.
  const pins = list.filter((v) => v.kind === 'short' && v.objs.some((o) => o && !o.net && (o.kind === 'pad' || o.kind === 'thpad'))).map((v) => { const p = v.objs.find((o) => o && !o.net); const q = v.objs.find((o) => o && o !== p); return `${p.label}${b.comps[p.comp] && b.comps[p.comp].part ? ' of ' + b.comps[p.comp].part : ''} has no net but touches ${q ? q.net : '?'}: look the pin up in the datasheet`; });
  const pairs = list.filter((v) => v.objs[0] && v.objs[1]).map((v) => ({ type: v.kind, a: v.objs[0], b: v.objs[1] }));
  return { count, pins, hidden, keys: list.slice(0, limit).map((v) => [v.kind, v.objs.map((o, i) => (o ? [o.net, o.kind, o.comp ? o.label : o.at || o.s.bb.map((n) => Math.round(n / 5)).join(':')].join('/') : v.ids[i])).sort().join('~')].join('|')), kinds: list.slice(0, limit).map((v) => v.kind), roots: rootCauses(pairs).filter((r) => r.faults.length > 1).slice(0, 6).map((r) => ({ what: nameOf(r.item), id: r.item.id, faults: r.faults.length })), total: list.length, list: list.slice(0, limit).map((v) => `${v.text}${v.layers ? ', ' + v.layers : ''} at (${v.at}) [${v.ids.map((i) => i.slice(0, 20)).join(' ')}]`) };
}

// ---- copper that disappeared or came back after a reload; merged straight pieces are not a difference
export function reloadDiff(before, after) {
  const cover = (one, many) => { const c = many.filter((m) => m[1] === one[1] && m[2] === one[2]).map((m) => ({ s: capsule(m[4], m[5], m[6], m[7], m[3]) })); const L = Math.hypot(one[6] - one[4], one[7] - one[5]); const n = Math.max(1, Math.ceil(L / 3)); for (let i = 0; i <= n; i++) { const p = { core: [[one[4] + (one[6] - one[4]) * i / n, one[5] + (one[7] - one[5]) * i / n]], r: 0, closed: false }; if (!c.some((x) => gap(x.s, p) <= 0)) return false; } return true; };
  const t = (l) => `${l[1]} ${layerName(l[2])} (${r1(l[4])},${r1(l[5])}) to (${r1(l[6])},${r1(l[7])})`; return { lost: before.filter((l) => !cover(l, after)).map(t), returned: after.filter((l) => !cover(l, before)).map(t), lostRecords: before.filter((l) => !cover(l, after)).map((l) => ['T', ...l.slice(1)]) };
}
const drcLine = (d) => `DRC ${d.state}: ${d.total} violation(s), ${d.unrouted === null ? 'unrouted unknown' : d.unrouted + ' unrouted'}`;

const S = (type, description, more) => ({ type, description, ...more }); const strs = (d) => S('array', d, { items: { type: 'string' } });
const pcbName = S('string', 'PCB name; default: the board in the active tab');
const viaArg = { description: '"default" (board default), "min" (smallest the rules allow) or [diameter, hole] in mil', anyOf: [{ type: 'string', enum: ['default', 'min'] }, { type: 'array', items: { type: 'number' }, minItems: 2, maxItems: 2 }] };

export const TOOLS = {
  board_brief: {
    write: false, description: 'Start here. One short summary of the open board: layers, design rules, size, offline clearance faults, undersized vias, open nets. Reads only.', input: { pcbName },
    async run(ctx, a) {
      const raw = await load(ctx, a); const b = buildBoard(raw); const all = checkBoard(b); const f = all.filter(isHard); const n = {}; for (const x of f) n[x.type] = (n[x.type] || 0) + 1; const R = b.rules; const vias = {}; for (const v of raw.vias) { const k = `${r1(v[5])}/${r1(v[4])}`; vias[k] = (vias[k] || 0) + 1; }
      const nets = [...new Set(b.items.map((o) => o.net).filter(Boolean))]; const poured = new Set(raw.pours.map((p) => p[0])); const open = nets.filter((x) => !poured.has(x) && islands(b.items, x).filter(hasPad).length > 1);
      return { summary: `${raw.pcb}: ${raw.layers.length} layers, ${raw.comps.length} parts, ${raw.lines.length} tracks, ${raw.vias.length} vias, ${nets.length} nets. Offline check: ${f.length ? Object.entries(n).map(([k, v]) => v + ' ' + k).join(', ') : 'no fault'}.`, rev: b.rev,
        rules: { name: raw.rulesName, trackMin: r1(R.track.min), viaMin: `${r1(R.via.minD)}/${r1(R.via.minH)}`, viaDefault: `${r1(R.via.defD)}/${r1(R.via.defH)}`, trackToTrack: r1(R.clearance['track|track'] || 0), trackToPad: r1(R.clearance['track|pad'] || 0), trackToVia: r1(R.clearance['track|via'] || 0), holeToHole: r1(R.holeToHole), unit: 'mil' },
        layers: raw.layers.map((l) => layerName(l) + (raw.pours.some((p) => p[1] === l) ? ` (pour ${[...new Set(raw.pours.filter((p) => p[1] === l).map((p) => p[0]))].join(', ')})` : '')), viaSizes: vias, openNets: open.slice(0, 20), worst: f.slice(0, 6).map(describe), looseEnds: looseEnds(b).slice(0, 8).map((e) => `${nameOf(e.item)} at (${e.at.map(Math.round)}) ${e.item.id}`), borderline: all.length - f.length || undefined, warnings: [...R.warnings, ...(raw.notes || []), ...(raw.arcs ? [raw.arcs + ' arc track(s) are obstacles only'] : [])], next: f.length || open.length ? ['explain_drc for the editor\'s own result'] : ['explain_drc to confirm with the editor DRC'] };
    },
  },
  explain_drc: {
    write: false, description: 'Runs the editor DRC and explains it: which net touches which, actual and required gap, duplicates merged, the objects behind most errors first. Recalculates first, because results right after an edit can be wrong. Reads only.', input: { pcbName, nets: strs('only faults on these nets'), limit: S('integer', 'lines to return, default 25', { minimum: 1, maximum: 60 }) },
    async run(ctx, a) {
      const raw = await load(ctx, a); const d = await ctx.run('drc-raw', a.pcbName ? { pcbName: a.pcbName } : {}, 180000); const e = explainDrc(raw, d, { nets: a.nets, limit: Math.min(60, a.limit || 25) }); const next = [];
      if (e.count.short || e.count.clearance || e.count['via-size']) next.push('propose_route {nets:[...]} for the nets of one cluster; use fixNets for a net where only the faulty copper should be redone'); if (e.count.teardrop) next.push('clean_teardrops {mode:"count"}: deleted tracks leave their teardrops behind'); if (d.unrouted) next.push('propose_route for the unrouted nets');
      return { summary: drcLine(d) + (e.total ? ` = ${Object.entries(e.count).map(([k, v]) => v + ' ' + k).join(', ')}` : ''), passed: d.state === 'passed' && !d.total && d.unrouted === 0, rev: raw.rev, faults: e.list, more: e.total > e.list.length ? e.total - e.list.length : undefined, onOtherNets: e.hidden || undefined, mostInvolved: e.roots, checkThesePins: e.pins, unrouted: d.ratlines.slice(0, 12).map((r) => `${r[0]} (${r[1]},${r[2]}) to (${r[3]},${r[4]})`), failedRules: d.failedRules || undefined, next };
    },
  },
  find_blockers: {
    write: false, description: 'Why can a pad not be routed? Counts the legal via positions it can reach and names the single object (via, track or part) whose removal opens the most. Reads only.', input: { pads: strs('pads as REF.PIN, e.g. ["U3.16"]; at most 6'), via: viaArg, width: S('number', 'track width in mil, default 8'), pcbName }, required: ['pads'],
    async run(ctx, a) {
      const raw = await load(ctx, a); const b = buildBoard(raw); const via = viaFor(b.rules, a.via); const w = Math.max(b.rules.track.min, a.width || 7.874);
      const out = a.pads.slice(0, 6).map((p) => { const pad = b.items.find((o) => o.label === p && (o.kind === 'pad' || o.kind === 'thpad')); if (!pad) return { pad: p, error: 'no such pad' }; const rest = b.items.filter((o) => !(o.net === pad.net && (o.kind === 'track' || o.kind === 'via'))); const e = escape(b, rest, pad, { w, via }); return { pad: p, net: pad.net, legalViaPositions: e.sites, canLeaveOnItsLayer: e.edge, blockers: e.blockers.slice(0, 5).map((x) => ({ what: x.part ? 'part ' + x.part : nameOf(x.item), id: x.part ? undefined : x.item.id, viaPositionsIfGone: x.sites })) }; });
      return { summary: out.map((o) => (o.error ? `${o.pad}: ${o.error}` : `${o.pad}: ${o.legalViaPositions} legal via positions${o.legalViaPositions || o.canLeaveOnItsLayer ? '' : ', enclosed'}${o.blockers[0] && !o.legalViaPositions ? `; main blocker ${o.blockers[0].what}` : ''}`)).join('. '), via: [r1(via.d), r1(via.h)], pads: out, note: 'its own net\'s tracks and vias are ignored', next: ['propose_route with ripNets (net of the blocker) or allowMove (part)'] };
    },
  },
  propose_route: {
    write: false, description: 'Computes a repair offline and saves it as a proposal (P1, P2, ...). Never changes the board. New copper is checked against the board\'s default clearance, via, hole and edge rules; pours, teardrops and rules set for single nets are not modelled, so the editor DRC after applying has the last word. If no legal route exists it says what blocks it. Takes up to budgetSeconds.',
    input: { nets: strs('nets to reroute completely (their tracks and vias are redrawn)'), fixNets: strs('nets where only the faulty copper is redone, e.g. a supply net with one bad via'), remove: strs('ids of single tracks or vias to delete, e.g. loose ends'), ripNets: strs('other nets that may be rerouted completely to make room'), allowMove: strs('ONE small part that may be moved, e.g. ["JP1"]. Ask the user first'), moves: S('object', 'fixed moves in mil, e.g. {"C5": {"rot": 0}} or {"C68": {"x": -540, "y": 124}}', { additionalProperties: { type: 'object', properties: { x: { type: 'number' }, y: { type: 'number' }, rot: { type: 'number' } } } }), via: viaArg, width: { description: 'track width in mil, or per net {"CAN_H": 8}; default: the width the net has now', anyOf: [{ type: 'number' }, { type: 'object', additionalProperties: { type: 'number' } }] }, budgetSeconds: S('number', 'search time, default 20', { minimum: 2, maximum: 120 }), pcbName },
    async run(ctx, a) {
      const raw = await load(ctx, a); let p; if (!(a.nets || []).length && !(a.fixNets || []).length && !(a.remove || []).length && !a.moves) throw new ToolError('BAD_ARGS', 'propose_route needs nets, fixNets, remove or moves'); const req = { nets: a.nets || [], remove: a.remove, fixNets: a.fixNets, ripNets: a.ripNets, allowMove: a.allowMove, moves: a.moves, via: a.via, width: a.width, budgetMs: 1000 * Math.min(120, a.budgetSeconds || 20) };
      if (a.allowMove && a.allowMove.length > 1) throw new ToolError('BAD_ARGS', 'allowMove takes one part at a time');
      try { p = propose(raw, req); } catch (e) { if (e.code) throw new ToolError(e.code, e.message, e.next); throw e; }
      if (!p.ops) return { ...p, ok: false }; const id = nextId(ctx); const full = { id, uuid: raw.uuid, pcb: raw.pcb, at: new Date().toISOString(), state: 'proposed', ...p }; saveProposal(ctx, full); fs.writeFileSync(file(ctx, 'proposals', id + '.board.json'), JSON.stringify(raw)); const R = p.report;
      return { ok: p.ok, code: p.code, proposalId: id, rev: p.rev, summary: `${id}: delete ${p.ops.delete.length}, ${p.ops.move.length ? 'move ' + p.ops.move.map((m) => `${m.ref} to (${r1(m.to.x)}, ${r1(m.to.y)}) rot ${r1(m.to.rot)}`).join(', ') + ', ' : ''}create ${p.ops.create.length}. Offline faults ${R.violations.before} -> ${R.violations.after}, new: ${R.violations.new.length}.`,
        nets: Object.fromEntries(Object.entries(R.nets).map(([n, v]) => [n, `${v.lengthMil[0]} -> ${v.lengthMil[1]} mil, ${v.vias[0]} -> ${v.vias[1]} vias${v.open === true ? ', STILL OPEN' : v.open === 'pour' ? ' (poured net: check unrouted after applying)' : ''}`])), via: R.via, newFaults: R.violations.new.slice(0, 8), warnings: p.warnings, attempts: R.attempts, next: p.ok ? [`preview_proposal {"proposalId":"${id}"}, show the user, then apply_proposal`] : ['do not apply: change the request'] };
    },
  },
  preview_proposal: {
    write: false, description: 'Before/after picture of a proposal, for you and the user. Reads only.', input: { proposalId: S('string', 'e.g. "P3"') }, required: ['proposalId'],
    async run(ctx, a) {
      const p = readProposal(ctx, a.proposalId); const raw = JSON.parse(fs.readFileSync(path.join(ctx.dir, 'proposals', p.id + '.board.json'), 'utf8')); const s = previewSvg(raw, p); const svg = file(ctx, 'proposals', p.id + '.svg'); fs.writeFileSync(svg, s.svg); let png = null; if (ctx.png) png = ctx.png(svg, svg.replace(/svg$/, 'png'), s);
      return { summary: `${p.id}: ${png ? 'picture attached' : 'SVG written (no PNG converter found)'}; red, blue and other strong colours are the changed nets.`, file: (png || svg).replace(/\\/g, '/'), image: png || undefined, next: ['show it to the user and ask before apply_proposal'] };
    },
  },
  apply_proposal: {
    write: true, description: 'WRITES to the board: applies one proposal as one step, rebuilds pours, runs DRC and compares it with the state before. Needs the user\'s yes to this proposal. Refuses if the board changed since. Does not save.', input: { proposalId: S('string', 'e.g. "P3"'), userApproved: S('boolean', 'true only after the user said yes to this proposal in the chat') }, required: ['proposalId', 'userApproved'],
    async run(ctx, a) {
      const p = readProposal(ctx, a.proposalId); if (a.userApproved !== true) throw new ToolError('NOT_APPROVED', 'the user has not approved ' + p.id, 'show preview_proposal and ask'); if (p.state !== 'proposed') throw new ToolError('WRONG_STATE', `${p.id} is ${p.state}`, 'make a new proposal'); if (!p.ok) throw new ToolError('NEW_VIOLATIONS', `${p.id} would create new faults`, 'make another proposal');
      const base = await ctx.run('drc-raw', { pcbName: p.pcb }, 180000); const raw0 = await load(ctx, { pcbName: p.pcb }); if (raw0.rev !== p.rev) throw new ToolError('STALE_BOARD', 'the board changed since the proposal was made', 'propose again'); p.state = 'applying'; saveProposal(ctx, p); let r;
      // A step that failed and was put back leaves the same copper with new ids: then the old copper is named by its geometry.
      const ids = new Set([...raw0.lines, ...raw0.vias].map((x) => x[0])); const ops = p.ops.delete.every((i) => ids.has(i)) ? p.ops : { ...p.ops, delete: [], deleteGeom: p.inverse.create };
      try { r = await ctx.run('apply-ops', { uuid: p.uuid, rev: p.rev, ops, name: 'easyeda-cli ' + p.id }, 240000); }
      catch (e) { if (e.code !== 'TIMEOUT' && e.code !== 'REQUEST_TIMEOUT') { p.state = e.extra && e.extra.restored === false ? 'failed' : 'proposed'; saveProposal(ctx, p); } throw e.code === 'TIMEOUT' || e.code === 'REQUEST_TIMEOUT' ? new ToolError('APPLY_UNKNOWN', 'no answer in time; the edit may still be running', `wait, do not switch tabs, then undo_proposal {"proposalId":"${p.id}"} (it finds out whether the edit was made)`) : e; }
      p.state = 'applied'; p.appliedRev = r.rev; saveProposal(ctx, p); let pours; try { pours = (await ctx.run('pour-rebuild', { uuid: p.uuid }, 180000)).pours; } catch (e) { pours = 'NOT rebuilt: ' + e.message; }
      const raw = await load(ctx, { pcbName: p.pcb }); const d = await ctx.run('drc-raw', { pcbName: p.pcb }, 180000); const nets = Object.keys(p.report.nets); const e = explainDrc(raw, d, { nets, limit: 12 }); const at = `{"pcbName":${JSON.stringify(p.pcb)}`; const next = [];
      // Compare the faults themselves, not only their number: five old errors gone and one new short is not an improvement.
      const e0 = explainDrc(raw0, base, { limit: 1e6 }); const e1 = explainDrc(raw, d, { limit: 1e6 }); const seen = new Set(e0.keys); const fresh = e1.list.filter((_, i) => !seen.has(e1.keys[i]) && e1.kinds[i] !== 'teardrop'); const known = (x) => typeof x.total === 'number' && typeof x.unrouted === 'number' && /^(passed|failed)$/.test(x.state) && !x.failedRules; const unknown = !known(d) || typeof pours === 'string'; const worse = !unknown && (fresh.length > 0 || d.unrouted > (base.unrouted ?? 0));
      if (unknown) next.push('the result is not known: run explain_drc again before going on'); if (worse || unknown) next.push(`tell the user; undo_proposal {"proposalId":"${p.id}"} puts the board back`); if (e1.count.teardrop) next.push(`clean_teardrops ${at},"mode":"count"}`); if (d.unrouted) next.push('a pad may be cut off from its pour: add a ground via or reroute'); next.push(`when the user is happy: save_and_verify ${at}} (a reload can lose copper that looks fine now)`);
      return { summary: `${p.id} applied on ${p.pcb}: ${r.deleted} deleted, ${r.moved} moved, ${r.created} created. ${drcLine(d)} (before: ${base.total}, ${base.unrouted} unrouted).`, ok: !worse && !unknown, code: unknown ? 'DRC_UNKNOWN' : worse ? 'WORSE_THAN_BEFORE' : undefined, rev: r.rev, newFaults: fresh.slice(0, 10), faultsOnTouchedNets: e.list, unrouted: d.ratlines.slice(0, 10).map((x) => `${x[0]} (${x[1]},${x[2]}) to (${x[3]},${x[4]})`), pours, saved: false, next };
    },
  },
  undo_proposal: {
    write: true, description: 'WRITES to the board: takes back an applied proposal by drawing the old copper again, then verifies it. Works only while nothing else changed. Call it only when the user wants the change taken back. Teardrops of the old tracks do not come back.', input: { proposalId: S('string', 'e.g. "P3"') }, required: ['proposalId'],
    async run(ctx, a) {
      const p = readProposal(ctx, a.proposalId); if (p.state !== 'applied' && p.state !== 'applying') throw new ToolError('WRONG_STATE', `${p.id} is ${p.state}, not applied`);
      if (p.state === 'applying') { // the apply call never answered: look at the board
        const raw = await load(ctx, { pcbName: p.pcb }); if (raw.rev === p.rev) { p.state = 'proposed'; saveProposal(ctx, p); return { summary: `${p.id} was never applied: the board is unchanged.`, rev: raw.rev }; }
        const have = new Set([...raw.lines, ...raw.vias].map((x) => x[0])); const n = (x) => Math.round(x * 5); const geo = new Set([...raw.lines.flatMap((l) => [['T', l[1], l[2], ...l.slice(4, 8).map(n)].join(), ['T', l[1], l[2], ...[l[6], l[7], l[4], l[5]].map(n)].join()]), ...raw.vias.map((v) => ['V', v[1], n(v[2]), n(v[3])].join())]); const all = p.ops.create.every((c) => geo.has(c[0] === 'T' ? ['T', c[1], c[2], ...c.slice(4, 8).map(n)].join() : ['V', c[1], n(c[2]), n(c[3])].join())) && !p.ops.delete.some((i) => have.has(i));
        if (!all) throw new ToolError('PARTLY_APPLIED', 'the edit stopped half way: the board matches neither before nor after', "tell the user and use the editor's own undo"); p.state = 'applied'; p.appliedRev = raw.rev; saveProposal(ctx, p);
      }
      const r = await ctx.run('apply-ops', { uuid: p.uuid, rev: p.appliedRev, name: 'easyeda-cli undo ' + p.id, ops: { delete: [], deleteGeom: p.inverse.remove, move: p.ops.move.map((m) => ({ ...m, from: m.to, to: m.from })), create: p.inverse.create } }, 240000); p.state = 'undone'; saveProposal(ctx, p); try { await ctx.run('pour-rebuild', { uuid: p.uuid }, 180000); } catch { /* explain_drc shows it */ } const same = r.rev === p.rev;
      return { ok: same, code: same ? undefined : 'NOT_IDENTICAL', summary: same ? `${p.id} undone: the board is exactly as before.` : `${p.id} undone, but the board is not identical to before. Compare it or use the editor's own undo.`, rev: r.rev, next: ['explain_drc'] };
    },
  },
  save_and_verify: {
    write: true, description: 'WRITES: saves the board, closes and reopens its tab, and compares the copper. EasyEDA can lose or restore a track on reload although everything looked right. Needs the user\'s yes to saving.', input: { userApproved: S('boolean', 'true only after the user agreed to save and to a short reload of the board tab'), pcbName }, required: ['userApproved'],
    async run(ctx, a) {
      if (a.userApproved !== true) throw new ToolError('NOT_APPROVED', 'saving needs the user\'s yes', 'ask first'); const raw = await load(ctx, a); const s = await ctx.run('save-verify', { uuid: raw.uuid, confirmed: true }, 180000); const diff = reloadDiff(s.before, s.after); const d = await ctx.run('drc-raw', { pcbName: raw.pcb }, 180000); const ok = !diff.lost.length && !diff.returned.length && s.viasBefore === s.viasAfter;
      return { ok, code: ok ? undefined : 'RELOAD_CHANGED_BOARD', summary: `${raw.pcb} saved and reopened. ${ok ? 'The copper is unchanged.' : `${diff.lost.length} track(s) lost, ${diff.returned.length} deleted track(s) came back, vias ${s.viasBefore} -> ${s.viasAfter}.`} ${drcLine(d)}.`, lost: diff.lost.slice(0, 10), returned: diff.returned.slice(0, 10), rev: s.rev, next: ok ? [] : ['propose_route for the nets listed here, apply it, then run save_and_verify again'] };
    },
  },
  clean_teardrops: {
    write: true, description: 'Counts (mode "count", reads only) or removes (mode "clean", WRITES) teardrops left behind by deleted tracks. Cleaning rewrites the document source and puts it back if anything else changes; it needs the user\'s yes.', input: { mode: S('string', 'default "count"', { enum: ['count', 'clean'] }), userApproved: S('boolean', 'needed for "clean"'), pcbName },
    async run(ctx, a) {
      const clean = a.mode === 'clean'; if (clean && a.userApproved !== true) throw new ToolError('NOT_APPROVED', 'cleaning rewrites the document source: it needs the user\'s yes', 'ask first'); const raw = await load(ctx, a); const r = await ctx.run('teardrops', { uuid: raw.uuid, mode: clean ? 'clean' : 'count', confirmed: clean || undefined }, 180000); if (clean && r.removed) await ctx.run('pour-rebuild', { uuid: raw.uuid }, 180000);
      return { summary: clean ? `${r.removed || 0} leftover teardrop(s) removed. Not saved yet.` : `${r.orphans} of ${r.total} teardrops are leftovers.`, list: (r.list || []).slice(0, 15).map((x) => x.join(' ')), next: clean ? [`explain_drc, then save_and_verify {"pcbName":${JSON.stringify(raw.pcb)}}`] : r.orphans ? ['ask the user, then clean_teardrops {mode:"clean", userApproved:true}'] : [] };
    },
  },
};

export async function callTool(ctx, name, args = {}) {
  const t = TOOLS[name]; if (!t) return { ok: false, code: 'NOT_FOUND', summary: 'unknown tool ' + name };
  for (const k of t.required || []) if (args[k] === undefined) return { ok: false, code: 'BAD_ARGS', summary: `${name} needs ${k}` };
  for (const k of Object.keys(args)) if (!(k in t.input)) return { ok: false, code: 'BAD_ARGS', summary: `${name} has no argument ${k}; it takes ${Object.keys(t.input).join(', ')}` };
  let r; try { r = await t.run(ctx, args); } catch (e) { r = { ok: false, code: e.code || 'ERROR', summary: String(e.message || e), next: e.next ? [].concat(e.next) : undefined, ...(e.extra || {}) }; }
  if (r.ok === undefined) r = { ok: true, ...r }; for (const k of Object.keys(r)) if (r[k] === undefined || (Array.isArray(r[k]) && !r[k].length)) delete r[k];
  // Keep every answer short: long lists are cut and the full result goes to a file.
  if (JSON.stringify(r).length > LIMIT) { const f = file(ctx, `${name}-full.json`); fs.writeFileSync(f, JSON.stringify(r, null, 1)); for (let i = 0; i < 40 && JSON.stringify(r).length > LIMIT - 200; i++) { const k = Object.keys(r).filter((x) => Array.isArray(r[x]) && r[x].length > 2).sort((x, y) => JSON.stringify(r[y]).length - JSON.stringify(r[x]).length)[0]; if (!k) break; r[k] = r[k].slice(0, Math.max(2, Math.floor(r[k].length * 0.7))); } r.truncated = 'full result: ' + f.replace(/\\/g, '/'); }
  return r;
}
