// Give the schematic one page per functional block, in order, and put a title text on each.
// Tries to rename pages to the block names. On 4.1.128 in ONLINE mode the rename API sometimes
// returns false (pages then keep their P1..Pn names) and sometimes works: the result's `pageMap`
// maps block -> actual page name either way.
// Use the actual page name (pageMap value) as `pageName` in every later snippet. Never deletes pages.
// args: { pages: ["Power", "MCU", "Connectors"], schematicName?: string, titles?: boolean (default true),
//         titleX?: number (default 30), titleY?: number (default 790) }
return guarded(async () => {
  if (!Array.isArray(A.pages) || !A.pages.length) return fail('PARAM_REQUIRED', 'pages: non-empty array of block names');
  const p = await currentProject();
  await projectReady();
  const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
  const sch = A.schematicName ? schs.find((s) => s.name === A.schematicName) : schs[0];
  if (!sch) return fail('SCHEMATIC_NOT_FOUND', 'no schematic ' + (A.schematicName || ''));
  if (schs.filter((s) => s.name === sch.name).length > 1) return fail('SCHEMATIC_NAME_DUPLICATE', 'two schematics are named ' + sch.name + '; Source APIs address schematics by name');
  let pages = ((await eda.dmt_Schematic.getSchematicInfo(sch.uuid)) || sch).page || [];
  // Make sure there are enough pages.
  while (pages.length < A.pages.length) {
    const uuid = await eda.dmt_Schematic.createSchematicPage(sch.uuid);
    if (!uuid) return fail('PAGE_CREATE_FAILED', 'createSchematicPage failed');
    await projectReady();
    pages = ((await eda.dmt_Schematic.getSchematicInfo(sch.uuid)) || {}).page || [];
  }
  const pageMap = {};
  const pageUuid = {};
  const renameFailed = [];
  for (let i = 0; i < A.pages.length; i++) {
    const want = A.pages[i];
    const existing = pages.find((x) => String(x.name).toLowerCase() === want.toLowerCase());
    if (existing) { pageMap[want] = existing.name; pageUuid[want] = existing.uuid; continue; }
    const used = Object.values(pageMap).map((x) => String(x).toLowerCase());
    const target = pages.find((x) => !used.includes(String(x.name).toLowerCase()) && !A.pages.some((w) => w.toLowerCase() === String(x.name).toLowerCase()));
    if (!target) return fail('PAGE_MAP_FAILED', 'no free page for ' + want, { pageMap });
    const ok = await eda.dmt_Schematic.modifySchematicPageName(target.uuid, want);
    if (ok) {
      // The project tree shows the new name about 2 s later and waitForReady does not wait for it.
      // Choosing the next page from the old names would rename this page again.
      let seen = false;
      for (const t0 = Date.now(); Date.now() - t0 < 10000 && !seen;) {
        pages = ((await eda.dmt_Schematic.getSchematicInfo(sch.uuid)) || {}).page || [];
        seen = pages.some((x) => x.uuid === target.uuid && x.name === want);
        if (!seen) await sleep(250);
      }
      if (!seen) return fail('RENAME_NOT_VISIBLE', 'page ' + target.name + ' was renamed to ' + want + ' but the project tree still shows the old name after 10 s', { pageMap });
      pageMap[want] = want;
    } else { renameFailed.push(want); pageMap[want] = target.name; }
    pageUuid[want] = target.uuid;
  }
  const titles = [];
  if (A.titles !== false) {
    // Canvas text on the opened page: text written with sch_SourcePrimitiveText.add is lost when an
    // online project is reopened (verified on 4.1.128). A title that is already there is not added again.
    const tx = A.titleX || 30; const ty = A.titleY || 790;
    for (const want of A.pages) {
      const text = want.toUpperCase();
      try {
        await openDoc(pageUuid[want]);
        await schConsistent();
        const has = (await eda.sch_PrimitiveText.getAll()).some((q) => q.getState_Content() === text && q.getState_X() === tx && q.getState_Y() === ty);
        if (has) { titles.push({ page: pageMap[want], ok: true, existing: true }); continue; }
        const r = await eda.sch_PrimitiveText.create(tx, ty, text, 0);
        titles.push({ page: pageMap[want], ok: !!(r && r.getState_PrimitiveId()) });
      } catch (e) { titles.push({ page: pageMap[want], ok: false, error: String(e.message || e) }); }
    }
  }
  const out = { ok: true, schematic: sch.name, pageMap, titles };
  if (titles.some((x) => !x.ok)) out.warning = 'a page title could not be written (see titles)';
  if (renameFailed.length) out.warning = (out.warning ? out.warning + '; ' : '') + 'rename not supported here (online mode?): use the pageMap values as pageName. Not renamed: ' + renameFailed.join(', ');
  return out;
});
