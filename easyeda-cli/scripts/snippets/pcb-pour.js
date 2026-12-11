// Copper pour (default: GND on top and bottom) covering the board outline inset by insetMm,
// then rebuild all pours. Replaces earlier pours made by this snippet (name prefix "cli-").
// args: { net?: "GND", layers?: [1, 2], insetMm?: 0.3, widthMm, heightMm, originMm?: [0,0],
//         cornerMm?: 1.5, pcbName?: string }
return guarded(async () => {
  if (!(A.widthMm > 0) || !(A.heightMm > 0)) return fail('PARAM_REQUIRED', 'widthMm and heightMm of the board are required');
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const net = A.net || 'GND';
  const nets = await eda.pcb_Net.getAllNetsName();
  if (!nets.includes(net)) return fail('NET_NOT_FOUND', 'net ' + net + ' is not on this PCB (have: ' + nets.join(', ') + ')');
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const inset = mm2mil(A.insetMm === undefined ? 0.3 : A.insetMm);
  const w = mm2mil(A.widthMm) - 2 * inset; const h = mm2mil(A.heightMm) - 2 * inset;
  const r = Math.max(0, mm2mil(A.cornerMm === undefined ? 1.5 : A.cornerMm) - inset);
  const old = ((await eda.pcb_PrimitivePour.getAll()) || []).filter((p) => { try { return /^cli-/i.test(p.getState_PourName()); } catch (e) { return false; } }).map((p) => p.getState_PrimitiveId());
  if (old.length) await eda.pcb_PrimitivePour.delete(old);
  const made = [];
  for (const layer of A.layers || [1, 2]) {
    const poly = eda.pcb_MathPolygon.createPolygon(['R', ox + inset, oy + inset + h, w, h, 0, r]);
    const pour = await eda.pcb_PrimitivePour.create(net, layer, poly, 'solid', false, 'cli-' + net + '-L' + layer, layer, 10, false);
    made.push({ layer, id: pour && pour.getState_PrimitiveId(), name: pour && pour.getState_PourName() });
  }
  const poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  return { ok: made.every((m) => m.id), net, replaced: old.length, pours: made, pouredRegions: (poured || []).length };
});
