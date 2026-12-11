// Open the board's PCB, set the copper layer count, and import the schematic (non-interactive, force).
// Then read back every component (designator, footprint, position, size in mm) and the net count.
// Run only after sch-check passes. Re-running imports changes again (safe; parts already placed stay).
// args: { pcbName?: string, layers?: 2|4|6 (default 2), force?: boolean (default true) }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const layers = A.layers || 2;
  const cur = (await eda.pcb_Layer.getAllLayers()).filter((l) => l.type === 'SIGNAL').length;
  if (cur !== layers) {
    if (!(await eda.pcb_Layer.setTheNumberOfCopperLayers(layers))) return fail('LAYERS_FAILED', 'setTheNumberOfCopperLayers(' + layers + ') failed');
  }
  const imported = await eda.pcb_Document.importChanges(undefined, A.force !== false);
  if (!imported) return fail('IMPORT_FAILED', 'importChanges returned false (is the PCB in the same board as the schematic?)');
  // Read back; the import can take a moment to show up.
  let comps = [];
  for (let i = 0; i < 10; i++) { comps = await eda.pcb_PrimitiveComponent.getAll(); if (comps.length) break; await sleep(1000); }
  const out = [];
  for (const c of comps) {
    const info = compInfo(c);
    try {
      const bb = await eda.pcb_Primitive.getPrimitivesBBox([info.primitiveId]);
      info.sizeMm = bb ? [mil2mm(bb.maxX - bb.minX), mil2mm(bb.maxY - bb.minY)] : null;
    } catch (e) { info.sizeMm = null; }
    info.xMm = mil2mm(info.x); info.yMm = mil2mm(info.y);
    out.push(info);
  }
  let nets = null;
  try { nets = (await eda.pcb_Net.getAllNetsName()).length; } catch (e) { nets = null; }
  return { ok: out.length > 0, pcb: pcb.name, layers, components: out, nets, error: out.length ? undefined : { code: 'NO_COMPONENTS', message: 'no components on the PCB after import' } };
});
