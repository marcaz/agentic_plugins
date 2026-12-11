// Read-only. Absolute pin connection points of placed parts (never compute these yourself).
// args: { pageName?: string, schematicName?: string, designators?: ["U1","R1"] (default: all parts on page) }
return guarded(async () => {
  const t = await pageTarget(A);
  const id = { projectId: t.projectId, schematicName: t.schematicName, pageName: t.pageName };
  let list = A.designators;
  const out = { ok: true, page: t.pageName, parts: [], missing: [] };
  if (!list) {
    // Canvas read of the page's components: needs the page open.
    await openDoc(t.pageUuid);
    await schConsistent();
    const comps = await eda.sch_PrimitiveComponent.getAll('part');
    list = comps.map((c) => c.getState_Designator()).filter(Boolean);
  }
  for (const d of list) {
    const r = await eda.sch_SourcePrimitiveComponent.get(Object.assign({}, id, { designator: d }));
    if (!r || r.ok !== true) { out.missing.push({ designator: d, error: r && r.error }); continue; }
    const c = r.value;
    const pins = src(await eda.sch_SourcePin.getGeometry(Object.assign({}, id, { primitiveId: c.primitiveId })), 'getGeometry ' + d);
    out.parts.push({
      designator: d, primitiveId: c.primitiveId, x: c.x, y: c.y, rotation: c.rotation,
      body: pins[0] && pins[0].bodyBBox,
      pins: pins.map((q) => ({ pinId: q.pinId, n: q.pinNumber, name: q.pinName, x: q.x, y: q.y, side: q.side, noConnect: q.noConnect })),
    });
  }
  if (out.missing.length) { out.ok = false; out.error = { code: 'PRIMITIVE_NOT_FOUND', message: 'missing: ' + out.missing.map((m) => m.designator).join(', ') }; }
  return out;
});
