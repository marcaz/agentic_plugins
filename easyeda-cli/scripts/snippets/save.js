// Save every schematic page and the PCB, then wait for the disk flush where applicable.
// Note: save() returning true only means the save chain reported no error (see editor docs).
// args: { pcbName?: string }
return guarded(async () => {
  const p = await currentProject();
  await projectReady();
  const out = { ok: true, saved: [] };
  for (const s of await eda.dmt_Schematic.getAllSchematicsInfo()) {
    for (const pg of s.page || []) {
      await openDoc(pg.uuid);
      out.saved.push({ doc: s.name + '/' + pg.name, ok: await eda.sch_Document.save() });
    }
  }
  for (const pcb of await eda.dmt_Pcb.getAllPcbsInfo()) {
    if (A.pcbName && pcb.name !== A.pcbName) continue;
    await openDoc(pcb.uuid);
    out.saved.push({ doc: pcb.name, ok: await eda.pcb_Document.save() });
  }
  try { out.persist = await persistReady(p.uuid, 60000); } catch (e) { out.persist = { error: String(e.message || e) }; }
  out.ok = out.saved.every((x) => x.ok) && !(out.persist && out.persist.error);
  if (!out.ok) out.error = { code: 'SAVE_FAILED', message: 'a document did not save or the flush failed' };
  return out;
});
