// Move / rotate / mirror / re-designate placed parts on one page, repair or remove parts.
// Verified on 4.1.128: SCH_SourcePrimitiveComponent.update breaks the part's device/footprint
// binding (DRC then reports MISSDEVICE + MISSFOOTPRINT). This snippet therefore uses the canvas
// API sch_PrimitiveComponent.modify, which keeps the binding. Attached wires are NOT moved:
// update before wiring, or redraw them.
// Per part:
//   { designator: "D1", x?, y?, rotation?: 0|90|180|270, mirror?: bool, newDesignator?: "D2" }
//   { designator: "C4", repair: true }   re-bind the part to its own LCSC device (fixes MISSDEVICE/MISSFOOTPRINT)
//   { designator: "C9", remove: true }   delete the part (its Unique ID is lost: do this before the PCB exists)
// args: { pageName?: string, schematicName?: string, parts: [...] }
return guarded(async () => {
  const t = await pageTarget(A);
  const id = { projectId: t.projectId, schematicName: t.schematicName, pageName: t.pageName };
  let opened = false;
  const done = []; const failed = [];
  for (const p of A.parts || []) {
    try {
      const c = src(await eda.sch_SourcePrimitiveComponent.get(Object.assign({}, id, { designator: p.designator })), 'get ' + p.designator);
      let primitiveId = c.primitiveId;
      if (p.remove) {
        src(await eda.sch_SourcePrimitiveComponent.remove(Object.assign({}, id, { primitiveId })), 'remove ' + p.designator);
        done.push({ designator: p.designator, removed: true });
        continue;
      }
      if (p.repair) {
        const lcsc = c.properties && c.properties['Supplier Part'];
        if (!lcsc) throw Object.assign(new Error('no Supplier Part on ' + p.designator + '; pass libraryUuid+name via sch-place instead'), { code: 'NO_LCSC' });
        const r = await eda.lib_Device.getByLcscIds(lcsc);
        const d = Array.isArray(r) ? r[0] : r;
        if (!d) throw Object.assign(new Error('LCSC part not found: ' + lcsc), { code: 'DEVICE_NOT_FOUND' });
        const v = src(await eda.sch_SourcePrimitiveComponent.replace(Object.assign({}, id, { primitiveId, libraryUuid: d.libraryUuid, name: d.name })), 'replace ' + p.designator);
        primitiveId = v.primitiveId || primitiveId;
      }
      const mod = {};
      for (const k of ['x', 'y', 'rotation', 'mirror']) if (p[k] !== undefined) mod[k] = p[k];
      if (p.newDesignator) mod.designator = p.newDesignator;
      if (Object.keys(mod).length) {
        if (!opened) { await openDoc(t.pageUuid); opened = true; }
        const r = await eda.sch_PrimitiveComponent.modify(primitiveId, mod);
        if (!r) throw Object.assign(new Error('modify returned nothing for ' + p.designator), { code: 'MODIFY_FAILED' });
      }
      if (opened) await schConsistent();
      const pins = src(await eda.sch_SourcePin.getGeometry(Object.assign({}, id, { primitiveId })), 'getGeometry');
      done.push({ designator: p.newDesignator || p.designator, primitiveId, repaired: !!p.repair, body: pins[0] && pins[0].bodyBBox, pins: pins.map((q) => ({ n: q.pinNumber, name: q.pinName, x: q.x, y: q.y, side: q.side })) });
    } catch (e) { failed.push({ designator: p.designator, code: e.code || 'EXCEPTION', message: String(e.message || e) }); }
  }
  return { ok: failed.length === 0, page: t.pageName, updated: done, failed, error: failed.length ? { code: 'PARTIAL', message: failed.length + ' updates failed' } : undefined };
});
