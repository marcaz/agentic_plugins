// Place parts on one schematic page (Source API, batch of at most 25). Returns each part's
// primitiveId and its pins' absolute connection points (from SCH_SourcePin.getGeometry).
// Coordinates: schematic units of 10 mil, origin bottom-left, Y up. A4 page is about 1170 x 825.
// x/y is the symbol anchor, not the body centre: use lib-find --symbolGeometry to see the body box.
// args: { pageName?: string, schematicName?: string,
//         parts: [{ lcsc?: "C6186" | libraryUuid+name, designator: "U1", x, y, rotation?: 0|90|180|270,
//                   mirror?: bool, subPartName?: string, properties?: { Value: "10k" } }] }
return guarded(async () => {
  const parts = A.parts || [];
  if (!parts.length) return fail('PARAM_REQUIRED', 'parts: non-empty array');
  if (parts.length > 25) return fail('PARAM_INVALID', 'at most 25 parts per call; split into batches');
  const t = await pageTarget(A);
  const id = { projectId: t.projectId, schematicName: t.schematicName, pageName: t.pageName };
  const cache = {};
  const placed = [];
  const failed = [];
  for (const p of parts) {
    try {
      let libraryUuid = p.libraryUuid;
      let name = p.name;
      if (p.lcsc) {
        if (!cache[p.lcsc]) {
          const r = await eda.lib_Device.getByLcscIds(p.lcsc);
          const d = Array.isArray(r) ? r[0] : r;
          if (!d || !d.uuid) throw Object.assign(new Error('LCSC part not found: ' + p.lcsc), { code: 'DEVICE_NOT_FOUND' });
          cache[p.lcsc] = d;
        }
        libraryUuid = cache[p.lcsc].libraryUuid;
        name = cache[p.lcsc].name;
      }
      if (!libraryUuid || !name) throw Object.assign(new Error('need lcsc or libraryUuid+name'), { code: 'PARAM_REQUIRED' });
      const opts = Object.assign({}, id, { libraryUuid, name, x: p.x, y: p.y });
      for (const k of ['designator', 'rotation', 'mirror', 'subPartName', 'properties']) if (p[k] !== undefined) opts[k] = p[k];
      const v = src(await eda.sch_SourcePrimitiveComponent.add(opts), 'add ' + (p.designator || name));
      const primitiveId = v.primitiveId || v.id || v;
      const pins = src(await eda.sch_SourcePin.getGeometry(Object.assign({}, id, { primitiveId })), 'getGeometry');
      placed.push({
        designator: v.designator || p.designator, primitiveId, lcsc: p.lcsc, name,
        body: pins[0] && pins[0].bodyBBox,
        pins: pins.map((q) => ({ pinId: q.pinId, n: q.pinNumber, name: q.pinName, x: q.x, y: q.y, side: q.side })),
      });
    } catch (e) {
      failed.push({ designator: p.designator, lcsc: p.lcsc, code: e.code || 'EXCEPTION', message: String(e.message || e) });
    }
  }
  return { ok: failed.length === 0, page: t.pageName, placed, failed, error: failed.length ? { code: 'PARTIAL', message: failed.length + ' of ' + parts.length + ' parts failed' } : undefined };
});
