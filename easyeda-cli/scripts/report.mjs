#!/usr/bin/env node
// Build REPORT.md for a board from the wrapper's evidence files and the export folder.
//
//   node report.mjs [--workdir DIR] [--out-dir DIR] [--title TEXT] [--output FILE] [--stdout]
//
// Inputs (all from <workdir>/.easyeda-cli/evidence/NNN-<step>.json):
//   env, project-create, pcb-outline, pcb-import, pcb-place, sch-check, pcb-check, export-mfg.
// The newest successful file of each step is used. The report says FAIL when the newest
// check is not ok, or when a design edit came after the newest check (stale check).
// Exit codes: 0 report written and release gate passed, 2 report written but gate failed,
// 4 usage or missing inputs.

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';

const SCH_EDITS = ['sch-place', 'sch-connect', 'sch-update', 'sch-pages'];
const PCB_EDITS = ['pcb-import', 'pcb-outline', 'pcb-place', 'pcb-route', 'pcb-pour', 'pcb-track', 'pcb-keepout'];

export function loadEvidence(workdir) {
  const dir = path.join(workdir, '.easyeda-cli', 'evidence');
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir)
    .filter((f) => /^\d+-.+\.json$/.test(f))
    .sort((a, b) => parseInt(a, 10) - parseInt(b, 10))
    .map((f) => {
      try {
        const j = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
        return { file: f, seq: parseInt(f, 10), step: j.step || f.replace(/^\d+-|\.json$/g, ''), ...j };
      } catch { return null; }
    })
    .filter(Boolean);
}

const lastOf = (ev, step, okOnly = true) => [...ev].reverse().find((e) => e.step === step && (!okOnly || e.ok));
const lastAny = (ev, steps) => [...ev].reverse().find((e) => steps.includes(e.step) && e.ok);

function sha256(file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

function fmtSize(n) {
  if (n >= 1 << 20) return `${(n / (1 << 20)).toFixed(1)} MB`;
  if (n >= 1 << 10) return `${(n / (1 << 10)).toFixed(1)} KB`;
  return `${n} B`;
}

// Components: newest pcb-import gives designator/footprint/LCSC; newest pcb-place gives final boxes.
function components(ev) {
  const imp = lastOf(ev, 'pcb-import');
  const list = imp?.value?.components || [];
  return list.map((c) => ({
    designator: c.designator, footprint: c.footprint, lcsc: c.supplierId || '',
    layer: c.layer === 2 ? 'Bottom' : 'Top',
  }));
}

export function groupBom(comps) {
  const groups = new Map();
  for (const c of comps) {
    const key = `${c.lcsc}|${c.footprint}`;
    if (!groups.has(key)) groups.set(key, { lcsc: c.lcsc, footprint: c.footprint, refs: [] });
    groups.get(key).refs.push(c.designator);
  }
  const natural = (a, b) => a.localeCompare(b, undefined, { numeric: true });
  return [...groups.values()]
    .map((g) => ({ ...g, refs: g.refs.sort(natural) }))
    .sort((a, b) => natural(a.refs[0], b.refs[0]));
}

export function buildReport({ workdir, outDir, title }) {
  const ev = loadEvidence(workdir);
  if (!ev.length) throw Object.assign(new Error(`no evidence in ${workdir}/.easyeda-cli/evidence`), { code: 4 });

  const env = lastOf(ev, 'env')?.value;
  const proj = lastOf(ev, 'project-create')?.value;
  const outline = lastOf(ev, 'pcb-outline')?.value;
  const imp = lastOf(ev, 'pcb-import')?.value;
  const schCheck = lastOf(ev, 'sch-check', false);
  const pcbCheck = lastOf(ev, 'pcb-check', false);
  const exp = lastOf(ev, 'export-mfg');
  const exportDir = outDir || exp?.value?.outDir;

  const gate = [];
  const addGate = (name, pass, detail) => gate.push({ name, pass, detail });

  // Schematic check, and whether it is stale.
  const lastSchEdit = lastAny(ev, SCH_EDITS);
  if (!schCheck) addGate('Schematic check', false, 'no sch-check evidence');
  else {
    const c = schCheck.value?.counts || {};
    const stale = lastSchEdit && lastSchEdit.seq > schCheck.seq;
    addGate('Schematic check', schCheck.ok && !stale,
      `${schCheck.ok ? 'ok' : 'FAILED'}; fatal ${c.fatalError ?? '?'}, errors ${c.error ?? '?'}, warnings ${c.warn ?? '?'}, overlaps ${c.overlaps ?? '?'}, isolated ${c.isolated ?? '?'}`
      + (stale ? `; STALE: ${lastSchEdit.file} came after ${schCheck.file}` : ''));
  }
  const lastPcbEdit = lastAny(ev, PCB_EDITS);
  if (!pcbCheck) addGate('PCB DRC', false, 'no pcb-check evidence');
  else {
    const v = pcbCheck.value || {};
    const stale = lastPcbEdit && lastPcbEdit.seq > pcbCheck.seq;
    addGate('PCB DRC', pcbCheck.ok && !stale,
      `${v.state ?? '?'}; violations ${v.totalViolations ?? '?'}, unrouted ${v.unroutedRatlines ?? '?'}, outline polylines ${v.outlinePolylines ?? '?'}`
      + (stale ? `; STALE: ${lastPcbEdit.file} came after ${pcbCheck.file}` : ''));
  }
  // The export must come after the last check of each kind.
  if (!exp) addGate('Manufacturing export', false, 'no successful export-mfg evidence');
  else {
    const lastEdit = Math.max(lastSchEdit?.seq ?? -1, lastPcbEdit?.seq ?? -1);
    const stale = lastEdit > exp.seq;
    addGate('Manufacturing export', !stale, stale ? `STALE: a design edit came after ${exp.file}` : `from ${exp.file}`);
  }

  // Files on disk with hashes.
  const files = [];
  if (exportDir && fs.existsSync(exportDir)) {
    for (const f of fs.readdirSync(exportDir).sort()) {
      const p = path.join(exportDir, f);
      if (!fs.statSync(p).isFile() || f === 'REPORT.md') continue;
      files.push({ name: f, size: fs.statSync(p).size, sha256: sha256(p) });
    }
    for (const need of [/gerber/i, /bom/i, /(cpl|pick)/i]) {
      if (!files.some((f) => need.test(f.name))) addGate('Required file', false, `no file matching ${need} in ${exportDir}`);
    }
  } else addGate('Export folder', false, `not found: ${exportDir ?? '(none)'}`);

  const comps = components(ev);
  const bom = groupBom(comps);
  const noLcsc = comps.filter((c) => !c.lcsc).map((c) => c.designator);
  if (noLcsc.length) addGate('LCSC part numbers', false, `missing on ${noLcsc.join(', ')}`);

  const passed = gate.every((g) => g.pass);
  const L = [];
  const name = title || proj?.friendlyName || 'Board';
  L.push(`# ${name}: build report`, '');
  L.push(`Generated ${new Date().toISOString()} by easyeda-cli report.mjs from ${ev.length} evidence files.`, '');
  L.push(`**Release gate: ${passed ? 'PASS' : 'FAIL'}**`, '');
  L.push('| Check | Result | Detail |', '|---|---|---|');
  for (const g of gate) L.push(`| ${g.name} | ${g.pass ? 'pass' : 'FAIL'} | ${g.detail} |`);
  L.push('');

  L.push('## Board', '');
  L.push('| Item | Value |', '|---|---|');
  if (env) L.push(`| EasyEDA Pro | ${env.version} (${env.mode}) |`);
  if (proj) L.push(`| Project | ${proj.friendlyName ?? ''} (${proj.projectUuid}) |`);
  if (outline) {
    L.push(`| Size | ${outline.sizeMm[0]} × ${outline.sizeMm[1]} mm, corner radius ${outline.cornerMm} mm |`);
    L.push(`| Mounting holes | ${(outline.holes || []).length}${outline.holes?.length ? ` × Ø${outline.holes[0].diameterMm} mm at ${outline.holes.map((h) => `(${h.xMm}, ${h.yMm})`).join(' ')}` : ''} |`);
  }
  if (imp) L.push(`| Copper layers | ${imp.layers} |`);
  if (imp?.netCount !== undefined) L.push(`| Nets | ${imp.netCount} |`);
  else if (schCheck?.value?.nets) L.push(`| Nets | ${schCheck.value.nets.count} |`);
  L.push(`| Components | ${comps.length} (${bom.length} unique) |`);
  L.push('');

  L.push('## Bill of materials', '');
  L.push('| Designators | Qty | Footprint | LCSC |', '|---|---|---|---|');
  for (const g of bom) L.push(`| ${g.refs.join(', ')} | ${g.refs.length} | ${g.footprint} | ${g.lcsc || '**missing**'} |`);
  L.push('', 'The exported BOM .xlsx is authoritative for values and manufacturer part numbers.', '');

  const warns = schCheck?.value?.warnings || [];
  const viol = pcbCheck?.value?.violations || [];
  if (warns.length || viol.length) {
    L.push('## Open check findings', '');
    for (const w of warns) L.push(`- Schematic ${w.type}: ${w.rule} ${(w.primitives || []).join(', ')}`);
    for (const v of viol) L.push(`- PCB: ${v.ruleName ?? v.rule ?? ''} ${v.errorType ?? ''} at ${JSON.stringify(v.positionMm ?? v.position ?? '')}`);
    L.push('');
  }

  L.push('## Files', '', `Folder: \`${exportDir ?? '(none)'}\``, '');
  L.push('| File | Size | SHA-256 |', '|---|---|---|');
  for (const f of files) L.push(`| ${f.name} | ${fmtSize(f.size)} | \`${f.sha256}\` |`);
  L.push('');
  L.push('## Ordering', '', 'No order has been placed. An order URL is generated only after an explicit yes in chat; the user reviews and pays on JLCPCB.', '');

  return { markdown: L.join('\n'), passed, exportDir, gate };
}

function parseArgs(argv) {
  const o = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--stdout') o.stdout = true;
    else if (a.startsWith('--')) o[a.slice(2).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = argv[++i];
    else throw Object.assign(new Error(`unexpected argument ${a}`), { code: 4 });
  }
  return o;
}

export function main(argv = process.argv.slice(2)) {
  let o;
  try { o = parseArgs(argv); } catch (e) { console.error(e.message); return 4; }
  const workdir = path.resolve(o.workdir || process.env.EASYEDA_CLI_WORKDIR || process.cwd());
  let r;
  try { r = buildReport({ workdir, outDir: o.outDir, title: o.title }); } catch (e) { console.error(e.message); return e.code || 4; }
  if (o.stdout) process.stdout.write(r.markdown + '\n');
  else {
    const out = o.output || (r.exportDir ? path.join(r.exportDir, 'REPORT.md') : path.join(workdir, 'REPORT.md'));
    fs.writeFileSync(out, r.markdown + '\n', 'utf8');
    console.log(JSON.stringify({ ok: r.passed, report: out.replace(/\\/g, '/'), gate: r.gate }, null, 2));
  }
  return r.passed ? 0 : 2;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) process.exitCode = main();
