// Read-only. Resolve parts from the library: exact by LCSC C-number, fuzzy by keyword.
// Returns what sch-place needs (libraryUuid + name) plus symbol/footprint ids and key attributes.
// args: { lcsc?: ["C6186", ...], queries?: [{ wd: "10k 0402", limit?: 1-10 }], symbolGeometry?: boolean }
return guarded(async () => {
  const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
  const pick = (d) => {
    const attrs = d.attributes || d.otherProperty || d.property || {};
    return {
      uuid: d.uuid,
      libraryUuid: d.libraryUuid || sysLib,
      name: d.name || d.title,
      title: d.displayTitle || d.title || d.name,
      description: d.description,
      lcsc: attrs['Supplier Part'] || attrs.supplierId || d.supplierId,
      manufacturerPart: attrs['Manufacturer Part'] || d.manufacturerId,
      package: attrs['Supplier Footprint'] || attrs.Package || attrs.package,
      value: attrs.Value,
      jlcClass: attrs['JLCPCB Part Class'] || attrs['Library Type'],
      symbol: d.symbol ? { uuid: d.symbol.uuid, libraryUuid: d.symbol.libraryUuid || sysLib, name: d.symbol.name || d.symbol.displayTitle } : null,
      footprint: d.footprint ? { uuid: d.footprint.uuid, libraryUuid: d.footprint.libraryUuid || sysLib, name: d.footprint.name || d.footprint.displayTitle } : null,
    };
  };
  const out = { ok: true, systemLibraryUuid: sysLib, lcsc: {}, queries: [], missing: [] };
  for (const id of A.lcsc || []) {
    let r;
    try { r = await eda.lib_Device.getByLcscIds(id); } catch (e) { out.lcsc[id] = { error: String(e.message || e) }; out.missing.push(id); continue; }
    const d = Array.isArray(r) ? r[0] : r;
    if (!d || !d.uuid) { out.lcsc[id] = null; out.missing.push(id); continue; }
    out.lcsc[id] = pick(d);
  }
  if (A.queries && A.queries.length) {
    const groups = await eda.lib_Device.batchSearchDevices({ queries: A.queries.map((q) => (typeof q === 'string' ? { wd: q, limit: 3 } : q)) });
    for (const g of groups || []) out.queries.push({ wd: g.wd, total: g.total, devices: (g.devices || []).map(pick) });
  }
  if (A.symbolGeometry) {
    for (const k of Object.keys(out.lcsc)) {
      const p = out.lcsc[k];
      if (p && p.symbol && p.symbol.uuid) {
        try {
          const g = await eda.lib_Symbol.getGeometry(p.symbol.uuid, p.symbol.libraryUuid);
          if (g) p.symbolGeometry = { bodyBBox: g.bodyBBox, pins: (g.pins || []).map((x) => ({ n: x.pinNumber, name: x.pinName, x: x.x, y: x.y, side: x.side })) };
        } catch (e) { p.symbolGeometryError = String(e.message || e); }
      }
    }
  }
  if (out.missing.length) out.warning = 'not found: ' + out.missing.join(', ');
  return out;
});
