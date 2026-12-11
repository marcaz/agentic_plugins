import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { place, buildModel, verifyPlacement, asciiSketch, parseCli, loadDump, rotXY, ROT_SIGN } from '../scripts/place.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const fx = (n) => path.join(HERE, 'fixtures', n);
const SMOKE = loadDump(fx('place-smoketest.json'));   // smoke-test board, hand-built from prototype evidence
const MCU = loadDump(fx('place-mcu20.json'));         // synthetic: QFN-48 + 8 decaps, crystal, LDO, USB-C, LED
const byRef = (r) => Object.fromEntries(r.parts.map((p) => [p.designator, p]));
const gap = (a, b) => { const dx = Math.max(a[0] - b[2], b[0] - a[2]); const dy = Math.max(a[1] - b[3], b[1] - a[3]); return dx > 0 && dy > 0 ? Math.hypot(dx, dy) : Math.max(dx, dy); };

// Geometry checks written again here, on the reported courtyards, so they do not lean on place.mjs.
function assertLegal(r, { clearance = 0.25, margin = 0.5 } = {}) {
  const [W, H] = r.boardMm;
  for (let i = 0; i < r.parts.length; i++) {
    const a = r.parts[i]; const b = a.courtyardMm;
    const m = (side) => (a.edge === side ? 0 : margin) - 0.01;
    assert.ok(b[0] >= m('left') && b[1] >= m('bottom') && b[2] <= W - m('right') && b[3] <= H - m('top'), `${a.designator} inside the board: ${b} in ${W}x${H}`);
    for (const h of r.holes) {
      const px = Math.max(b[0], Math.min(h.xMm, b[2])); const py = Math.max(b[1], Math.min(h.yMm, b[3]));
      assert.ok(Math.hypot(h.xMm - px, h.yMm - py) >= h.diameterMm / 2 + 0.39, `${a.designator} clear of the hole at ${h.xMm},${h.yMm}`);
    }
    for (let j = i + 1; j < r.parts.length; j++) assert.ok(gap(b, r.parts[j].courtyardMm) >= clearance - 0.01, `${a.designator} and ${r.parts[j].designator} keep the clearance`);
  }
}

test('model: pad offsets, classes and courtyards of the smoke-test board', () => {
  assert.equal(ROT_SIGN, 1);
  assert.deepEqual(rotXY(1, 0, 90).map(Math.round), [0, 1]);   // counter-clockwise in the Y-up frame
  const m = buildModel(SMOKE);
  const part = (ref) => m.parts[m.index.get(ref)];
  assert.equal(part('J1').cls, 'conn'); assert.equal(part('U1').cls, 'ic'); assert.equal(part('R1').cls, 'two');
  // R3 is at 90 deg in the dump with pad 2 at +y: de-rotated, pad 2 sits at +x.
  const p2 = part('R3').pads.find((d) => d.num === '2');
  assert.ok(Math.abs(p2.x - 0.433) < 0.01 && Math.abs(p2.y) < 0.01);
  // SOT-223: no margin on the lead sides, body length 6.5 mm on the flanks; smaller than the 9.2 x 6.8 bbox.
  const u = part('U1').court; const w = u[2] - u[0]; const h = u[3] - u[1];
  assert.ok(Math.abs(w - 8.46) < 0.05 && Math.abs(h - 6.5) < 0.05, `U1 courtyard ${w} x ${h}`);
  // USB-C: the body in front of the pads is kept (bbox), not just the pads.
  const j = part('J1').court; assert.ok(j[3] - j[1] > 8.3 && j[2] - j[0] < 9.9);
  assert.ok(!m.nets.has('GND'), 'pour net carries no wire length');
  assert.equal(m.weight('VBUS'), 2); assert.equal(m.weight('CC1'), 1);
});

test('smoke-test board: auto-size is compact, legal and has the expected blocks', () => {
  const t0 = Date.now();
  const r = place(SMOKE, { seed: 1 });
  const ms = Date.now() - t0;
  assert.equal(r.ok, true, JSON.stringify(r.warnings));
  assert.equal(r.holes.length, 0);
  const [W, H] = r.boardMm;
  assert.ok(Number.isInteger(W) && Number.isInteger(H), 'whole millimetres');
  assert.ok(W <= 22 && H <= 16, `board ${W}x${H} must be at most 22x16`);
  assert.ok(W * H <= 0.5 * 875, `area ${W * H} must be at most half of the hand-made 35x25 board`);
  assert.ok(ms < 5000, `runtime ${ms} ms`);
  assertLegal(r);
  const p = byRef(r);
  // J1 on the bottom edge, mating face flush and pointing out (its signal pads are on the inner side).
  assert.equal(p.J1.edge, 'bottom');
  assert.ok(p.J1.courtyardMm[1] >= 0 && p.J1.courtyardMm[1] <= 0.25, `J1 flush with the bottom edge: ${p.J1.courtyardMm[1]}`);
  assert.equal(p.J1.rotation, 0);
  // Blocks: CC resistors in line with their pins, capacitors at the regulator, LED after its resistor.
  for (const ref of ['R1', 'R2']) { assert.equal(p[ref].attachedTo.designator, 'J1'); assert.equal(p[ref].attachedTo.slot, 'axial'); assert.ok(p[ref].pinGapMm <= 0.5); }
  assert.deepEqual([p.R1.attachedTo.pad, p.R2.attachedTo.pad], ['A5', 'B5']);
  assert.equal(p.C1.attachedTo.designator + '.' + p.C1.attachedTo.pad, 'U1.3');
  assert.equal(p.C2.attachedTo.designator, 'U1');
  assert.equal(p.R3.attachedTo.designator, 'U1'); assert.equal(p.R3.attachedTo.net, '+3V3');
  assert.equal(p.D1.attachedTo.designator, 'R3'); assert.equal(p.D1.attachedTo.net, 'LED_A');
  for (const ref of ['C1', 'C2', 'R3', 'D1']) assert.ok(p[ref].pinGapMm <= 1.5, `${ref} within 1.5 mm of its pin: ${p[ref].pinGapMm}`);
  // Output contract.
  assert.deepEqual(r.pcbPlaceArgs.originMm, [0, 0]); assert.deepEqual(r.pcbPlaceArgs.boardMm, r.boardMm);
  assert.equal(r.pcbPlaceArgs.parts.length, 8);
  for (const q of r.pcbPlaceArgs.parts) { assert.deepEqual(Object.keys(q), ['designator', 'xMm', 'yMm', 'rotation', 'side']); assert.ok([0, 90, 180, 270].includes(q.rotation)); }
  assert.deepEqual(r.pcbOutlineArgs, { widthMm: W, heightMm: H, cornerMm: 1, holes: [] });
  assert.ok(r.utilisation > 0.4 && r.utilisation < 0.9); assert.ok(r.hpwlMm > 0 && r.hpwlMm < 60); assert.ok(r.crossings <= 1);
  // Anchors sit on the grid.
  for (const ref of ['J1', 'U1']) for (const v of [p[ref].xMm, p[ref].yMm]) assert.ok(Math.abs(v / 0.25 - Math.round(v / 0.25)) < 1e-6, `${ref} on the 0.25 mm grid`);
});

test('smoke-test board: the pad positions of the result reproduce the netlist geometry', () => {
  // Shared pads must really face each other: recompute pad centres from the dump offsets and the result.
  const r = place(SMOKE, { seed: 1 }); const m = buildModel(SMOKE); const p = byRef(r);
  const pad = (ref, num) => { const part = m.parts[m.index.get(ref)]; const d = part.pads.find((x) => x.num === num); const [x, y] = rotXY(d.x, d.y, p[ref].rotation); return [p[ref].xMm + x, p[ref].yMm + y]; };
  const a5 = pad('J1', 'A5'); const r1 = pad('R1', '2');   // both CC1
  assert.ok(Math.abs(a5[0] - r1[0]) < 0.01, 'R1 pad 2 in line with J1 A5'); assert.ok(r1[1] > a5[1] && r1[1] - a5[1] < 1.6);
  const r1gnd = pad('R1', '1'); assert.ok(r1gnd[1] > r1[1], 'the ground pad of R1 points away from the connector');
});

test('smoke-test board: holes, fixed board, fixed part, failure report', () => {
  const r4 = place(SMOKE, { holes: 4 });
  assert.equal(r4.ok, true); assert.equal(r4.holes.length, 4); assertLegal(r4);
  assert.ok(r4.boardMm[0] * r4.boardMm[1] <= 0.5 * 875, `with 4 holes: ${r4.boardMm}`);
  assert.deepEqual(r4.holes[0], { xMm: 2.3, yMm: 2.3, diameterMm: 2.2 });   // inset = radius + 1.2
  assert.deepEqual(r4.pcbOutlineArgs.holes, r4.holes);
  const r2 = place(SMOKE, { holes: 2 });
  assert.equal(r2.ok, true); assert.equal(r2.holes.length, 2); assertLegal(r2);
  assert.ok(r2.holes[0].xMm < r2.holes[1].xMm && r2.holes[0].yMm > r2.holes[1].yMm, 'two holes on a diagonal');

  const rb = place(SMOKE, { board: [18, 14] });
  assert.equal(rb.ok, true, JSON.stringify(rb.warnings)); assert.deepEqual(rb.boardMm, [18, 14]); assertLegal(rb);

  const small = place(SMOKE, { board: [12, 10], seeds: 2 });
  assert.equal(small.ok, false); assert.equal(small.error.code, 'PLACEMENT_FAILED'); assert.ok(small.warnings.length >= 2);

  const rf = place(SMOKE, { board: [26, 18], fixed: { U1: { x: 17, y: 9, rot: 90 } }, edge: { J1: 'left' } });
  assert.equal(rf.ok, true, JSON.stringify(rf.warnings)); assertLegal(rf);
  const p = byRef(rf);
  assert.deepEqual([p.U1.xMm, p.U1.yMm, p.U1.rotation], [17, 9, 90]);
  assert.equal(p.J1.edge, 'left'); assert.ok(p.J1.courtyardMm[0] <= 0.25); assert.equal(p.J1.rotation, 270);
  assert.equal(p.C1.attachedTo.designator, 'U1', 'satellites follow a fixed anchor');
});

test('deterministic for a fixed seed', () => {
  const a = place(SMOKE, { seed: 7 }); const b = place(SMOKE, { seed: 7 });
  delete a.search.ms; delete b.search.ms;
  assert.deepEqual(a, b);
  const c = place(MCU, { seed: 3, seeds: 2 }); const d = place(MCU, { seed: 3, seeds: 2 });
  assert.deepEqual(c.pcbPlaceArgs, d.pcbPlaceArgs);
});

test('synthetic 20-part MCU board', () => {
  const t0 = Date.now();
  const r = place(MCU, { seed: 1 });
  const ms = Date.now() - t0;
  assert.equal(r.ok, true, JSON.stringify(r.warnings));
  assert.equal(r.parts.length, 20);
  assert.ok(ms < 5000, `runtime ${ms} ms`);
  assertLegal(r);
  assert.ok(r.boardMm[0] * r.boardMm[1] <= 40 * 30 / 2, `board ${r.boardMm}`);
  const p = byRef(r);
  assert.equal(p.J1.edge, 'bottom'); assert.ok(p.J1.courtyardMm[1] <= 0.25);
  // Eight decoupling capacitors on eight different supply pins of U1, each within 1.5 mm of its pin.
  const decaps = r.parts.filter((x) => x.attachedTo && x.attachedTo.designator === 'U1' && x.attachedTo.net === '+3V3');
  assert.equal(decaps.length, 8);
  assert.equal(new Set(decaps.map((x) => x.attachedTo.pad)).size, 8);
  for (const x of decaps) { assert.match(x.designator, /^C\d+$/); assert.ok(x.pinGapMm <= 1.5, `${x.designator} is ${x.pinGapMm} mm from its pin`); assert.equal(x.attachedTo.slot, 'axial'); }
  // The 0805 goes to the regulator output, the 0603 to its input, load capacitors to the crystal.
  assert.equal(p.C12.attachedTo.designator, 'U2'); assert.equal(p.C11.attachedTo.designator + '.' + p.C11.attachedTo.pad, 'U2.3');
  assert.equal(p.C9.attachedTo.designator, 'Y1'); assert.equal(p.C10.attachedTo.designator, 'Y1');
  for (const ref of ['C9', 'C10', 'C11', 'C12', 'R1', 'R2']) assert.ok(p[ref].pinGapMm <= 1.5, `${ref}: ${p[ref].pinGapMm}`);
  // LED chain: D1 at the MCU pin, R3 after it over LED_A (not hung on the supply rail).
  assert.equal(p.D1.attachedTo.designator, 'U1'); assert.equal(p.R3.attachedTo.designator, 'D1'); assert.equal(p.R3.attachedTo.net, 'LED_A');
  assert.deepEqual(r.macros.map((x) => x.anchor).sort(), ['J1', 'U1', 'U2', 'Y1']);
});

test('verifyPlacement finds overlaps, parts outside and parts on holes', () => {
  const m = buildModel(SMOKE);
  const placed = SMOKE.parts.map((q) => ({ designator: q.ref, xMm: q.x, yMm: q.y, rotation: q.rot, edge: q.ref === 'J1' ? 'bottom' : null }))
    .map((q) => (q.designator === 'R3' ? { ...q, yMm: q.yMm + 0.5 } : q));   // by hand R3 sat 0.17 mm inside U1's body margin
  assert.equal(verifyPlacement(m, placed, { boardMm: [35, 25] }).ok, true, 'the hand placement on 35x25 is legal');
  const bad = placed.map((q) => (q.designator === 'C1' ? { ...q, xMm: 22, yMm: 9.7 } : q.designator === 'D1' ? { ...q, xMm: 34.8 } : q));
  const v = verifyPlacement(m, bad, { boardMm: [35, 25], holes: 4 });
  assert.deepEqual(v.overlaps.map((o) => o.a + o.b), ['C1U1']); assert.deepEqual(v.outside, ['D1']); assert.equal(v.ok, false);
  const onHole = placed.map((q) => (q.designator === 'R3' ? { ...q, xMm: 2.3, yMm: 2.3 } : q));
  assert.deepEqual(verifyPlacement(m, onHole, { boardMm: [35, 25], holes: 4 }).holeHits, ['R3']);
});

test('real pcb-dump of the smoke-test board (when the dump fixture exists) gives the same placement', { skip: !fs.existsSync(fx('pcb-dump.json')) }, () => {
  const real = place(loadDump(fx('pcb-dump.json')), { seed: 1 }); const hand = place(SMOKE, { seed: 1 });
  assert.equal(real.ok, true);
  assert.deepEqual(real.boardMm, hand.boardMm);
  assert.deepEqual(real.pcbPlaceArgs.parts, hand.pcbPlaceArgs.parts);
});

test('CLI: evidence file in, JSON file and ASCII sketch out', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-place-'));
  const ev = path.join(dir, '001-pcb-dump.json'); const out = path.join(dir, 'place.json');
  fs.writeFileSync(ev, JSON.stringify({ step: 'pcb-dump', ok: true, value: SMOKE }));
  const r = spawnSync(process.execPath, [path.join(HERE, '..', 'scripts', 'place.mjs'), '--dump', ev, '--auto-size', '--holes', '4', '--hole-d', '2.2', '--edge', 'J1:bottom', '--seeds', '4', '--out', out, '--ascii'], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  const lines = r.stdout.trim().split('\n'); const summary = JSON.parse(lines[0]);
  assert.equal(summary.ok, true); assert.equal(summary.holes, 4);
  const res = JSON.parse(fs.readFileSync(out, 'utf8'));
  assert.deepEqual(res.boardMm, summary.boardMm); assert.equal(res.pcbPlaceArgs.parts.length, 8);
  assert.equal(lines.length, 1 + res.boardMm[1] + 3, 'one sketch row per millimetre plus frame and legend');
  assert.ok(r.stdout.includes('J1') && r.stdout.includes('U1') && r.stdout.includes('()'));
  assert.equal(asciiSketch(res).split('\n')[1].length, 2 * res.boardMm[0] + 2);

  const bad = spawnSync(process.execPath, [path.join(HERE, '..', 'scripts', 'place.mjs'), '--dump', ev, '--board', '5'], { encoding: 'utf8' });
  assert.equal(bad.status, 4);
  const tight = spawnSync(process.execPath, [path.join(HERE, '..', 'scripts', 'place.mjs'), '--dump', ev, '--board', '12x10', '--seeds', '1'], { encoding: 'utf8' });
  assert.equal(tight.status, 2); assert.equal(JSON.parse(tight.stdout).ok, false);
  const o = parseCli(['--dump', 'x', '--fixed', 'U1@10,5.5,90', '--weights', 'VBUS=3,+3V3=2', '--pour-nets', 'GND,AGND', '--edge', 'J1:top,J2:none']);
  assert.deepEqual(o.fixed, { U1: { x: 10, y: 5.5, rot: 90 } }); assert.deepEqual(o.weights, { VBUS: 3, '+3V3': 2 });
  assert.deepEqual(o.pourNets, ['GND', 'AGND']); assert.deepEqual(o.edge, { J1: 'top', J2: 'none' });
  assert.throws(() => place(SMOKE, { holes: 3 }), /holes/);
});

// pcb-place.js against a fake editor: two 0402 parts whose silkscreen boxes overlap but whose pads do not.
test('pcb-place snippet: box "pads" (default) and "bbox"', async () => {
  const dir = path.join(HERE, '..', 'scripts', 'snippets');
  const code = fs.readFileSync(path.join(dir, '_prelude.js'), 'utf8') + '\n' + fs.readFileSync(path.join(dir, 'pcb-place.js'), 'utf8');
  const AsyncFunction = (async () => {}).constructor;
  const MIL = 1 / 0.0254;
  function fakeEda() {
    const comps = ['R1', 'R2'].map((d, i) => ({ id: 'c' + i, d, x: 0, y: 0, rot: 0, layer: 1 }));
    const view = (c) => ({ getState_Designator: () => c.d, getState_PrimitiveId: () => c.id, getState_Layer: () => c.layer });
    const pads = (c) => [-0.433, 0.433].map((dx) => { const odd = c.rot % 180 !== 0; return { getState_Pad: () => ['RECT', 0.566 * MIL, 0.541 * MIL, 0], getState_X: () => c.x + (odd ? 0 : dx * MIL), getState_Y: () => c.y + (odd ? dx * MIL : 0), getState_Rotation: () => c.rot }; });
    return {
      dmt_Project: { waitForReady: async () => true },
      dmt_Pcb: { getAllPcbsInfo: async () => [{ name: 'PCB1', uuid: 'u' }] },
      dmt_EditorControl: { openDocument: async () => 't', waitForDocumentReady: async () => true, activateDocument: async () => true },
      pcb_PrimitiveComponent: {
        getAll: async () => comps.map(view),
        modify: async (id, mod) => { const c = comps.find((x) => x.id === id); c.x = mod.x; c.y = mod.y; if (mod.rotation !== undefined) c.rot = mod.rotation; },
        getAllPinsByPrimitiveId: async (id) => pads(comps.find((x) => x.id === id)),
      },
      pcb_Primitive: { getPrimitivesBBox: async ([id]) => { const c = comps.find((x) => x.id === id); const odd = c.rot % 180 !== 0; const hw = (odd ? 0.575 : 1.02) * MIL; const hh = (odd ? 1.02 : 0.575) * MIL; return { minX: c.x - hw, minY: c.y - hh, maxX: c.x + hw, maxY: c.y + hh }; } },
    };
  }
  const run = (args) => new AsyncFunction('eda', '__CLI__', code)(fakeEda(), { args });
  const parts = [{ designator: 'R1', xMm: 2, yMm: 2, rotation: 0 }, { designator: 'R2', xMm: 2, yMm: 3, rotation: 0 }];   // pads 0.46 mm apart, bboxes overlap
  const a = await run({ boardMm: [10, 10], parts });
  assert.equal(a.ok, true); assert.equal(a.box, 'pads'); assert.equal(a.clearanceMm, 0.2);
  assert.deepEqual(a.overlaps, []); assert.deepEqual(a.outside, []); assert.deepEqual(a.bboxOverlaps, [['R1', 'R2']]);
  assert.deepEqual(a.padBoxesMm[0].box, [1.284, 1.73, 2.716, 2.27]); assert.deepEqual(a.boxesMm[0].box, [0.98, 1.425, 3.02, 2.575]);
  const b = await run({ boardMm: [10, 10], parts, box: 'bbox' });
  assert.deepEqual(b.overlaps, [['R1', 'R2']]); assert.deepEqual(b.padOverlaps, []); assert.ok(b.warning);
  const c = await run({ boardMm: [10, 10], parts, clearanceMm: 0.5 });
  assert.deepEqual(c.overlaps, [['R1', 'R2']]);
  const d = await run({ boardMm: [10, 10], parts: [{ designator: 'R1', xMm: 0.5, yMm: 2, rotation: 90 }, { designator: 'R9', xMm: 1, yMm: 1 }] });
  assert.equal(d.ok, false); assert.equal(d.failed[0].code, 'NOT_FOUND'); assert.deepEqual(d.outside, ['R2']);   // R1: pads inside, silkscreen outside; R2 was never moved from 0,0
  assert.deepEqual(d.bboxOutside, ['R1', 'R2']);
  assert.equal((await run({ parts, box: 'silk' })).ok, false);
});
