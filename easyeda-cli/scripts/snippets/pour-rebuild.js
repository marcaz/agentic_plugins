// WRITES: rebuilds all copper pours of a board. Separate from apply-ops, because it can take long on large boards.
// args: { uuid: string }
return guarded(async () => {
  if (!(await isActive(A.uuid))) return fail('WRONG_DOCUMENT', 'the active document is not that board');
  const p = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  return { ok: true, pours: Array.isArray(p) ? p.length : p };
});
