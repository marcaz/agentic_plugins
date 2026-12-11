import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadDump, findLatestDump, analyze, textSummary, asciiMap, renderSvg, shortFp, viewCli } from '../scripts/view.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE = path.join(HERE, 'fixtures', 'pcb-dump.json'); // live dump of the smoke-test board, pour fills trimmed
const EDA = path.join(HERE, '..', 'scripts', 'eda.mjs');
const SNIPPETS = path.join(HERE, '..', 'scripts', 'snippets');
const dump = () => loadDump(FIXTURE);
const count = (s, re) => (s.match(re) || []).length;

// Minimal XML well-formedness check: every tag closes in order, attributes are quoted, no bare & or <.
function assertWellFormed(xml) {
  const stack = [];
  const re = /<(\/?)([A-Za-z][\w:-]*)((?:\s+[\w:-]+="[^"<]*")*)\s*(\/?)>/g;
  let last = 0; let m;
  while ((m = re.exec(xml))) {
    const between = xml.slice(last, m.index);
    assert.ok(!/[<>]/.test(between), `stray angle bracket near: ${between.slice(0, 60)}`);
    assert.ok(!/&(?!amp;|lt;|gt;|quot;)/.test(between + m[3]), `bare & near: ${between.slice(0, 60)}`);
    last = re.lastIndex;
    if (m[1]) assert.equal(stack.pop(), m[2], `closing </${m[2]}> does not match`);
    else if (!m[4]) stack.push(m[2]);
  }
  assert.equal(xml.slice(last).trim(), '');
  assert.deepEqual(stack, []);
}

function tmpWorkdir(withDump = true) {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-view-'));
  if (withDump) {
    const ev = path.join(wd, '.easyeda-cli', 'evidence');
    fs.mkdirSync(ev, { recursive: true });
    fs.copyFileSync(FIXTURE, path.join(ev, '007-pcb-dump.json'));
  }
  return wd;
}
function cli(args, { env = {}, wd = tmpWorkdir() } = {}) {
  const r = spawnSync(process.execPath, [EDA, 'view', ...args, '--workdir', wd], { encoding: 'utf8', env: { ...process.env, EASYEDA_CLI_WORKDIR: '', ...env } });
  const lines = r.stdout.trim().split('\n');
  let json = null;
  try { json = JSON.parse(lines[lines.length - 1]); } catch { /* not json */ }
  return { ...r, wd, json, text: lines.slice(0, -1).join('\n') };
}

test('fixture follows the dump format', () => {
  const d = dump();
  assert.equal(d.v, 1);
  assert.equal(d.units, 'mm');
  assert.deepEqual([d.board.w, d.board.h], [35, 25]);
  assert.equal(d.parts.length, 8);
  const u1 = d.parts.find((p) => p.ref === 'U1');
  assert.equal(u1.rot, 180);
  assert.equal(u1.side, 'top');
  assert.equal(u1.padBox.length, 4);
  assert.ok(u1.bbox[0] <= u1.padBox[0] && u1.bbox[3] >= u1.padBox[3], 'editor bbox contains the pad box');
  for (const k of ['num', 'net', 'x', 'y', 'w', 'h', 'rot', 'hole', 'layer']) assert.ok(k in u1.pads[0], `pad.${k}`);
});

test('text summary: board, part table, nets, checks', () => {
  const t = textSummary(dump());
  assert.match(t, /^board 35 x 25 mm/);
  assert.match(t, /8 parts \(8 top, 0 bottom\), 32 pads, 6 nets, 21 track segs, 8 vias \(6 stitching\), 2 pours, 1 keep-outs/);
  assert.match(t, /unrouted 0; DRC passed \(0 violations\); utilisation 14% /);
  assert.match(t, /^U1 +SOT-223-3 +25 +12 +180 top +8\.36x5\.7 +5\.86 +R3 0\.23, C2 0\.66$/m);
  assert.match(t, /^J1 +USB-C +12 +5\.25 +0 top /m);
  assert.match(t, /overlaps \(pad box gap < 0\.2 mm\): none/);
  assert.match(t, /outside board: none/);
  assert.match(t, /^VBUS +4 +10\.91\/4\.8 +2 +0 +C1\.1 /m);
  assert.match(t, /^GND +12 +0\/0 +6 +0 .* \+4$/m);
  assert.ok(!t.includes('cell 1 mm'), 'no map unless asked');
  assert.match(textSummary(dump(), { ascii: true }), /cell 1 mm/);
  assert.ok(t.length < 2500, `summary stays small (${t.length} chars)`);
});

test('analyze: nearest neighbours, edge distance, utilisation', () => {
  const a = analyze(dump());
  const r3 = a.rows.find((r) => r.ref === 'R3');
  assert.deepEqual(r3.near.map((n) => n.ref), ['U1', 'D1']);
  assert.equal(r3.near[0].gap, 0.23);
  assert.equal(a.rows.find((r) => r.ref === 'C2').edge, 1.8);
  assert.equal(a.unrouted, 0);
  assert.ok(a.utilisation > 10 && a.utilisation < 20);
  assert.equal(a.nets.find((n) => n.net === 'VBUS').vias, 2);
});

test('overlap and outside-board detection', () => {
  const d = dump();
  assert.deepEqual(analyze(d).overlaps, []);
  // R3 sits 0.23 mm from U1: with a 0.3 mm clearance that is an overlap
  assert.deepEqual(analyze(d, { clearance: 0.3 }).overlaps.map((o) => o.a + '/' + o.b), ['R3/U1']);
  // move C2 onto U1 and D1 off the board
  const move = (ref, dx, dy) => { const p = d.parts.find((q) => q.ref === ref); p.x += dx; p.y += dy; p.padBox = [p.padBox[0] + dx, p.padBox[1] + dy, p.padBox[2] + dx, p.padBox[3] + dy]; for (const q of p.pads) { q.x += dx; q.y += dy; } };
  move('C2', -3, 0); move('D1', 8, 0);
  const a = analyze(d);
  assert.deepEqual(a.overlaps, [{ a: 'C2', b: 'U1', gap: 0 }]);
  assert.deepEqual(a.outside, ['D1']);
  const t = textSummary(d);
  assert.match(t, /overlaps .*: C2\/U1 0/);
  assert.match(t, /outside board: D1/);
  assert.match(t, /^D1 .*\[OUTSIDE\]$/m);
  // parts on opposite sides do not collide unless one has through-hole pads
  d.parts.find((q) => q.ref === 'C2').side = 'bottom';
  assert.deepEqual(analyze(d).overlaps, []);
  // a corner of the pad box in the rounded board corner is outside the outline even though it is inside the bbox
  const d2 = dump(); const r1 = d2.parts.find((q) => q.ref === 'R1');
  r1.padBox = [0.05, 0.05, 0.6, 1.5];
  assert.deepEqual(analyze(d2).outside, ['R1']);
});

test('svg: well-formed, expected elements, layer colours', () => {
  const r = renderSvg(dump(), { view: 'all', px: 700 });
  assertWellFormed(r.svg);
  assert.match(r.svg, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg" viewBox="0 0 700 \d+" width="700"/);
  assert.equal(r.width, 700);
  assert.ok(r.height > 450 && r.height < 560);
  assert.equal(count(r.svg, /id="outline"/g), 1);
  assert.equal(count(r.svg, /id="grid"/g), 1);
  assert.equal(count(r.svg, /class="part"/g), 8);
  assert.equal(count(r.svg, /class="ref"/g), 8);
  assert.equal(count(r.svg, /class="pad"/g), 32);
  assert.equal(count(r.svg, /class="trk"/g), 21);
  assert.equal(count(r.svg, /class="via"/g), 8);
  assert.equal(count(r.svg, /class="hole"/g), 4);
  assert.equal(count(r.svg, /class="pour"/g), 2);
  assert.equal(count(r.svg, /class="keepout"/g), 1);
  assert.equal(count(r.svg, /class="trk"[^>]*stroke="#e2413b"/g), 20, 'top tracks are red');
  assert.equal(count(r.svg, /class="trk"[^>]*stroke="#3b6cff"/g), 1, 'bottom track is blue');
  for (const ref of ['C1', 'J1', 'U1']) assert.ok(r.svg.includes(`>${ref}</text>`), ref);
  assert.match(r.svg, /fill="#111"/, 'dark background');
  assert.match(r.svg, />35<\/text>/, 'mm grid label');
});

test('svg views: place has no copper, top/bottom filter layers, unknown view throws', () => {
  const place = renderSvg(dump(), { view: 'place' }).svg;
  assertWellFormed(place);
  assert.equal(count(place, /class="trk"/g), 0);
  assert.equal(count(place, /class="via"/g), 0);
  assert.equal(count(place, /class="part"/g), 8);
  const bottom = renderSvg(dump(), { view: 'bottom' }).svg;
  assert.equal(count(bottom, /class="trk"/g), 1);
  assert.equal(count(bottom, /class="part"/g), 0, 'all parts are on top');
  assert.equal(count(renderSvg(dump(), { view: 'top' }).svg, /class="trk"/g), 20);
  assert.throws(() => renderSvg(dump(), { view: 'nope' }), /unknown view/);
});

test('svg: region crop keeps only what is inside', () => {
  const r = renderSvg(dump(), { view: 'all', region: '5,0,20,13', px: 600 });
  assertWellFormed(r.svg);
  assert.equal(r.width, 600);
  const refs = [...r.svg.matchAll(/class="part" data-ref="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(refs, ['C1', 'J1', 'R1', 'R2']);
  assert.ok(count(r.svg, /class="trk"/g) < 21);
  assert.equal(count(r.svg, /class="hole"/g), 0, 'the holes at x=3 are outside');
  assert.match(r.title, /region=5,0,20,13/);
  // 15 mm across 570 px: one R0402 pad (0.54 mm) is about 20 px wide
  assert.ok(/class="pad"[^>]*width="2\d(\.\d)?"/.test(r.svg));
  assert.throws(() => renderSvg(dump(), { region: '1,2,3' }), /--region/);
});

test('svg: net highlight dims the other nets', () => {
  const r = renderSvg(dump(), { view: 'all', net: 'VBUS' });
  assertWellFormed(r.svg);
  const trk = [...r.svg.matchAll(/class="trk" data-net="([^"]*)"[^>]*stroke="([^"]+)"/g)].map((m) => [m[1], m[2]]);
  assert.equal(trk.length, 21);
  for (const [net, col] of trk) assert.equal(col, net === 'VBUS' ? '#ffd400' : '#4a4a4a', net);
  assert.equal(trk.filter(([n]) => n === 'VBUS').length, 8);
  assert.equal(count(r.svg, /class="pad" data-net="VBUS" fill="#ffd400"/g), 4);
  assert.equal(count(r.svg, /class="pad" data-net="GND" fill="#666"/g), 12);
  assert.equal(count(r.svg, /class="via" data-net="VBUS"[^>]*fill="#ffd400"/g), 2);
  assert.match(r.title, /net=VBUS/);
});

test('svg: ratlines dashed, DRC markers, text escaped', () => {
  const d = dump();
  d.ratlines = [{ net: 'A&B<1>', x1: 5, y1: 5, x2: 20, y2: 15 }, { net: 'GND', x1: 1, y1: 1, x2: 2, y2: 2 }];
  d.unrouted = 2;
  d.drc = { state: 'failed', total: 1, violations: [{ rule: 'Clearance', x: 10, y: 10, obj1: 'a', obj2: 'b', why: 'too close' }] };
  d.parts[0].ref = 'C<1>';
  const rat = renderSvg(d, { view: 'ratlines' }).svg;
  assertWellFormed(rat);
  assert.equal(count(rat, /class="rat"[^>]*stroke-dasharray=/g), 2);
  assert.equal(count(rat, /class="trk"/g), 0);
  assert.ok(rat.includes('data-net="A&amp;B&lt;1&gt;"'));
  assert.ok(rat.includes('>C&lt;1&gt;</text>'));
  const drc = renderSvg(d, { view: 'drc' }).svg;
  assertWellFormed(drc);
  assert.equal(count(drc, /class="drc"/g), 1);
  assert.equal(count(drc, /class="rat"/g), 0);
  const t = textSummary(d);
  assert.match(t, /unrouted 2; DRC failed \(1 violations\)/);
  assert.match(t, /1 Clearance at 10,10: too close/);
  assert.match(asciiMap(d), /!/);
});

test('ascii map: one row per mm, legend, symbols', () => {
  const m = asciiMap(dump());
  const rows = m.split('\n');
  assert.equal(rows.length, 25 + 3);
  assert.match(rows[0], /^24 \.+$/);
  assert.match(rows[24], /^ 0 \.+$/);
  assert.equal(rows[0].length, 3 + 35);
  assert.match(m, /parts 1=C1 2=C2 3=D1 4=J1 5=R1 6=R2 7=R3 8=U1/);
  for (const ch of ['O', '*', '+', '=', '-', '8']) assert.ok(rows.slice(0, 25).join('').includes(ch), ch);
  assert.equal(rows[21][3 + 3], 'O', 'mounting hole at 3,3');
  const fine = asciiMap(dump(), { cell: 0.5, region: '5,0,20,13' });
  assert.equal(fine.split('\n').length, 26 + 3);
  assert.ok(!fine.includes('8=U1'));
  const net = asciiMap(dump(), { net: 'VBUS' });
  assert.match(net, /copper of net VBUS only/);
});

test('shortFp and findLatestDump', () => {
  assert.equal(shortFp('SOT-223-3_L6.5-W3.4-P2.30-LS7.0-BR'), 'SOT-223-3');
  assert.equal(shortFp('C0603'), 'C0603');
  assert.equal(shortFp('LED_0603-R'), 'LED_0603-R');
  assert.equal(shortFp(undefined), '-');
  const wd = tmpWorkdir();
  const ev = path.join(wd, '.easyeda-cli', 'evidence');
  fs.copyFileSync(FIXTURE, path.join(ev, '012-pcb-dump.json'));
  fs.writeFileSync(path.join(ev, '015-pcb-dump.json'), JSON.stringify({ ok: false, error: 'boom' })); // failed run: skipped
  fs.writeFileSync(path.join(ev, '020-pcb-check.json'), '{}');
  assert.equal(path.basename(findLatestDump(wd)), '012-pcb-dump.json');
  assert.equal(findLatestDump(tmpWorkdir(false)), null);
  assert.throws(() => loadDump(path.join(ev, '020-pcb-check.json')), /not a pcb-dump/);
});

test('cli through eda.mjs: text --latest prints the summary and a JSON line', () => {
  const r = cli(['text', '--latest', '--ascii']);
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.match(r.text, /^board 35 x 25 mm/);
  assert.match(r.text, /cell 1 mm/);
  assert.equal(r.json.ok, true);
  assert.equal(r.json.mode, 'text');
  assert.ok(r.json.file.endsWith('/.easyeda-cli/views/007-text.txt'), r.json.file);
  assert.equal(fs.readFileSync(r.json.file, 'utf8').trim(), r.text.trim());
  assert.equal(r.json.bytes, fs.statSync(r.json.file).size);
  assert.match(r.json.from, /007-pcb-dump\.json$/);
});

test('cli: svg with view, net, region and --out; --from', () => {
  const r = cli(['svg', '--view', 'top', '--net', 'VBUS', '--region', '5,0,20,13', '--px', '500']);
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.deepEqual(r.json.px.slice(0, 1), [500]);
  assert.ok(r.json.file.endsWith('/views/007-top-VBUS-r5_0_20_13.svg'), r.json.file);
  const svg = fs.readFileSync(r.json.file, 'utf8');
  assertWellFormed(svg);
  assert.equal(r.json.bytes, Buffer.byteLength(svg));
  const wd = tmpWorkdir(false);
  const out = path.join(wd, 'sub', 'board.svg');
  const r2 = cli(['svg', '--from', FIXTURE, '--out', out], { wd });
  assert.equal(r2.status, 0, r2.stdout + r2.stderr);
  assert.ok(fs.existsSync(out));
  assert.equal(r2.json.view, 'all');
});

test('cli: png falls back to the SVG path with exit 0 when no converter works', () => {
  const r = cli(['png', '--view', 'place'], { env: { EASYEDA_VIEW_SKIP: 'pymupdf,browser' } });
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.equal(r.json.ok, true);
  assert.equal(r.json.png, false);
  assert.match(r.json.file, /007-place\.svg$/);
  assert.match(r.json.note, /SVG/);
  assert.ok(fs.existsSync(r.json.file));
});

test('cli: errors', () => {
  const none = cli(['text'], { wd: tmpWorkdir(false) });
  assert.equal(none.status, 2);
  assert.equal(none.json.ok, false);
  assert.match(none.json.error, /pcb-dump/);
  assert.equal(cli(['svg', '--view', 'sideways']).status, 4);
  assert.equal(cli(['jpeg']).status, 4);
  assert.equal(cli(['svg', '--region', '1,2']).status, 4);
  const net = cli(['svg', '--net', 'NOPE']);
  assert.equal(net.status, 2);
  assert.match(net.json.error, /not in the dump/);
  let out = '';
  assert.equal(viewCli([], { stdout: { write: (s) => { out += s; } }, stderr: { write() {} } }), 4);
  assert.match(out, /view <text\|ascii\|svg\|png>/);
});

test('snippets compile with the prelude', () => {
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const prelude = fs.readFileSync(path.join(SNIPPETS, '_prelude.js'), 'utf8');
  for (const name of ['pcb-dump.js', 'sch-view.js']) {
    const body = fs.readFileSync(path.join(SNIPPETS, name), 'utf8');
    assert.doesNotThrow(() => new AsyncFunction('eda', '__CLI__', prelude + '\n' + body), name);
    assert.match(body, /^\/\/ Read-only\./, `${name} header says read-only`);
    assert.ok(!/eda\.\w+\.(create\w*|delete\w*|modify\w*|update|add\w*|remove\w*|set\w*|save|importChanges|rebuild\w*|startAutoRouting)\(/.test(body.replace(/\/\/.*$/gm, '')), `${name} calls no writing API`);
  }
});

test('pcb-dump snippet against a fake editor: frame, pad boxes, filters', async () => {
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const code = fs.readFileSync(path.join(SNIPPETS, '_prelude.js'), 'utf8') + '\n' + fs.readFileSync(path.join(SNIPPETS, 'pcb-dump.js'), 'utf8');
  const obj = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => ['getState_' + k, () => v]));
  const MM = 1 / 0.0254;
  const pads = {
    c1: [obj({ PrimitiveId: 'e1', PadNumber: '1', Net: 'A', X: 1000 + 10 * MM, Y: 500 + 9 * MM, Rotation: -90, Layer: 1, Pad: ['RECT', 1 * MM, 2 * MM, 0], Hole: null }),
      obj({ PrimitiveId: 'e2', PadNumber: '2', Net: 'GND', X: 1000 + 10 * MM, Y: 500 + 11 * MM, Rotation: -90, Layer: 12, Pad: ['OVAL', 1 * MM, 2 * MM], Hole: ['SLOT', 0.5 * MM, 1 * MM] })],
  };
  const eda = {
    dmt_Project: { waitForReady: async () => true },
    dmt_Pcb: { getAllPcbsInfo: async () => [{ uuid: 'p', name: 'PCB1' }] },
    dmt_EditorControl: { openDocument: async () => 'tab', waitForDocumentReady: async () => true, activateDocument: async () => true },
    pcb_PrimitivePolyline: { getAll: async () => [Object.assign(obj({ Layer: 11, PrimitiveId: 'o' }), { getState_Polygon: () => ({ getSource: () => ['R', 1000, 500 + 20 * MM, 30 * MM, 20 * MM, 0, 0] }) })] },
    pcb_PrimitiveLine: { getAll: async () => [
      obj({ PrimitiveId: 't1', Net: 'A', Layer: 1, LineWidth: 10, StartX: 1000, StartY: 500, EndX: 1000 + 5 * MM, EndY: 500 }),
      obj({ PrimitiveId: 't2', Net: 'B', Layer: 2, LineWidth: 10, StartX: 1000 + 20 * MM, StartY: 500 + 10 * MM, EndX: 1000 + 25 * MM, EndY: 500 + 10 * MM }),
      obj({ PrimitiveId: 's1', Net: '', Layer: 3, LineWidth: 6, StartX: 0, StartY: 0, EndX: 9, EndY: 9 })] },
    pcb_PrimitiveArc: { getAll: async () => [] },
    pcb_PrimitiveVia: { getAll: async () => [obj({ PrimitiveId: 'v1', Net: 'A', X: 1000 + 5 * MM, Y: 500, Diameter: 24, HoleDiameter: 12, ViaType: 0 })] },
    pcb_PrimitiveComponent: {
      getAll: async () => [obj({ PrimitiveId: 'c1', Designator: 'C1', Footprint: { name: 'C0603' }, SupplierId: 'C1', Layer: 1, X: 1000 + 10 * MM, Y: 500 + 10 * MM, Rotation: 270, PrimitiveLock: false })],
      getAllPinsByPrimitiveId: async (id) => pads[id] || [],
    },
    pcb_Primitive: { getPrimitivesBBox: async () => ({ minX: 1000 + 9 * MM, minY: 500 + 8 * MM, maxX: 1000 + 11 * MM, maxY: 500 + 12 * MM }) },
    pcb_PrimitivePad: { getAll: async () => [obj({ PrimitiveId: 'c1e1', PadNumber: '1' }), obj({ PrimitiveId: 'h1', PadNumber: 'MH1', X: 1000 + 3 * MM, Y: 500 + 3 * MM, Layer: 12, Pad: ['ELLIPSE', 2 * MM, 2 * MM], Hole: ['ROUND', 2 * MM] })] },
    pcb_Net: { getAllNetsName: async () => ['A', 'B', 'GND'] },
    pcb_PrimitivePour: { getAll: async () => [] },
    pcb_PrimitiveRegion: { getAll: async () => [] },
    pcb_Document: { getRatlines: async () => ({ items: [{ net: 'B', start: { x: 1000, y: 500 }, end: { x: 1000 + 2 * MM, y: 500 + 2 * MM } }], hasMore: false, total: 1 }) },
    pcb_Drc: { checkDetailed: async () => { throw new Error('INCOMPLETE_RESULT'); } },
  };
  const run = (args) => new AsyncFunction('eda', '__CLI__', code)(eda, { args });
  const d = await run({ include: ['outline', 'parts', 'pads', 'tracks', 'vias', 'ratlines', 'drc'] });
  assert.equal(d.ok, true);
  assert.deepEqual(d.originMil, [1000, 500]);
  assert.deepEqual([d.board.w, d.board.h], [30, 20]);
  assert.deepEqual(d.board.outline, [[0, 0], [30, 0], [30, 20], [0, 20]]);
  assert.deepEqual(d.board.holes, [{ id: 'h1', num: 'MH1', x: 3, y: 3, d: 2 }]);
  const c1 = d.parts[0];
  assert.deepEqual([c1.ref, c1.x, c1.y, c1.rot, c1.side, c1.fp], ['C1', 10, 10, 270, 'top', 'C0603']);
  assert.deepEqual(c1.bbox, [9, 8, 11, 12]);
  assert.deepEqual(c1.padBox, [9, 8.5, 11, 11.5], 'pads are 1 x 2 mm turned by 270: 2 wide, 1 high');
  assert.deepEqual(c1.pads[0], { num: '1', net: 'A', x: 10, y: 9, w: 1, h: 2, rot: 270, hole: 0, layer: 1, shape: 'RECT' });
  assert.equal(c1.pads[1].hole, 1);
  assert.equal(d.tracks.length, 2, 'silkscreen lines are not tracks');
  assert.deepEqual(d.tracks[0], { id: 't1', net: 'A', layer: 1, w: 0.254, x1: 0, y1: 0, x2: 5, y2: 0 });
  assert.deepEqual(d.vias[0], { id: 'v1', net: 'A', x: 5, y: 0, d: 0.61, hole: 0.305, type: 0 });
  assert.deepEqual(d.ratlines, [{ net: 'B', x1: 0, y1: 0, x2: 2, y2: 2 }]);
  assert.equal(d.unrouted, 1);
  assert.equal(d.drc.state, 'error', 'an incomplete DRC is never a pass');
  assert.equal(d.keepouts, undefined);
  // defaults leave DRC out; filters cut copper and pads but keep the parts and their pad boxes
  const f = await run({ nets: ['A'], regionMm: [0, 0, 12, 12] });
  assert.equal(f.drc, undefined);
  assert.deepEqual(f.tracks.map((t) => t.id), ['t1']);
  assert.deepEqual(f.parts[0].pads.map((p) => p.num), ['1']);
  assert.deepEqual(f.parts[0].padBox, [9, 8.5, 11, 11.5]);
  assert.deepEqual(f.ratlines, []);
  assert.equal((await run({ include: ['nope'] })).error.code, 'PARAM_INVALID');
  // the dump renders
  assertWellFormed(renderSvg(d, { view: 'all' }).svg);
  assert.match(textSummary(d), /^board 30 x 20 mm/);
});
