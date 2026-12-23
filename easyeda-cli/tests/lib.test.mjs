import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { gap, disc, capsule, padShape, ptGap } from '../scripts/lib/geom.mjs';
import { normalizeRules, engineRules } from '../scripts/lib/rules.mjs';
import { buildBoard, boardRev, islands, hasPad } from '../scripts/lib/board.mjs';
import { checkBoard, isHard, describe } from '../scripts/lib/check.mjs';
import { propose } from '../scripts/lib/plan.mjs';
import { applyOffline } from '../scripts/lib/preview.mjs';
import { callTool, reloadDiff, TOOLS } from '../scripts/lib/tools.mjs';
import { handle } from '../scripts/mcp.mjs';
import { FakeEditor, RULES, demoBoard } from './fake-editor.mjs';
import { decide } from '../hooks/guard.mjs';
import { commandFor } from '../scripts/eda.mjs';

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'eda-lib-'));
const near = (a, b, e = 1e-6) => assert.ok(Math.abs(a - b) < e, `${a} != ${b}`);
const model = async (b) => new FakeEditor(b).run('board-model', {});

test('geometry: gaps between tracks, vias and rotated pads', () => {
  near(gap(disc(0, 0, 20), disc(50, 0, 20)), 30); near(gap(capsule(0, 0, 100, 0, 10), capsule(0, 30, 100, 30, 10)), 20);
  assert.equal(gap(capsule(0, 0, 100, 0, 10), capsule(50, -50, 50, 50, 10)), 0); near(gap(padShape(0, 0, 90, ['RECT', 40, 20]), disc(0, 40, 10)), 15); near(gap(padShape(0, 0, 0, ['OVAL', 60, 20]), disc(50, 0, 10)), 15);
  assert.equal(gap(padShape(0, 0, 0, ['RECT', 100, 100]), disc(0, 0, 4)), 0); near(ptGap(padShape(0, 0, 0, ['RECT', 100, 60]), 0, 0), -30);
});
test('rules: numbers in mil, engine rules carry the default via, own net rules are reported', () => {
  const r = normalizeRules(RULES, [{ name: 'CLK', 'Safe Spacing': 'wide' }]); assert.equal(r.clearance['track|track'], 4); assert.equal(r.clearance['via|track'], 6); assert.equal(r.clearance['hole|track'], 8); assert.equal(r.via.minD, 18); assert.match(r.warnings.join(), /CLK/);
  assert.deepEqual(engineRules(r).via, { d: 24, h: 12 }); assert.equal(engineRules(r).padClearance, 6);
});
test('board-model: hash inside the editor equals the offline hash and ignores ids and direction', async () => {
  const raw = await model(); assert.equal(raw.ok, true); assert.equal(raw.rev, boardRev(raw)); const c = structuredClone(raw); c.lines[0][0] = 'other'; [c.lines[0][4], c.lines[0][5], c.lines[0][6], c.lines[0][7]] = [c.lines[0][6], c.lines[0][7], c.lines[0][4], c.lines[0][5]]; assert.equal(boardRev(c), raw.rev); c.lines[0][4] += 1; assert.notEqual(boardRev(c), raw.rev);
});
test('checker: short, clearance, undersized via, hole-to-hole; nothing inside one part', async () => {
  const b = demoBoard(); b.lines.push(['s', 'B', 1, 8, -50, 50, 50, 50], ['n', 'G', 2, 8, -100, 10, 0, 10]); b.vias.push(['h', 'A', -60, 18, 12, 24]); const f = checkBoard(buildBoard(await model(b))).filter(isHard).map(describe).join('\n');
  assert.match(f, /SHORT: .*(B track.*F track|F track.*B track)/); assert.match(f, /VIA-SIZE: A via 16\/8/); assert.match(f, /hole-to-hole/); assert.match(f, /clearance|SHORT.*G track/); assert.doesNotMatch(f, /U1\.1.*U1\.2/);
});
test('propose: legal vias, no new fault, islands joined, undersized via refused', async () => {
  const raw = await model(); const p = propose(raw, { nets: ['A', 'B'], budgetMs: 4000 }); assert.equal(p.ok, true, JSON.stringify(p.code)); assert.equal(p.report.violations.after, 0); for (const c of p.ops.create) if (c[0] === 'V') assert.ok(c[5] >= 18 && c[4] >= 12); assert.ok(p.ops.delete.includes('v1'));
  const b = applyOffline(raw, p); for (const n of ['A', 'B']) assert.equal(islands(b.items, n).filter(hasPad).length, 1, n); assert.equal(checkBoard(b).filter(isHard).length, 0); assert.throws(() => propose(raw, { nets: ['A'], via: [16, 8] }), (e) => e.code === 'RULE_CONFLICT'); assert.throws(() => propose(raw, { nets: ['NOPE'] }), (e) => e.code === 'NOT_FOUND');
});
test('propose: a route that ends on a track splits that track itself', async () => {
  const b = demoBoard(); b.lines = [['t', 'B', 1, 8, -200, 100, 200, 100]]; b.vias = []; b.comps.push({ ref: 'R1', id: 'comp000000000005', layer: 1, x: 0, y: 200, rot: 0, pads: [['p1', '1', 'B', 1, 60, 200, 0, ['RECT', 20, 20, 0], null]] }); b.comps = b.comps.filter((c) => !/^J/.test(c.ref));
  const p = propose(await model(b), { nets: ['B'], rip: 'none', budgetMs: 2000 }); assert.equal(p.ok, true); assert.deepEqual(p.ops.delete, ['t']); const on = p.ops.create.filter((c) => c[0] === 'T' && Math.abs(c[5] - 100) < 0.01 && Math.abs(c[7] - 100) < 0.01); assert.equal(on.length, 2);
});
test('tools: approval, apply, stale board, undo to the identical board', async () => {
  const E = new FakeEditor(); const ctx = E.ctx(tmp()); const brief = await callTool(ctx, 'board_brief'); assert.equal(brief.ok, true); assert.match(brief.summary, /1 via-size/); const pr = await callTool(ctx, 'propose_route', { nets: ['A', 'B'], budgetSeconds: 3 }); assert.equal(pr.ok, true, pr.summary); assert.equal(pr.proposalId, 'P1');
  assert.equal((await callTool(ctx, 'apply_proposal', { proposalId: 'P1', userApproved: false })).code, 'NOT_APPROVED'); const ap = await callTool(ctx, 'apply_proposal', { proposalId: 'P1', userApproved: true }); assert.equal(ap.ok, true, ap.summary); assert.equal((await callTool(ctx, 'board_brief')).openNets, undefined); assert.equal((await callTool(ctx, 'apply_proposal', { proposalId: 'P1', userApproved: true })).code, 'WRONG_STATE');
  const un = await callTool(ctx, 'undo_proposal', { proposalId: 'P1' }); assert.equal(un.ok, true, un.summary); assert.equal((await callTool(ctx, 'board_brief')).rev, brief.rev);
  const p2 = await callTool(ctx, 'propose_route', { nets: ['A'], budgetSeconds: 2 }); E.b.lines[0][4] += 5; const st = await callTool(ctx, 'apply_proposal', { proposalId: p2.proposalId, userApproved: true }); assert.equal(st.code, 'STALE_BOARD');
});
test('apply-ops: a failing step puts the board back exactly', async () => {
  const E = new FakeEditor(); const ctx = E.ctx(tmp()); const rev = (await callTool(ctx, 'board_brief')).rev; const p = await callTool(ctx, 'propose_route', { nets: ['A', 'B'], budgetSeconds: 2 }); E.failCreateAt = 3; const r = await callTool(ctx, 'apply_proposal', { proposalId: p.proposalId, userApproved: true }); assert.equal(r.code, 'APPLY_FAILED'); assert.match(r.summary, /put back exactly/); assert.equal((await callTool(ctx, 'board_brief')).rev, rev); E.failCreateAt = -1; const again = await callTool(ctx, 'apply_proposal', { proposalId: p.proposalId, userApproved: true }); assert.equal(again.ok, true, again.summary); // ids are new now, the proposal still works
});
test('apply-ops: switching to another board, or a passed deadline, writes nothing there and restores this one', async () => {
  const E = new FakeEditor(); const raw = await E.run('board-model', {}); const p = propose(raw, { nets: ['A', 'B'], budgetMs: 1500 }); const late = await E.run('apply-ops', { uuid: 'pcb', rev: raw.rev, ops: p.ops, deadline: Date.now() - 1 }); assert.equal(late.error.code, 'APPLY_FAILED'); assert.equal(late.restored, true); assert.equal((await E.run('board-model', {})).rev, raw.rev);
  let n = 0; E.eda.dmt_SelectControl.getCurrentDocumentInfo = async () => ({ uuid: ++n === 3 ? 'other' : 'pcb', tabId: 't' }); const sw = await E.run('apply-ops', { uuid: 'pcb', rev: raw.rev, ops: p.ops }); assert.match(sw.error.message, /another document became active/); assert.equal(sw.restored, true);
});
test('propose_route: single loose objects can be removed; board_brief lists loose ends and open nets', async () => {
  const b = demoBoard(); b.lines.push(['loose', 'F', 1, 8, 0, 200, 60, 200]); const E = new FakeEditor(b); const ctx = E.ctx(tmp()); const br = await callTool(ctx, 'board_brief'); assert.match(br.looseEnds.join(), /loose/); assert.deepEqual(br.openNets.sort(), ['A', 'B']); const p = await callTool(ctx, 'propose_route', { remove: ['loose'] }); assert.equal(p.ok, true, p.summary); assert.equal((await callTool(ctx, 'propose_route', { remove: ['nope'] })).code, 'NOT_FOUND'); assert.equal((await callTool(ctx, 'propose_route', {})).code, 'BAD_ARGS');
});
test('save_and_verify: applied proposals survive a reload, a hand-made T-junction does not and is reported', async () => {
  const E = new FakeEditor(); const ctx = E.ctx(tmp()); const p = await callTool(ctx, 'propose_route', { nets: ['A', 'B'], budgetSeconds: 2 }); await callTool(ctx, 'apply_proposal', { proposalId: p.proposalId, userApproved: true }); assert.equal((await callTool(ctx, 'save_and_verify', { userApproved: false })).code, 'NOT_APPROVED'); const ok = await callTool(ctx, 'save_and_verify', { userApproved: true }); assert.equal(ok.ok, true, ok.summary);
  const f = E.b.lines.find((l) => l[1] === 'F'); await E.eda.pcb_PrimitiveLine.create('F', 1, 0, 0, 40, 40, 8); const half = E.b.lines.find((l) => l[1] === 'F' && l[0] !== f[0] && l[7] === 310); await E.eda.pcb_PrimitiveLine.delete([half[0]]); const bad = await callTool(ctx, 'save_and_verify', { userApproved: true }); assert.equal(bad.code, 'RELOAD_CHANGED_BOARD'); assert.equal(bad.returned.length, 1);
});
test('reloadDiff: straight pieces merged by the editor are not a difference', () => { const a = [['1', 'N', 1, 8, 0, 0, 50, 0], ['2', 'N', 1, 8, 50, 0, 90, 0]]; const m = [['3', 'N', 1, 8, 0, 0, 90, 0]]; assert.deepEqual(reloadDiff(a, m).lost, []); assert.deepEqual(reloadDiff(a, m).returned, []); assert.equal(reloadDiff(a, [a[0]]).lost.length, 1); });
test('explain_drc: net names, real gap in mil, unnamed pin hint, teardrops counted', async () => {
  const b = demoBoard(); b.comps[0].part = 'LDO123'; b.comps[0].pads.push(['p5', '5', '', 1, -200, -100, 0, ['RECT', 30, 30, 0], null]); b.lines.push(['x', 'F', 1, 8, -200, -100, -200, -200]); const E = new FakeEditor(b);
  E.drc = () => ({ state: 'failed', totalCount: 3, violations: [{ errorType: 'Safe Spacing', layerIds: [1], position: { x: -200, y: -100 }, obj1: 'x', obj1Type: 'Track', obj2: 'comp000000000001p5', obj2Type: 'SMD Pad', minDistance: 0, clearance: 0.6 }, { errorType: 'Via Size', layerIds: [12], position: { x: -60, y: 0 }, obj1: 'v1' }, { errorType: 'Safe Spacing', layerIds: [1], position: { x: 1, y: 1 }, obj1: 'zz', obj1Type: 'TearDrop', obj2: 'f1', obj2Type: 'Track', minDistance: 0.3, clearance: 0.6 }] });
  const r = await callTool(E.ctx(tmp()), 'explain_drc'); assert.match(r.faults[0], /SHORT F track 8 mil touches \(no net\) pad U1\.5/); assert.match(r.checkThesePins[0], /LDO123.*datasheet/); assert.match(r.faults.join(), /via too small: A via 16\/8, minimum 18\/12/); assert.match(r.faults.join(), /gap 3, needs 6/); assert.match(r.next.join(), /clean_teardrops/);
});
test('tools: bad arguments and unknown names are explained', async () => { const ctx = new FakeEditor().ctx(tmp()); assert.equal((await callTool(ctx, 'nope')).code, 'NOT_FOUND'); assert.equal((await callTool(ctx, 'propose_route', { nets: ['A'], foo: 1 })).code, 'BAD_ARGS'); assert.equal((await callTool(ctx, 'apply_proposal', { proposalId: '../x', userApproved: true })).code, 'NOT_FOUND'); });
test('mcp: initialize, tools/list, tools/call, unknown method', async () => {
  const E = new FakeEditor(); const dir = tmp(); const mk = () => E.ctx(dir); const i = await handle({ id: 1, method: 'initialize', params: {} }); assert.equal(i.result.serverInfo.name, 'easyeda'); const l = await handle({ id: 2, method: 'tools/list' }); assert.equal(l.result.tools.length, Object.keys(TOOLS).length); for (const t of l.result.tools) assert.equal(t.inputSchema.type, 'object');
  const c = await handle({ id: 3, method: 'tools/call', params: { name: 'board_brief', arguments: {} } }, mk); assert.equal(JSON.parse(c.result.content[0].text).ok, true); const e = await handle({ id: 4, method: 'tools/call', params: { name: 'find_blockers', arguments: { pads: ['X.1'] } } }, mk); assert.match(e.result.content[0].text, /no such pad/); assert.equal((await handle({ id: 5, method: 'x' })).error.code, -32601); assert.equal(await handle({ method: 'notifications/initialized' }), null);
});
test('guard: MCP calls are covered, with either tool prefix', () => {
  for (const pre of ['mcp__plugin_easyeda-cli_', 'mcp__remote-devices__plugin_easyeda-cli_']) {
    const raw = (p, input) => decide({ tool_name: pre + 'easyeda-pro__easyeda-pro_call', tool_input: { path: p, input } }); assert.equal(raw('invoke', { code: 'eda.pcb_ManufactureData.getPcbOrderUrl()' }).decision, 'ask'); assert.equal(raw('invoke', { code: 'eda.dmt_Pcb.deletePcb("x")' }).decision, 'ask'); assert.equal(raw('session.abort', {}).decision, 'ask'); assert.equal(raw('invoke', { code: 'startAutoRouting({existingPrimitiveMode:"remove"})' }).decision, 'ask'); assert.equal(raw('invoke', { code: 'return 1' }), null);
    assert.equal(decide({ tool_name: pre + 'easyeda__apply_proposal', tool_input: {} }).decision, 'ask'); assert.equal(decide({ tool_name: pre + 'easyeda__board_brief', tool_input: {} }), null); }
});
test('pcb-route: sends the board rules, keeps copper by default, needs a yes to remove it, reports undersized vias', async () => {
  const E = new FakeEditor(); let cfg; let make = null; Object.assign(E.eda.pcb_Document, { startAutoRouting: async (c) => { cfg = c; if (make) make(); return { jobId: 'j' }; }, getAutoJobStatus: async () => ({ state: 'completed' }), getAutoJobLog: async () => ({ logs: [] }) });
  let r = await E.run('pcb-route', {}); assert.equal(r.ok, true, JSON.stringify(r.error)); assert.equal(cfg.existingPrimitiveMode, 'keep'); assert.deepEqual(cfg.engineConfig.rules.via, { d: 24, h: 12 }); assert.equal(cfg.engineConfig.rules.padClearance, 6); r = await E.run('pcb-route', { existing: 'remove' }); assert.equal(r.error.code, 'NOT_CONFIRMED'); r = await E.run('pcb-route', { existing: 'remove', confirmRemove: true }); assert.equal(cfg.existingPrimitiveMode, 'remove');
  r = await E.run('pcb-route', { via: [16, 8] }); assert.equal(r.error.code, 'RULE_CONFLICT'); r = await E.run('pcb-route', { engine: { rules: { via: { d: 16, h: 8 } } } }); assert.equal(r.error.code, 'RULE_CONFLICT'); make = () => E.b.vias.push(['tiny', 'A', 300, 300, 8, 16]); r = await E.run('pcb-route', {}); assert.equal(r.error.code, 'UNDERSIZED_VIAS');
});

// ---- findings of the independent review
const other = () => ({ ...demoBoard(), uuid: 'pcb2', name: 'PCB2' }); const shot = (b) => JSON.stringify([b.lines.map((l) => l.slice(1)).sort(), b.vias.map((v) => v.slice(1)).sort(), b.comps.map((c) => [c.ref, c.x, c.y, c.rot])]);
test('review 1-2: at every single write, a switch to another tab leaves that other board untouched', async () => {
  const raw = await model(); const p = propose(raw, { nets: ['A', 'B'], budgetMs: 1500 }); const steps = p.ops.create.length + 4; let hit = 0;
  for (let k = 1; k <= steps; k++) { const E = new FakeEditor(); E.addOther(other()); const o0 = shot(E.other); let n = 0; const get = E.eda.dmt_SelectControl.getCurrentDocumentInfo; E.eda.dmt_SelectControl.getCurrentDocumentInfo = async () => { if (++n === k) E.swap(); return get(); }; const r = await E.run('apply-ops', { uuid: 'pcb', rev: raw.rev, ops: p.ops }); if (E.b.uuid !== 'pcb') E.swap(); assert.equal(shot(E.other), o0, 'step ' + k); if (!r.ok) hit++; if (!r.ok && r.restored) assert.equal((await E.run('board-model', { pcbName: 'PCB1' })).rev, raw.rev); }
  assert.ok(hit >= 3);
});
test('review 1: teardrops are removed only on the right board, and any other change is put back', async () => {
  const E = new FakeEditor(); E.addOther(other()); let writes = 0; E.source = () => (E.b.uuid === 'pcb' ? 'x' : ''); E.setSource = () => { writes++; return true; }; E.swap(); const r = await E.run('teardrops', { uuid: 'pcb', mode: 'clean', confirmed: true }); assert.equal(r.ok, false); assert.equal(writes, 0);
  const rec = (type, id, b) => JSON.stringify({ type, id }) + '||' + JSON.stringify(b) + '|'; const text = [rec('VIA', 'v1', {}), rec('LINE', 'a1', {}), rec('TEARDROP', 't1', { refs: ['a1', 'v1'], netName: 'A', layerId: 1 }), rec('TEARDROP', 't2', { refs: ['gone', 'v1'], netName: 'A', layerId: 1 })].join('\n'); const F = new FakeEditor(); let cur = text; F.source = () => cur; F.setSource = (t) => { cur = t; return true; };
  const c = await F.run('teardrops', { uuid: 'pcb', mode: 'clean', confirmed: true }); assert.equal(c.ok, true, JSON.stringify(c)); assert.equal(c.removed, 1); assert.ok(!cur.includes('"t2"') && cur.includes('"t1"'));
  const H = new FakeEditor(); let k = text; H.source = () => k; H.setSource = (t) => { if (t !== text) H.b.vias = []; else H.b = demoBoard(); k = t; return true; }; const d = await H.run('teardrops', { uuid: 'pcb', mode: 'clean', confirmed: true }); assert.equal(d.error.code, 'CHANGED'); assert.equal(d.restored, true); assert.equal(k, text);
});
test('review 3: poured net keeps its stitching vias; a faulty via is replaced by a legal one and its pad stays connected', async () => {
  const b = demoBoard(); b.pours = [['G', 1], ['G', 2]]; b.comps[0].pads.push(['p3', '3', 'G', 1, -200, -100, 0, ['RECT', 30, 30, 0], null]); b.vias.push(['gs', 'G', -300, -300, 12, 24, 2], ['gb', 'G', -200, -140, 8, 16]); b.lines.push(['g1', 'G', 1, 8, -200, -100, -200, -140]);
  const p = propose(await model(b), { nets: ['G'], budgetMs: 1500 }); assert.equal(p.ok, true, JSON.stringify(p.why || p.faults)); assert.ok(!p.ops.delete.includes('gs')); assert.ok(p.ops.delete.includes('gb')); const v = p.ops.create.filter((c) => c[0] === 'V'); assert.equal(v.length, 1); assert.deepEqual(v[0].slice(4, 6), [12, 24]);
  const after = applyOffline(await model(b), p); const isl = islands(after.items, 'G'); assert.ok(isl.find(hasPad).some((x) => x.kind === 'via'), 'pad reaches a via');
});
test('review 4: several boards and none active is an error, not a guess', async () => { const E = new FakeEditor(); E.addOther(other()); E.eda.dmt_SelectControl.getCurrentDocumentInfo = async () => null; assert.equal((await E.run('board-model', {})).error.code, 'AMBIGUOUS_PCB'); const F = new FakeEditor(); F.addOther(other()); F.swap(); assert.equal((await F.run('board-model', {})).pcb, 'PCB2'); });
test('review 5: locked copper and blind vias are never deleted; stitching vias keep their type', async () => {
  const b = demoBoard(); b.lines[1][8] = true; const E = new FakeEditor(b); const ctx = E.ctx(tmp()); assert.equal((await callTool(ctx, 'propose_route', { nets: ['A'], budgetSeconds: 2 })).code, 'LOCKED');
  const raw = await model(b); assert.equal((await new FakeEditor(b).run('apply-ops', { uuid: 'pcb', rev: raw.rev, ops: { delete: ['a1'], create: [] } })).error.code, 'LOCKED'); const c = demoBoard(); c.vias[0][6] = 1; const rc = await model(c); assert.equal((await new FakeEditor(c).run('apply-ops', { uuid: 'pcb', rev: rc.rev, ops: { delete: ['v1'], create: [] } })).error.code, 'LOCKED');
  const F = new FakeEditor(); const rf = await model(); assert.equal((await F.run('apply-ops', { uuid: 'pcb', rev: rf.rev, ops: { delete: [], create: [['V', 'A', -300, -300, 12, 24, 2]] } })).ok, true); assert.equal(F.b.vias.at(-1)[6], 2);
});
test('review 6: cutouts and rounded corners are respected by router and checker', async () => {
  const b = demoBoard(); b.lines = []; b.vias = []; b.comps = b.comps.slice(0, 2); const cut = { ...b }; const raw = await model(cut); raw.outline.push(['R', -60, 150, 120, 300, 0, 0]); const p = propose(raw, { nets: ['A'], budgetMs: 2000 }); assert.equal(p.ok, true, JSON.stringify(p.why)); assert.ok(p.ops.create.some((c) => c[0] === 'T' && Math.abs(c[7]) > 150), 'goes around the cutout');
  const bad = structuredClone(raw); bad.lines.push(['x', 'A', 1, 8, -200, 0, 200, 0]); assert.ok(checkBoard(buildBoard(bad)).some((f) => f.type === 'outline')); const rnd = await model(b); rnd.outline = [['R', -500, 500, 1000, 1000, 0, 200]]; rnd.lines.push(['c', 'A', 1, 8, 470, 470, 480, 480]); assert.ok(checkBoard(buildBoard(rnd)).some((f) => f.type === 'outline'));
});
test('review 7: copper polylines are obstacles; a board that cannot be read completely is refused', async () => {
  const b = demoBoard(); b.polylines = [['pl', 'Z', 1, 8, [-100, 40, 'L', 100, 40]]]; const raw = await model(b); assert.equal(raw.arcLines.length, 1); raw.lines.push(['x', 'A', 1, 8, 50, 0, 50, 80]); assert.ok(checkBoard(buildBoard(raw)).some((f) => f.type === 'short')); const inc = await model(); inc.incomplete.push('test'); assert.throws(() => propose(inc, { nets: ['A'] }), (e) => e.code === 'MODEL_INCOMPLETE');
});
test('review 8: a moved part may not leave the board or lie on another part', async () => { const raw = await model(); const p = propose(raw, { nets: [], moves: { U1: { x: -495, y: 0, rot: 0 } }, budgetMs: 1000 }); assert.equal(p.ok, false); assert.throws(() => propose(raw, { nets: [], moves: { U1: { x: 200, y: 20, rot: 0 } } }), (e) => e.code === 'PARTS_OVERLAP'); });
test('review 10: a new fault counts even when the total falls; an unknown DRC result is not a success', async () => {
  const V = (obj1, obj2) => ({ errorType: 'Safe Spacing', layerIds: [1], position: { x: 0, y: 0 }, obj1, obj1Type: 'Track', obj2, obj2Type: 'Track', minDistance: 0, clearance: 0.6 }); const G = new FakeEditor(); const gx = G.ctx(tmp()); G.drc = () => ({ state: 'failed', totalCount: 3, violations: [V('f1', 'v1'), V('f1', 'a1'), V('a1', 'v1')] }); const q = await callTool(gx, 'propose_route', { nets: ['B'], budgetSeconds: 2 }); const old = G.drc; G.drc = (e) => (!e.b.lines.some((l) => l[1] === 'B') ? old() : { state: 'failed', totalCount: 1, violations: [V('f1', e.b.lines.find((l) => l[1] === 'B')[0])] }); const w = await callTool(gx, 'apply_proposal', { proposalId: q.proposalId, userApproved: true }); assert.equal(w.code, 'WORSE_THAN_BEFORE', w.summary); assert.equal(w.newFaults.length, 1);
  const E = new FakeEditor(); const ctx = E.ctx(tmp()); const run = ctx.run; let n = 0; const bads = []; ctx.run = async (k, a) => { const r = await run(k, a); if (k === 'drc-raw' && ++n >= 2) return { ...r, ...bads[0] }; return r; };
  bads.push({ total: undefined, state: 'running' }); const p = await callTool(ctx, 'propose_route', { nets: ['A', 'B'], budgetSeconds: 2 }); const r = await callTool(ctx, 'apply_proposal', { proposalId: p.proposalId, userApproved: true }); assert.equal(r.code, 'DRC_UNKNOWN'); assert.equal(r.ok, false);
});
test('review 11: after a timeout the proposal is "applying"; undo finds out what really happened', async () => {
  for (const done of [true, false]) { const E = new FakeEditor(); const ctx = E.ctx(tmp()); const run = ctx.run; let cut = true; const rev = (await callTool(ctx, 'board_brief')).rev; ctx.run = async (k, a) => { if (k === 'apply-ops' && cut) { cut = false; if (done) await run(k, a); throw Object.assign(new Error('late'), { code: 'TIMEOUT' }); } return run(k, a); }; const p = await callTool(ctx, 'propose_route', { nets: ['A', 'B'], budgetSeconds: 2 }); assert.equal((await callTool(ctx, 'apply_proposal', { proposalId: p.proposalId, userApproved: true })).code, 'APPLY_UNKNOWN'); const u = await callTool(ctx, 'undo_proposal', { proposalId: p.proposalId }); assert.equal(u.ok, true, u.summary); assert.match(u.summary, done ? /undone|back/i : /never applied/); assert.equal((await callTool(ctx, 'board_brief')).rev, rev); }
});
test('review 9: the guard sees shell commands and code files', () => {
  const sh = (command) => (decide({ tool_name: 'Bash', tool_input: { command } }) || {}).decision; const e = 'node x/scripts/eda.mjs ';
  assert.equal(sh(e + "tool apply_proposal --args '{}'"), 'ask'); assert.equal(sh(e + 'tool save_and_verify'), 'ask'); assert.equal(sh(e + `tool clean_teardrops --args '{"mode":"clean"}'`), 'ask'); assert.equal(sh(e + `tool clean_teardrops --args '{"mode":"count"}'`), undefined); assert.equal(sh(e + 'tool board_brief'), undefined); assert.equal(sh(e + 'run apply-ops --args-file nope.json'), 'ask'); assert.equal(sh(e + `run pcb-route --args '{"confirmRemove":true}'`), 'ask');
  const f = path.join(tmp(), 'c.js'); fs.writeFileSync(f, 'return eda.dmt_Pcb.deletePcb("x")'); const mc = (input) => (decide({ tool_name: 'mcp__a__easyeda-pro_call', tool_input: { path: 'invoke', input } }) || {}).decision; assert.equal(mc({ codeFile: f }), 'ask'); fs.writeFileSync(f, 'return 1'); assert.equal(mc({ codeFile: f }), undefined); assert.equal(mc({ codeFile: '/no/such.js' }), 'ask');
});
test('review 12: .cmd shims go through cmd.exe, scripts through node', () => { const a = commandFor('C:\\Program Files\\e\\easyeda-pro.cmd', ['invoke', '--x=a b']); assert.match(a.cmd, /cmd/i); assert.match(a.argv[3], /^""C:/); assert.equal(a.opts.windowsVerbatimArguments, true); assert.equal(commandFor('a.mjs', []).cmd, process.execPath); });

// ---- the real board that led to these tools (private: tests/fixtures/private is not in git)
const PRIV = path.join(import.meta.dirname || path.dirname(new URL(import.meta.url).pathname), 'fixtures', 'private'); const real = (n) => { try { return JSON.parse(fs.readFileSync(path.join(PRIV, n + '.json'), 'utf8')); } catch { return null; } }; const before = real('flight-controller-before'); const mid = real('flight-controller-mid');
test('real board: the checker finds the same faults as the editor DRC', { skip: !mid && 'private fixture not present' }, () => { const f = checkBoard(buildBoard(mid)).filter(isHard); assert.equal(f.filter((x) => x.type === 'short').length, 20); assert.equal(f.filter((x) => x.type === 'via-size').length, 15); assert.ok(f.some((x) => /U5\.5/.test(describe(x)))); });
test('real board: U3.16 has no legal via position; the GND via is named', { skip: !before && 'private fixture not present' }, () => { const r = propose(before, { nets: ['CAN_TX', 'CAN_RX'], budgetMs: 5000, engine: { neck: false } }); assert.equal(r.code, 'NO_ROUTE'); assert.equal(r.stuck[0].pad, 'U3.16'); assert.equal(r.stuck[0].viaSites, 0); assert.ok(r.stuck[0].blockers.some((b) => /GND via/.test(b.what))); });
test('real board: CAN_TX and CAN_RX are repaired with legal vias', { skip: !before && 'private fixture not present' }, () => { const r = propose(before, { nets: ['CAN_TX', 'CAN_RX'], via: [19.685, 12], budgetMs: 8000 }); assert.equal(r.ok, true); assert.equal(r.report.violations.new.length, 0); const f = checkBoard(applyOffline(before, r), { only: (o) => /^CAN_[TR]X$/.test(o.net) }).filter(isHard); assert.equal(f.length, 0, f.map(describe).join('\n')); });
