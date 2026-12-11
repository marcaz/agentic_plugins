// pcb-silk against a fake editor: labels upright, inside the board, off pads and vias, shrink/hide fallback.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SNIPPETS = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'scripts', 'snippets');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const code = fs.readFileSync(path.join(SNIPPETS, '_prelude.js'), 'utf8') + '\n' + fs.readFileSync(path.join(SNIPPETS, 'pcb-silk.js'), 'utf8');
const MM = 1 / 0.0254;
const getters = (o) => new Proxy(o, { get: (t, k) => (typeof k === 'string' && k.startsWith('getState_') ? () => t[k.slice(9)] : t[k]) });

// Board w x h mm; parts: [{ref, pads: [[x, y, w, h]] mm}]; vias: [[x, y, d]] mm.
function fakeEditor({ w, h, parts, vias = [], cornerMm = 0 }) {
  const comps = []; const pins = {}; const attrs = {}; const modified = [];
  parts.forEach((p, i) => {
    const id = 'c' + i;
    comps.push(getters({ PrimitiveId: id, Designator: p.ref, Layer: 1, X: p.pads[0][0] * MM, Y: p.pads[0][1] * MM }));
    pins[id] = p.pads.map(([x, y, pw, ph], j) => getters({ PrimitiveId: id + 'p' + j, Layer: 1, X: x * MM, Y: y * MM, Rotation: 0, Pad: ['RECT', pw * MM, ph * MM, 0] }));
    // Label starts upside down on the pad, left-bottom aligned (as the editor leaves it).
    attrs[id] = getters({ PrimitiveId: id + 'd', ParentPrimitiveId: id, Key: 'Designator', Value: p.ref, Layer: 3, X: p.pads[0][0] * MM, Y: p.pads[0][1] * MM, Rotation: 180, FontSize: 45, LineWidth: 6, AlignMode: 3, ValueVisible: true });
  });
  const attrById = (aid) => Object.values(attrs).find((a) => a.PrimitiveId === aid);
  const textBox = (a) => {
    const tw = String(a.Value).length * 0.6 * a.FontSize; const th = a.FontSize;
    const [bw, bh] = a.Rotation % 180 === 90 ? [th, tw] : [tw, th];
    if (a.AlignMode === 5) return { minX: a.X - bw / 2, minY: a.Y - bh / 2, maxX: a.X + bw / 2, maxY: a.Y + bh / 2 };
    return a.Rotation === 180 ? { minX: a.X - bw, minY: a.Y - bh, maxX: a.X, maxY: a.Y } : { minX: a.X, minY: a.Y, maxX: a.X + bw, maxY: a.Y + bh };
  };
  const eda = {
    dmt_Project: { waitForReady: async () => true },
    dmt_Pcb: { getAllPcbsInfo: async () => [{ uuid: 'p', name: 'PCB1' }] },
    dmt_EditorControl: { openDocument: async () => 'tab', waitForDocumentReady: async () => true, activateDocument: async () => true },
    pcb_PrimitivePolyline: { getAll: async () => [getters({ Layer: 11, Polygon: { getSource: () => (cornerMm ? ['R', 0, h * MM, w * MM, h * MM, 0, cornerMm * MM] : [0, 0, 'L', w * MM, 0, w * MM, h * MM, 0, h * MM]) } })] },
    pcb_PrimitiveComponent: { getAll: async () => comps, getAllPinsByPrimitiveId: async (id) => pins[id] },
    pcb_PrimitivePad: { getAll: async () => Object.values(pins).flat() },
    pcb_PrimitiveVia: { getAll: async () => vias.map(([x, y, d]) => getters({ X: x * MM, Y: y * MM, Diameter: d * MM })) },
    pcb_PrimitiveAttribute: {
      getAll: async (pid) => [attrs[pid]],
      modify: async (aid, o) => {
        const a = attrById(aid); modified.push([aid, o]);
        const map = { x: 'X', y: 'Y', rotation: 'Rotation', fontSize: 'FontSize', lineWidth: 'LineWidth', alignMode: 'AlignMode', valueVisible: 'ValueVisible' };
        for (const [k, v] of Object.entries(o)) if (map[k]) a[map[k]] = v;
        return a;
      },
    },
    pcb_Primitive: {
      getPrimitivesBBox: async ([id]) => {
        const a = attrById(id); if (a) return textBox(a);
        const ps = pins[id].map((p) => [p.X - p.Pad[1] / 2, p.Y - p.Pad[2] / 2, p.X + p.Pad[1] / 2, p.Y + p.Pad[2] / 2]);
        return { minX: Math.min(...ps.map((b) => b[0])), minY: Math.min(...ps.map((b) => b[1])), maxX: Math.max(...ps.map((b) => b[2])), maxY: Math.max(...ps.map((b) => b[3])) };
      },
    },
    pcb_Drc: { checkDetailed: async () => ({ state: 'passed', totalCount: 0, groups: [{ name: 'Clearance Error', count: 0 }] }) },
  };
  return { eda, attrs, modified };
}
const run = (eda, args) => new AsyncFunction('eda', '__CLI__', code)(eda, { args });
const inside = (b, w, h, e) => b[0] >= e - 1e-6 && b[1] >= e - 1e-6 && b[2] <= w - e + 1e-6 && b[3] <= h - e + 1e-6;
const gap = (a, b) => { const dx = Math.max(a[0] - b[2], b[0] - a[2]); const dy = Math.max(a[1] - b[3], b[1] - a[3]); return dx > 0 && dy > 0 ? Math.hypot(dx, dy) : Math.max(dx, dy); };

test('pcb-silk: labels upright, inside, off pads, vias and each other', async () => {
  const parts = [
    { ref: 'R1', pads: [[3, 4, 0.6, 0.6], [4, 4, 0.6, 0.6]] },          // horizontal 0402-ish
    { ref: 'C10', pads: [[7, 3, 0.8, 0.8], [7, 4.5, 0.8, 0.8]] },       // vertical
    { ref: 'U1', pads: [[1.2, 1, 0.6, 0.8], [2.4, 1, 0.6, 0.8]] },      // near the bottom edge
  ];
  const vias = [[3.5, 5.2, 0.6]];
  const { eda } = fakeEditor({ w: 10, h: 8, parts, vias });
  const r = await run(eda, {});
  assert.equal(r.ok, true, JSON.stringify(r.error || r.silk.after));
  assert.equal(r.silk.before.issueCount > 0, true); // labels start on their pads
  assert.equal(r.silk.after.issueCount, 0);
  assert.equal(r.labels.length, 3);
  const padBoxes = parts.flatMap((p) => p.pads.map(([x, y, w, h]) => [x - w / 2, y - h / 2, x + w / 2, y + h / 2]));
  for (const l of r.labels) {
    assert.ok(l.status === 'placed', l.ref + ' ' + l.status);
    assert.ok(l.rot === 0 || l.rot === 90, 'upright ' + l.ref);
    assert.ok(inside(l.boxMm, 10, 8, 0.3), 'inside ' + l.ref);
    for (const pb of padBoxes) assert.ok(gap(l.boxMm, pb) >= 0.15 - 1e-6, 'off pads ' + l.ref);
    assert.ok(gap(l.boxMm, [2.9, 4.9, 4.1, 5.5]) >= 0.15 - 1e-6, 'off via ' + l.ref);
    assert.ok(Math.abs(l.boxMm[3] - l.boxMm[1] - (l.rot === 90 ? (l.ref.length * 0.6 * 0.8) : 0.8)) < 1e-3, 'height ' + l.ref);
  }
  assert.equal(r.labels.find((l) => l.ref === 'C10').rot, 90); // vertical part gets a vertical label
  for (let i = 0; i < r.labels.length; i++) for (let j = i + 1; j < r.labels.length; j++) assert.ok(gap(r.labels[i].boxMm, r.labels[j].boxMm) >= 0.15 - 1e-6);
  assert.deepEqual(r.drc.before.silkGroups, r.drc.after.silkGroups);
});

test('pcb-silk: no room shrinks, then hides; hide and keep lists; dry run restores', async () => {
  // 3 x 2 mm board, one part filling most of it: 0.8 mm text cannot fit, 0.6 mm fits above the pads only on a wider board.
  const tight = fakeEditor({ w: 3, h: 1.6, parts: [{ ref: 'R1', pads: [[0.9, 0.8, 0.8, 0.9], [2.1, 0.8, 0.8, 0.9]] }] });
  const r = await run(tight.eda, {});
  assert.equal(r.labels[0].status, 'hidden');
  assert.equal(tight.attrs.c0.ValueVisible, false);
  assert.equal(r.ok, true);

  const mid = fakeEditor({ w: 3, h: 2.45, parts: [{ ref: 'R1', pads: [[0.9, 0.8, 0.8, 0.9], [2.1, 0.8, 0.8, 0.9]] }] });
  const r2 = await run(mid.eda, {});
  assert.equal(r2.labels[0].status, 'shrunk');
  assert.equal(r2.labels[0].height, 0.6);

  const two = fakeEditor({ w: 10, h: 8, parts: [{ ref: 'R1', pads: [[3, 4, 0.6, 0.6], [4, 4, 0.6, 0.6]] }, { ref: 'R2', pads: [[7, 4, 0.6, 0.6], [8, 4, 0.6, 0.6]] }] });
  const r3 = await run(two.eda, { hide: ['R1'], keep: ['R2'], drc: false });
  assert.deepEqual(r3.labels.map((l) => [l.ref, l.status]), [['R1', 'hidden'], ['R2', 'kept']]);
  assert.equal(two.attrs.c1.Rotation, 180); // kept untouched

  const dry = fakeEditor({ w: 10, h: 8, parts: [{ ref: 'R1', pads: [[3, 4, 0.6, 0.6], [4, 4, 0.6, 0.6]] }] });
  const before = { ...dry.attrs.c0 };
  const r4 = await run(dry.eda, { dryRun: true });
  assert.equal(r4.labels[0].status, 'placed');
  for (const k of ['X', 'Y', 'Rotation', 'FontSize', 'AlignMode', 'ValueVisible']) assert.equal(dry.attrs.c0[k], before[k], k);

  assert.equal((await run(dry.eda, { mode: 'value' })).error.code, 'PARAM_INVALID');
});

test('pcb-silk: rounded board corners (R outline with radius) keep the edge inset', async () => {
  // Part in the lower-left corner of a board with 1 mm corner radius: a label in the corner square is off the arc.
  const { eda } = fakeEditor({ w: 6, h: 5, cornerMm: 1, parts: [{ ref: 'C2', pads: [[1.6, 1.6, 0.6, 0.6], [2.6, 1.6, 0.6, 0.6]] }] });
  const r = await run(eda, { drc: false });
  const b = r.labels[0].boxMm;
  for (const [x, y] of [[b[0], b[1]], [b[0], b[3]], [b[2], b[1]], [b[2], b[3]]]) {
    for (const [cx, cy] of [[1, 1], [5, 1], [1, 4], [5, 4]]) {
      const inCorner = (x < 1 || x > 5) && (y < 1 || y > 4);
      if (inCorner && Math.abs(x - cx) <= 1 && Math.abs(y - cy) <= 1) assert.ok(1 - Math.hypot(x - cx, y - cy) >= 0.3 - 1e-6, 'corner inset ' + JSON.stringify(b));
    }
  }
  assert.equal(r.ok, true);
});

test('view: pcb-dump silk boxes are drawn as dashed rects', async () => {
  const { renderSvg } = await import('../scripts/view.mjs');
  const d = { v: 1, units: 'mm', board: { w: 10, h: 8, outline: [[0, 0], [10, 0], [10, 8], [0, 8]], holes: [] },
    parts: [{ ref: 'R1', x: 3, y: 4, rot: 0, side: 'top', bbox: [2.5, 3.6, 4.5, 4.4], padBox: [2.7, 3.7, 4.3, 4.3], pads: [] }],
    silk: [{ ref: 'R1', layer: 3, x: 3.5, y: 5, rot: 0, h: 0.8, visible: true, box: [3.1, 4.6, 3.9, 5.4] }, { ref: 'R9', layer: 3, visible: false }] };
  const svg = renderSvg(d, { view: 'place' }).svg;
  assert.equal((svg.match(/class="silk"/g) || []).length, 1);
  assert.match(svg, /class="silk" data-ref="R1"/);
});
