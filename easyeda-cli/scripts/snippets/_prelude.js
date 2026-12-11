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

// The board's PCB uuid: by name, or the PCB of the first board, or the first PCB.
async function pcbTarget(args) {
  const a = args || A;
  await projectReady();
  const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
  if (!pcbs || !pcbs.length) throw Object.assign(new Error('project has no PCB'), { code: 'PCB_NOT_FOUND' });
  const pcb = a.pcbName ? pcbs.find((x) => x.name === a.pcbName) : pcbs[0];
  if (!pcb) throw Object.assign(new Error('PCB not found: ' + a.pcbName), { code: 'PCB_NOT_FOUND' });
  return pcb;
}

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
// ===== end prelude =====
