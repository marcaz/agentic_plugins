// Create a new project (or open an existing one by uuid), open it in this session,
// and make sure it has one board (schematic + PCB pair). Never invent friendlyName/description.
// args: { friendlyName: string (required unless projectUuid), projectName?: string ([a-zA-Z0-9-], unique),
//         description?: string, fileFormat?: "eprj3"|"eprj2" (offline/half-offline only, default eprj3),
//         projectUuid?: string (open this existing project instead of creating one) }
// Verified on 4.1.128: in online mode passing fileFormat throws, so it is only passed offline.
return guarded(async () => {
  let uuid = A.projectUuid;
  let created = false;
  if (!uuid) {
    if (!A.friendlyName) return fail('PARAM_REQUIRED', 'friendlyName is required (ask the user)');
    if (A.projectName && !/^[a-zA-Z0-9-]+$/.test(A.projectName)) return fail('PARAM_INVALID', 'projectName may contain only a-z, A-Z, 0-9 and -');
    const local = (await eda.sys_Environment.isOfflineMode()) || (await eda.sys_Environment.isHalfOfflineMode());
    uuid = local
      ? await eda.dmt_Project.createProject(A.friendlyName, A.projectName || undefined, undefined, undefined, A.description || undefined, undefined, A.fileFormat || 'eprj3')
      : await eda.dmt_Project.createProject(A.friendlyName, A.projectName || undefined, undefined, undefined, A.description || undefined);
    if (!uuid) return fail('CREATE_FAILED', 'createProject returned undefined (projectName taken or no permission?)');
    created = true;
  }
  const opened = await eda.dmt_Project.openProject(uuid);
  if (!opened) return fail('OPEN_FAILED', 'openProject returned false for ' + uuid, { projectUuid: uuid });
  await projectReady(120000);
  // Online projects get a default board from the server, which can appear a few seconds after
  // openProject. Creating another one here gives two boards both named "Board1", and the Source APIs
  // (which address schematics by name) then fail with "schematic name not unique". So poll first.
  let boards = [];
  for (let i = 0; i < 15; i++) {
    boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
    const schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
    if (boards.length || schs.length) break;
    await sleep(1000);
    await projectReady();
  }
  let boardName = boards.length ? boards[0].name : await eda.dmt_Board.createBoard();
  if (!boardName) return fail('BOARD_FAILED', 'createBoard returned undefined', { projectUuid: uuid });
  await projectReady();
  boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
  const b = boards.find((x) => x.name === boardName) || boards[0];
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  return {
    ok: true,
    created,
    projectUuid: uuid,
    currentProject: info && info.uuid,
    friendlyName: info && info.friendlyName,
    board: b && b.name,
    schematic: b && b.schematic ? { uuid: b.schematic.uuid, name: b.schematic.name, pages: (b.schematic.page || []).map((p) => ({ uuid: p.uuid, name: p.name })) } : null,
    pcb: b && b.pcb ? { uuid: b.pcb.uuid, name: b.pcb.name } : null,
  };
});
