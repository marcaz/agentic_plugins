// Read-only. Editor version, run mode, current project and its documents.
// args: none
return guarded(async () => {
  const env = eda.sys_Environment;
  const out = {
    ok: true,
    version: await env.getEditorCurrentVersion(),
    mode: (await env.isOfflineMode()) ? 'offline' : (await env.isHalfOfflineMode()) ? 'half_offline' : (await env.isOnlineMode()) ? 'online' : 'unknown',
    edition: (await env.isEasyEDAProEdition()) ? 'EasyEDA Pro' : (await env.isJLCEDAProEdition()) ? 'JLCEDA Pro' : 'other',
  };
  try { out.projectsPaths = await eda.sys_FileSystem.getProjectsPaths(); } catch (e) { out.projectsPaths = 'unavailable: ' + e.message; }
  const p = await eda.dmt_Project.getCurrentProjectInfo();
  if (!p) { out.project = null; return out; }
  await eda.dmt_Project.waitForReady();
  out.project = { uuid: p.uuid, friendlyName: p.friendlyName, name: p.name, description: p.description };
  out.schematics = (await eda.dmt_Schematic.getAllSchematicsInfo()).map((s) => ({ uuid: s.uuid, name: s.name, board: s.parentBoardName, pages: (s.page || []).map((pg) => ({ uuid: pg.uuid, name: pg.name })) }));
  out.pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()).map((x) => ({ uuid: x.uuid, name: x.name, board: x.parentBoardName }));
  out.boards = (await eda.dmt_Board.getAllBoardsInfo()).map((b) => ({ name: b.name, schematic: b.schematic && b.schematic.name, pcb: b.pcb && b.pcb.name }));
  return out;
});
