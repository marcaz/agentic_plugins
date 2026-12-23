// ===== easyeda-cli prelude (prepended to every snippet by eda.mjs) =====
// Runs as the body of an async function inside the editor. `eda` is the editor API,
// `__CLI__.args` holds the JSON object passed with --args. Every snippet must
// `return` an object with `ok: true|false`; eda.mjs fails the step on ok:false.
const A = (typeof __CLI__ !== 'undefined' && __CLI__ && __CLI__.args) || {};
const MIL_PER_MM = 1 / 0.0254;          // 39.37007874
const mm2mil = (mm) => mm * MIL_PER_MM; // PCB unit is mil
const mil2mm = (mil) => Math.round(mil * 0.0254 * 1000) / 1000;
const SCH_UNIT_MIL = 10;                // schematic coordinates are in units of 10 mil

function fail(code, message, extra) { return Object.assign({ ok: false, error: { code, message } }, extra || {}); }

// Timer-based sleep. Use only for job polling, never as a substitute for readiness barriers.
function sleep(ms) {
  return new Promise((resolve) => {
    try { eda.sys_Timer.setTimeoutTimer('easyeda-cli-' + Date.now() + '-' + Math.random(), ms, resolve); }
    catch (e) { setTimeout(resolve, ms); }
  });
}

// Unwrap a Source API result ({ok:true,value}|{ok:false,error}); throws a tagged Error on failure.
function src(res, what) {
  if (res && res.ok === true) return res.value;
  const err = (res && res.error) || { code: 'UNKNOWN', message: JSON.stringify(res) };
  const e = new Error((what ? what + ': ' : '') + err.code + ': ' + err.message);
  e.code = err.code; e.sourceError = err;
  throw e;
}

async function projectReady(timeoutMs) {
  const ok = await eda.dmt_Project.waitForReady(undefined, timeoutMs || 60000);
  if (!ok) throw Object.assign(new Error('project tree not ready (waitForReady false)'), { code: 'NOT_READY' });
}

async function currentProject() {
  const p = await eda.dmt_Project.getCurrentProjectInfo();
  if (!p || !p.uuid) throw Object.assign(new Error('no current project in this session: open or create one first'), { code: 'NO_PROJECT' });
  return p;
}

// Resolve {projectId, schematicName, pageName} for Source APIs. Defaults: first schematic, first page.
async function pageTarget(args) {
  const a = args || A;
  const p = await currentProject();
  await projectReady();
  const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
  if (!schs || !schs.length) throw Object.assign(new Error('project has no schematic'), { code: 'SCHEMATIC_NOT_FOUND' });
  const sch = a.schematicName ? schs.find((s) => s.name === a.schematicName) : schs[0];
  if (!sch) throw Object.assign(new Error('schematic not found: ' + a.schematicName + ' (have: ' + schs.map((s) => s.name).join(', ') + ')'), { code: 'SCHEMATIC_NOT_FOUND' });
  const pages = sch.page || [];
  const pg = a.pageName ? pages.find((x) => String(x.name).toLowerCase() === String(a.pageName).toLowerCase()) : pages[0];
  if (!pg) throw Object.assign(new Error('page not found: ' + a.pageName + ' (have: ' + pages.map((x) => x.name).join(', ') + ')'), { code: 'PAGE_NOT_FOUND' });
  return { projectId: p.uuid, schematicName: sch.name, pageName: pg.name, pageUuid: pg.uuid, schematicUuid: sch.uuid };
}

// Open a document (page/PCB uuid), wait until ready and activate it. Returns the tab id.
async function openDoc(uuid, timeoutMs) {
  const tabId = await eda.dmt_EditorControl.openDocument(uuid);
  if (!tabId) throw Object.assign(new Error('openDocument failed for ' + uuid), { code: 'OPEN_FAILED' });
  const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, timeoutMs || 60000);
  if (!ready) throw Object.assign(new Error('document not ready: ' + uuid), { code: 'NOT_READY' });
  await eda.dmt_EditorControl.activateDocument(tabId);
  return tabId;
}

// Canvas barrier after Source writes (only works while a schematic editor is active).
async function schConsistent(timeoutMs) {
  const r = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: timeoutMs || 60000 });
  if (r && r.ok) return r;
  if (r && !r.ok && !r.timeout) throw Object.assign(new Error('waitForAllDocsConsistent unavailable: a schematic page must be the active document'), { code: 'BARRIER_UNAVAILABLE', details: r });
  throw Object.assign(new Error('waitForAllDocsConsistent timed out'), { code: 'BARRIER_TIMEOUT', details: r && r.details });
}

// Disk barrier for .eprj3 folder projects (notApplicable on cloud projects counts as success).
async function persistReady(projectId, timeoutMs) {
  return src(await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: timeoutMs || 30000 }), 'waitForPersistReady');
}

// The PCB to work on: by name, else the one in the active tab, else the only one. Several and none active is an error:
// guessing would open, and possibly save, the wrong board.
async function pcbTarget(args) {
  const a = args || A;
  await projectReady();
  const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
  if (!pcbs || !pcbs.length) throw Object.assign(new Error('project has no PCB'), { code: 'PCB_NOT_FOUND' });
  if (a.pcbName) { const p = pcbs.find((x) => x.name === a.pcbName); if (!p) throw Object.assign(new Error('PCB not found: ' + a.pcbName + ' (have: ' + pcbs.map((x) => x.name).join(', ') + ')'), { code: 'PCB_NOT_FOUND' }); return p; }
  let active = null; try { active = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch (e) { active = null; }
  const here = active && pcbs.find((x) => x.uuid === active.uuid); if (here) return here;
  if (pcbs.length > 1) throw Object.assign(new Error('the project has several PCBs and none of them is the active tab: pass pcbName (' + pcbs.map((x) => x.name).join(', ') + ')'), { code: 'AMBIGUOUS_PCB' });
  return pcbs[0];
}
const isActive = async (uuid) => { const d = await eda.dmt_SelectControl.getCurrentDocumentInfo(); return !!d && d.uuid === uuid; };
// Makes a board active again after the user switched tabs. False when that fails: then nothing may be written.
async function backTo(uuid) { if (await isActive(uuid)) return true; try { await openDoc(uuid); } catch (e) { return false; } return isActive(uuid); }

// Plain-object view of a PCB component primitive.
function compInfo(c) {
  const g = (k) => { try { return c['getState_' + k](); } catch (e) { return undefined; } };
  return {
    primitiveId: g('PrimitiveId'), designator: g('Designator'), name: g('Name'), footprint: g('Footprint') && (g('Footprint').name || g('Footprint').uuid || g('Footprint')),
    layer: g('Layer'), x: g('X'), y: g('Y'), rotation: g('Rotation'), supplierId: g('SupplierId'),
  };
}

// Save File/Blob to an absolute path (directory must exist or be creatable). Never overwrites.
async function saveTo(dir, fileName, data) {
  const d = String(dir).replace(/\\/g, '/').replace(/\/?$/, '/');
  await eda.sys_FileSystem.createDirectoryInFileSystem(d);
  const full = d + fileName;
  if (await eda.sys_FileSystem.existsPathInFileSystem(full)) throw Object.assign(new Error('refusing to overwrite ' + full + ' (export into a new folder)'), { code: 'EXISTS' });
  const ok = await eda.sys_FileSystem.saveFileToFileSystem(full, data);
  if (!ok) throw Object.assign(new Error('saveFileToFileSystem returned false for ' + full), { code: 'SAVE_FAILED' });
  return { path: full, size: data && data.size };
}

// Wrap the snippet's main(): converts thrown errors into {ok:false} results with the code.
async function guarded(fn) {
  try { return await fn(); }
  catch (e) { return fail(e.code || 'EXCEPTION', String(e && e.message || e), e.details ? { details: e.details } : undefined); }
}
// Compact board data in mil for scripts/lib (see docs/board-model.md). The hash below must stay identical to
// boardRev() in scripts/lib/board.mjs (tests/lib.test.mjs compares them).
const f1_ = (n) => (Math.round(n * 10 + 0.001) / 10 + 0).toFixed(1);
// Geometry hash: independent of object ids (the editor re-creates ids) and of track direction.
function boardRev(raw) {
  const rows = [];
  for (const [, net, l, w, x1, y1, x2, y2] of raw.lines) { const a = f1_(x1) + ',' + f1_(y1); const b = f1_(x2) + ',' + f1_(y2); rows.push(['L', net, l, f1_(w), ...(a < b ? [a, b] : [b, a])].join('|')); }
  for (const [, net, x, y, h, d, t] of raw.vias) rows.push(['V', net, f1_(x), f1_(y), f1_(h), f1_(d), t || 0].join('|'));
  for (const c of raw.comps) rows.push(['C', c.ref, f1_(c.x), f1_(c.y), f1_(((c.rot % 360) + 360) % 360), c.layer].join('|'));
  if (raw.sig) rows.push('S|' + raw.sig);
  const s = rows.sort().join('\n'); let h1 = 0x811c9dc5; let h2 = 0x1000193;
  for (let i = 0; i < s.length; i++) { const c = s.charCodeAt(i); h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0; h2 = Math.imul(h2 + c, 0x85ebca6b) >>> 0; h2 ^= h2 >>> 13; }
  return (h1 >>> 0).toString(16).padStart(8, '0') + (h2 >>> 0).toString(16).padStart(8, '0');
}

const st_ = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
const n3_ = (n) => (typeof n === 'number' ? Math.round(n * 1000) / 1000 : n);
const isCopper_ = (l) => l === 1 || l === 2 || (l >= 15 && l <= 46);
async function boardCopper() {
  const lines = ((await eda.pcb_PrimitiveLine.getAll()) || []).filter((l) => isCopper_(st_(l, 'Layer'))).map((l) => [st_(l, 'PrimitiveId'), st_(l, 'Net') || '', st_(l, 'Layer'), n3_(st_(l, 'LineWidth')), n3_(st_(l, 'StartX')), n3_(st_(l, 'StartY')), n3_(st_(l, 'EndX')), n3_(st_(l, 'EndY')), st_(l, 'PrimitiveLock') ? 1 : 0]);
  const vias = ((await eda.pcb_PrimitiveVia.getAll()) || []).map((v) => [st_(v, 'PrimitiveId'), st_(v, 'Net') || '', n3_(st_(v, 'X')), n3_(st_(v, 'Y')), n3_(st_(v, 'HoleDiameter')), n3_(st_(v, 'Diameter')), st_(v, 'ViaType') || 0, st_(v, 'PrimitiveLock') ? 1 : 0]);
  const comps = ((await eda.pcb_PrimitiveComponent.getAll()) || []).map((c) => ({ ref: st_(c, 'Designator') || st_(c, 'PrimitiveId'), id: st_(c, 'PrimitiveId'), layer: st_(c, 'Layer'), x: n3_(st_(c, 'X')), y: n3_(st_(c, 'Y')), rot: n3_(st_(c, 'Rotation')) || 0, locked: !!st_(c, 'PrimitiveLock'), part: st_(c, 'ManufacturerId') || undefined }));
  // Everything else that decides whether a route is legal goes into one signature, so that a changed rule, outline, keep-out or arc
  // makes an old proposal stale too.
  const txt = []; const rnd = (k, v) => (typeof v === 'number' ? Math.round(v * 1000) / 1000 : v); const add = async (name, f) => { try { txt.push(name + JSON.stringify(await f(), rnd)); } catch (e) { txt.push(name + '?'); } };
  await add('rules', () => eda.pcb_Drc.getCurrentRuleConfiguration()); await add('net', () => eda.pcb_Drc.getNetRules());
  await add('arc', async () => ((await eda.pcb_PrimitiveArc.getAll()) || []).map((a) => ['Net', 'Layer', 'LineWidth', 'StartX', 'StartY', 'EndX', 'EndY', 'ArcAngle'].map((k) => st_(a, k)).join()).sort());
  await add('poly', async () => ((await eda.pcb_PrimitivePolyline.getAll()) || []).filter((p) => st_(p, 'Layer') === 11 || isCopper_(st_(p, 'Layer'))).map((p) => [st_(p, 'Layer'), st_(p, 'Net'), p.getState_Polygon().getSource()]).map((x) => JSON.stringify(x, rnd)).sort());
  await add('region', async () => ((await eda.pcb_PrimitiveRegion.getAll()) || []).map((p) => JSON.stringify([st_(p, 'Layer'), st_(p, 'RuleType'), p.getState_ComplexPolygon().getSource()], rnd)).sort());
  let h = 0x811c9dc5; const t = txt.join('\n'); for (let i = 0; i < t.length; i++) h = Math.imul(h ^ t.charCodeAt(i), 0x01000193) >>> 0;
  return { lines, vias, comps, sig: h.toString(16) };
}
// The numbers of the active rule configuration that matter for routing, in mil. Missing rules stay undefined.
async function boardRulesMil() {
  const out = { via: {}, engine: {} };
  try {
    const raw = await eda.pcb_Drc.getCurrentRuleConfiguration(); const cfg = (raw && raw.config) || raw || {}; const U = { mm: 1 / 0.0254, mil: 1, inch: 1000 }; const r = (n, u) => (typeof n === 'number' ? Math.round(n * (U[u] || U.mm) * 1000) / 1000 : undefined);
    const pick = (g) => { const v = Object.values(g || {}).filter((x) => x && typeof x === 'object'); return v.find((x) => x.isSetDefault) || v[0]; };
    const v = pick((cfg.Physics || {})['Via Size']); if (v && v.form) out.via = { minD: r(v.form.viaOuterdiameterMin, v.unit), minH: r(v.form.viaInnerdiameterMin, v.unit), defD: r(v.form.viaOuterdiameterDefault, v.unit), defH: r(v.form.viaInnerdiameterDefault, v.unit) };
    const s = pick((cfg.Spacing || {})['Safe Spacing']); const t = s && s.tables && Object.values(s.tables)[0];
    if (t) { const c = (a, b) => { const i = s.row.indexOf(a); const j = s.column.indexOf(b); const x = s.row.indexOf(b); const y = s.column.indexOf(a); const n = t.content[i] && t.content[i][j] !== undefined ? t.content[i][j] : t.content[x] && t.content[x][y]; return r(n, s.unit); }; const e = out.engine; const max = (...n) => { const f = n.filter((q) => q !== undefined); return f.length ? Math.max(...f) : undefined; }; e.clearance = c('Track', 'Track'); e.padClearance = max(c('SMD Pad', 'Track'), c('Via', 'Track')); e.edge = c('Board Outline', 'Track'); }
    const o = pick((cfg.Spacing || {})['Other Spacing']); if (o && o.form && o.form.hole2Hole > 0) out.engine.holeToHole = r(o.form.hole2Hole, o.unit);
    for (const k of Object.keys(out.engine)) if (out.engine[k] === undefined) delete out.engine[k];
  } catch (e) { out.error = String(e && e.message || e); }
  return out;
}
// ===== end prelude =====
