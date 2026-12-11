import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { buildReport, groupBom } from '../scripts/report.mjs';

function workdir(steps) {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-report-'));
  const ev = path.join(wd, '.easyeda-cli', 'evidence');
  fs.mkdirSync(ev, { recursive: true });
  const out = path.join(wd, 'fab');
  fs.mkdirSync(out);
  for (const f of ['b_gerber.zip', 'b_bom.xlsx', 'b_cpl.xlsx']) fs.writeFileSync(path.join(out, f), f);
  steps.forEach((s, i) => {
    const value = typeof s.value === 'function' ? s.value(out) : s.value;
    fs.writeFileSync(path.join(ev, `${String(i + 1).padStart(3, '0')}-${s.step}.json`),
      JSON.stringify({ step: s.step, ok: s.ok ?? true, value }));
  });
  return { wd, out };
}

const base = [
  { step: 'pcb-import', value: { ok: true, layers: 2, components: [
    { designator: 'R2', footprint: 'R0402', supplierId: 'C25905' },
    { designator: 'R1', footprint: 'R0402', supplierId: 'C25905' },
    { designator: 'U1', footprint: 'SOT-223', supplierId: 'C6186' }] } },
  { step: 'pcb-outline', value: { ok: true, sizeMm: [35, 25], cornerMm: 1.5, holes: [] } },
  { step: 'sch-check', value: { ok: true, counts: { fatalError: 0, error: 0, warn: 0, overlaps: 0, isolated: 0 } } },
  { step: 'pcb-check', value: { ok: true, state: 'passed', totalViolations: 0, unroutedRatlines: 0 } },
  { step: 'export-mfg', value: (out) => ({ ok: true, outDir: out }) },
];

test('report: all checks current -> PASS with BOM and hashes', () => {
  const { wd } = workdir(base);
  const r = buildReport({ workdir: wd });
  assert.equal(r.passed, true, JSON.stringify(r.gate));
  assert.match(r.markdown, /Release gate: PASS/);
  assert.match(r.markdown, /\| R1, R2 \| 2 \| R0402 \| C25905 \|/);
  assert.match(r.markdown, /35 × 25 mm/);
  assert.match(r.markdown, /b_gerber\.zip \| \d+ B \| `[0-9a-f]{64}`/);
});

test('report: a PCB edit after pcb-check makes the gate FAIL as stale', () => {
  const steps = [...base.slice(0, 4), { step: 'pcb-route', value: { ok: true } }, base[4]];
  const { wd } = workdir(steps);
  const r = buildReport({ workdir: wd });
  assert.equal(r.passed, false);
  assert.match(r.markdown, /STALE/);
});

test('report: failed pcb-check -> FAIL', () => {
  const steps = base.map((s) => (s.step === 'pcb-check'
    ? { step: 'pcb-check', ok: false, value: { ok: false, state: 'failed', totalViolations: 3, unroutedRatlines: 0 } } : s));
  const { wd } = workdir(steps);
  assert.equal(buildReport({ workdir: wd }).passed, false);
});

test('report: missing LCSC number fails the gate', () => {
  const steps = base.map((s) => (s.step === 'pcb-import'
    ? { step: 'pcb-import', value: { ok: true, layers: 2, components: [{ designator: 'J1', footprint: 'X' }] } } : s));
  const { wd } = workdir(steps);
  const r = buildReport({ workdir: wd });
  assert.equal(r.passed, false);
  assert.match(r.markdown, /missing on J1/);
});

test('groupBom sorts designators naturally', () => {
  const g = groupBom([{ designator: 'R10', footprint: 'a', lcsc: 'C1' }, { designator: 'R2', footprint: 'a', lcsc: 'C1' }]);
  assert.deepEqual(g[0].refs, ['R2', 'R10']);
});
