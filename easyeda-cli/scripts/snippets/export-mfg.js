// Export manufacturing files into a NEW folder (the file API never overwrites):
// Gerber zip, BOM, pick-and-place, netlist, schematic SVG (zip when several pages), STEP, interactive BOM, PCB info.
// Run only after sch-check and pcb-check pass. outDir must be an absolute path that does not exist yet.
// args: { outDir: "C:/work/board/fab/2026-12-11_1530", name?: "board", pcbName?: string,
//         step?: boolean (default true), ibom?: boolean (default true), schImage?: boolean (default true) }
return guarded(async () => {
  if (!A.outDir || !/^([a-zA-Z]:)?[\\/]/.test(A.outDir)) return fail('PARAM_REQUIRED', 'outDir must be an absolute path');
  const dir = String(A.outDir).replace(/\\/g, '/').replace(/\/?$/, '/');
  if (await eda.sys_FileSystem.existsPathInFileSystem(dir.slice(0, -1))) return fail('EXISTS', 'outDir already exists; export into a new folder: ' + dir);
  const name = A.name || 'board';
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const files = []; const skipped = [];
  async function put(label, fileName, getter) {
    try {
      const f = await getter();
      if (!f) { skipped.push({ label, reason: 'API returned nothing' }); return; }
      const fname = fileName || f.name;
      files.push(Object.assign({ label }, await saveTo(dir, fname, f)));
    } catch (e) { skipped.push({ label, reason: String(e.message || e) }); }
  }
  await put('gerber', name + '_gerber.zip', () => eda.pcb_ManufactureData.getGerberFile(name + '_gerber'));
  await put('bom', name + '_bom.xlsx', () => eda.pcb_ManufactureData.getBomFile(name + '_bom', 'xlsx'));
  await put('pick_and_place', name + '_cpl.xlsx', () => eda.pcb_ManufactureData.getPickAndPlaceFile(name + '_cpl', 'xlsx', 'mm'));
  await put('pcb_info', null, () => eda.pcb_ManufactureData.getPcbInfoFile(name + '_pcb_info'));
  if (A.step !== false) await put('step', name + '.step', () => eda.pcb_ManufactureData.get3DFile(name, 'step', ['Component Model'], 'Outfit', true));
  if (A.ibom !== false) await put('ibom', name + '_ibom.html', () => eda.pcb_ManufactureData.getInteractiveBomFile(name + '_ibom'));
  // Schematic outputs need a schematic page active.
  const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
  if (schs.length && schs[0].page && schs[0].page.length) {
    await openDoc(schs[0].page[0].uuid);
    await put('netlist', name + '_netlist.net', () => eda.sch_ManufactureData.getNetlistFile(name + '_netlist', 'Protel2'));
    if (A.schImage !== false) await put('schematic_svg', null, () => eda.sch_ManufactureData.getSvgFile(name + '_schematic_svg'));
  }
  const required = ['gerber', 'bom', 'pick_and_place'];
  const missing = required.filter((r) => !files.some((f) => f.label === r));
  // Gerber/BOM/CPL return File objects; the name may lack an extension, so list what landed.
  let listing = null;
  try { listing = await eda.sys_FileSystem.listFilesOfFileSystem(dir); } catch (e) { listing = String(e.message || e); }
  return {
    ok: missing.length === 0, outDir: dir, files, skipped, listing,
    error: missing.length ? { code: 'EXPORT_INCOMPLETE', message: 'missing: ' + missing.join(', ') } : undefined,
  };
});
