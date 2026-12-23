// Fake-editor tests for fixes found in the live shrink test (4.1.128, 2026-12-12):
// pcb-place gap tolerance / real gaps, and the pcb-route guard over pads of skipped nets.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SNIPPETS = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'scripts', 'snippets');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const load = (name) => fs.readFileSync(path.join(SNIPPETS, '_prelude.js'), 'utf8') + '\n' + fs.readFileSync(path.join(SNIPPETS, name), 'utf8');
const obj = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => ['getState_' + k, () => v]));
const MM = 1 / 0.0254;
const base = () => ({
  dmt_Project: { waitForReady: async () => true },
  dmt_Pcb: { getAllPcbsInfo: async () => [{ uuid: 'p', name: 'PCB1' }] },
  dmt_EditorControl: { openDocument: async () => 'tab', waitForDocumentReady: async () => true, activateDocument: async () => true },
});

test('pcb-place: a planned exact clearance gap with editor rounding is not an overlap; real gaps are reported', async () => {
  // Two 1 x 1 mm pads; gap 0.248 mm (0.25 planned, 2 um lost to rounding) and a diagonal pair.
  const pad = (id, x, y) => obj({ PrimitiveId: id, X: x * MM, Y: y * MM, Rotation: 0, Pad: ['RECT', 1 * MM, 1 * MM, 0] });
  const pins = { a: [pad('a1', 1, 1)], b: [pad('b1', 2.248, 1)], c: [pad('c1', 3.5, 3.5)], d: [pad('d1', 5.1, 1)] };
  const comps = ['a', 'b', 'c', 'd'].map((id) => obj({ PrimitiveId: id, Designator: id.toUpperCase(), Layer: 1 }));
  const eda = Object.assign(base(), {
    pcb_PrimitiveComponent: { getAll: async () => comps, getAllPinsByPrimitiveId: async (id) => pins[id], modify: async () => true },
    pcb_Primitive: { getPrimitivesBBox: async () => null },
  });
  const run = (args) => new AsyncFunction('eda', '__CLI__', load('pcb-place.js'))(eda, { args });
  const r = await run({ parts: [], clearanceMm: 0.25 });
  assert.equal(r.ok, true);
  assert.deepEqual(r.overlaps, []);
  // B (1.748..2.748) and C (3.0..4.0, y 3.0..4.0): dx 0.252, dy 1.5 -> far apart diagonally, no overlap.
  const r2 = await run({ parts: [], clearanceMm: 0.4 });
  assert.deepEqual(r2.overlaps, [['A', 'B']]);
  assert.deepEqual(r2.overlapGapsMm, [{ a: 'A', b: 'B', gapMm: 0.248 }]);
});

test('pcb-route: skipped-net pads (incl. POLYGON) get temporary keep-outs that are removed after the job', async () => {
  const regions = new Map(); let n = 0; const created = []; let seenAtStart = null;
  const region = (id) => obj({ PrimitiveId: id });
  const poly = ['POLYGON', [100, 100, 'L', 124, 100, 124, 151, 100, 151, 100, 100]]; // 24 x 51 mil
  const pins = { j1: [
    obj({ PrimitiveId: 'p1', Net: 'GND', Layer: 1, X: 112, Y: 125.5, Rotation: 0, Pad: poly }),
    obj({ PrimitiveId: 'p2', Net: 'VBUS', Layer: 1, X: 200, Y: 125, Rotation: 0, Pad: ['RECT', 24, 51, 0] }),
    obj({ PrimitiveId: 'p3', Net: 'GND', Layer: 12, X: 300, Y: 125, Rotation: 0, Pad: ['OVAL', 47, 79] }),
    obj({ PrimitiveId: 'p4', Net: 'GND', Layer: 1, X: 400, Y: 125, Rotation: 90, Pad: ['RECT', 40, 20, 0] }),
  ] };
  const eda = Object.assign(base(), {
    pcb_PrimitiveLine: { getAll: async () => [] }, pcb_PrimitiveVia: { getAll: async () => [] },
    pcb_Layer: { getAllLayers: async () => [{ id: 1, type: 'SIGNAL', layerStatus: 1 }, { id: 2, type: 'SIGNAL', layerStatus: 1 }] },
    pcb_PrimitiveComponent: { getAll: async () => [obj({ PrimitiveId: 'j1', Designator: 'J1' })], getAllPinsByPrimitiveId: async (id) => pins[id] || [] },
    pcb_MathPolygon: { createPolygon: (src) => ({ src }) },
    pcb_PrimitiveRegion: {
      create: async (layer, p, rules) => { const id = 'r' + (++n); regions.set(id, { layer, src: p.src, rules }); created.push({ id, layer, src: p.src, rules }); return region(id); },
      delete: async (ids) => { for (const id of ids) regions.delete(id); return true; },
      getAll: async () => [...regions.keys()].map(region),
    },
    pcb_Document: {
      startAutoRouting: async () => { seenAtStart = regions.size; return { jobId: 'j' }; },
      getAutoJobStatus: async () => ({ state: 'completed' }),
      getAutoJobLog: async () => ({ logs: [] }),
      getRatlines: async () => ({ total: 0, items: [] }),
    },
  });
  const run = (args) => new AsyncFunction('eda', '__CLI__', load('pcb-route.js'))(eda, { args });
  const r = await run({ skipNets: ['GND'] });
  assert.equal(r.ok, true);
  assert.equal(r.guards, 2);            // polygon pad + rotated rect pad; not VBUS, not the through-hole pad
  assert.equal(seenAtStart, 2);         // present while the job starts
  assert.equal(regions.size, 0);        // removed afterwards
  // Polygon pad: extent 100..124 x 100..151 plus 0.15 mm margin, no-wire rule (5), on the pad layer.
  const m = 0.15 * MM; const [kind, x, yTop, w, h] = created[0].src;
  assert.deepEqual([kind, created[0].layer, created[0].rules], ['R', 1, [5]]);
  for (const [a, b] of [[x, 100 - m], [yTop, 151 + m], [w, 24 + 2 * m], [h, 51 + 2 * m]]) assert.ok(Math.abs(a - b) < 1e-6, JSON.stringify(created[0].src));
  const off = await run({ skipNets: ['GND'], guardSkipped: false });
  assert.equal(off.guards, 0);
});

test('pcb-route: guard rectangles cover the pad extent plus the margin', async () => {
  const made = [];
  const pins = [obj({ PrimitiveId: 'p4', Net: 'GND', Layer: 2, X: 400, Y: 125, Rotation: 90, Pad: ['RECT', 40, 20, 0] })];
  const eda = Object.assign(base(), {
    pcb_PrimitiveLine: { getAll: async () => [] }, pcb_PrimitiveVia: { getAll: async () => [] },
    pcb_Layer: { getAllLayers: async () => [{ id: 1, type: 'SIGNAL', layerStatus: 1 }, { id: 2, type: 'SIGNAL', layerStatus: 1 }] },
    pcb_PrimitiveComponent: { getAll: async () => [obj({ PrimitiveId: 'u' })], getAllPinsByPrimitiveId: async () => pins },
    pcb_MathPolygon: { createPolygon: (src) => ({ src }) },
    pcb_PrimitiveRegion: { create: async (layer, p) => { made.push({ layer, src: p.src }); return obj({ PrimitiveId: 'g' }); }, delete: async () => true, getAll: async () => [] },
    pcb_Document: { startAutoRouting: async () => ({ jobId: 'j' }), getAutoJobStatus: async () => ({ state: 'completed' }), getAutoJobLog: async () => null, getRatlines: async () => ({ total: 0 }) },
  });
  const r = await new AsyncFunction('eda', '__CLI__', load('pcb-route.js'))(eda, { args: { skipNets: ['GND'], guardSkipped: 0.254 } });
  assert.equal(r.ok, true);
  // Rotated 90: 20 wide, 40 tall, + 10 mil margin each side -> R at (380, 155), 40 x 60.
  const [kind, x, yTop, w, h] = made[0].src;
  assert.equal(made[0].layer, 2);
  assert.equal(kind, 'R');
  assert.ok(Math.abs(x - 380) < 1e-6 && Math.abs(yTop - 155) < 1e-6 && Math.abs(w - 40) < 1e-6 && Math.abs(h - 60) < 1e-6, JSON.stringify(made[0].src));
});
