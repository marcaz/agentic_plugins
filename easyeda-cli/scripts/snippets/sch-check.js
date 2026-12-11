// Schematic gate: canvas barrier, DRC (verbose), component overlaps per page, isolated parts, net summary.
// ok is true only when there is no fatalError/error and no overlap. Warnings are listed, not fatal,
// unless strictWarnings is set. Intentionally unconnected pins must be marked No-Connect, not ignored.
// args: { schematicName?: string, strictWarnings?: boolean, maxItems?: number (default 60) }
return guarded(async () => {
  await currentProject();
  await projectReady();
  const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
  const sch = A.schematicName ? schs.find((s) => s.name === A.schematicName) : schs[0];
  if (!sch) return fail('SCHEMATIC_NOT_FOUND', 'no schematic');
  const max = A.maxItems || 60;
  const overlaps = [];
  const unchecked = [];
  for (const pg of sch.page || []) {
    await openDoc(pg.uuid);
    await schConsistent();
    const r = await eda.sch_Document.checkComponentOverlaps();
    for (const o of (r && r.overlaps) || []) overlaps.push(Object.assign({ page: pg.name }, o));
    for (const u of (r && r.uncheckedComponents) || []) unchecked.push(Object.assign({ page: pg.name }, u));
  }
  // DRC runs on the whole schematic from the active page.
  const drc = (await eda.sch_Drc.check(true, false, true)) || [];
  const by = { fatalError: [], error: [], warn: [] };
  for (const d of drc) (by[d.type] || by.error).push(d);
  const brief = (d) => ({ type: d.type, rule: d.rule, net: d.net, primitives: (d.primitives || []).slice(0, 6).map((p) => p.designator || p.name || p.primitiveId || p) });
  // Net summary from the netlist.
  let nets = null;
  let isolated = [];
  try {
    const nl = JSON.parse(await eda.sch_Netlist.getNetlist('JLCEDA'));
    const comps = nl.components || {};
    const netMap = {};
    for (const c of Object.values(comps)) {
      const des = c.props && c.props.Designator;
      const pins = Object.values(c.pinInfoMap || {});
      if (des && pins.length && pins.every((p) => !p.net)) isolated.push(des);
      for (const p of pins) if (p.net) (netMap[p.net] = netMap[p.net] || []).push(des + '.' + p.number);
    }
    nets = { count: Object.keys(netMap).length, singlePin: Object.entries(netMap).filter(([, v]) => v.length === 1).map(([k, v]) => k + ' (' + v[0] + ')') };
  } catch (e) { nets = { error: 'netlist unavailable: ' + String(e.message || e) }; }
  const errors = by.fatalError.length + by.error.length;
  const pass = errors === 0 && overlaps.length === 0 && isolated.length === 0 && (!A.strictWarnings || by.warn.length === 0);
  return {
    ok: pass,
    counts: { fatalError: by.fatalError.length, error: by.error.length, warn: by.warn.length, overlaps: overlaps.length, isolated: isolated.length },
    errors: by.fatalError.concat(by.error).slice(0, max).map(brief),
    warnings: by.warn.slice(0, max).map(brief),
    overlaps: overlaps.slice(0, max),
    uncheckedForOverlap: unchecked.slice(0, max),
    isolated,
    nets,
    error: pass ? undefined : { code: 'SCH_CHECK_FAILED', message: errors + ' DRC errors, ' + overlaps.length + ' overlaps, ' + isolated.length + ' isolated parts' + (A.strictWarnings ? ', ' + by.warn.length + ' warnings' : '') },
  };
});
