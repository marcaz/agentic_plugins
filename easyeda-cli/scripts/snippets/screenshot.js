// Save a PNG of a document's canvas (schematic page or PCB), zoomed to fit, for review/report.
// args: { target: "pcb" | "page", pageName?: string, schematicName?: string, pcbName?: string,
//         file: absolute path ending in .png (must not exist) }
return guarded(async () => {
  if (!A.file || !/\.png$/i.test(A.file)) return fail('PARAM_REQUIRED', 'file: absolute .png path');
  let tab;
  if (A.target === 'pcb') {
    const pcb = await pcbTarget(A);
    tab = await openDoc(pcb.uuid);
    await eda.pcb_Document.zoomToBoardOutline();
  } else {
    const t = await pageTarget(A);
    tab = await openDoc(t.pageUuid);
    await eda.dmt_EditorControl.zoomToAllPrimitives(tab);
  }
  await sleep(800); // let the canvas repaint after zoom (rendering has no readiness barrier)
  const img = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab);
  if (!img) return fail('NO_IMAGE', 'getCurrentRenderedAreaImage returned nothing');
  const f = String(A.file).replace(/\\/g, '/');
  const i = f.lastIndexOf('/');
  const saved = await saveTo(f.slice(0, i), f.slice(i + 1), img);
  return { ok: true, file: saved.path, size: saved.size, type: img.type };
});
