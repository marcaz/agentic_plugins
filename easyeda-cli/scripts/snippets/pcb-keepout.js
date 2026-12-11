// Keep-out regions (default: no tracks) around points or rectangles, on the given copper layers.
// Typical use: the router passes too close to a connector's non-plated locating holes or a
// mounting hole; add a round keep-out there and re-run pcb-route.
// Region names are not stored on 4.1.128, so removal goes by id (removeIds) or by rule set (all:true).
// Keep-outs can make routing worse: prefer pcb-track stubs (see pcb-layout skill) and remove them after.
// args: { zones: [{ xMm, yMm, radiusMm } | { rectMm: [x1, y1, x2, y2] }], originMm?: [0,0],
//         layers?: [1, 2], rules?: ["wires"|"components"|"fills"|"pours"|"vias"] (default ["wires"]),
//         clear?: boolean (only remove, no new zones), removeIds?: [ids from an earlier result],
//         all?: boolean (remove every region with exactly these rules), pcbName?: string }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const RULES = { components: 2, wires: 5, fills: 6, pours: 7 };
  const ruleIds = (A.rules || ['wires']).map((r) => (typeof r === 'number' ? r : RULES[r])).filter((x) => x !== undefined);
  // 4.1.128 does not keep regionName (reads back undefined), so old keep-outs are found by name when
  // available, by the ids passed in `removeIds` (from an earlier result), or with `all: true` (every
  // region whose rules are exactly the requested ones).
  const same = (a, b) => Array.isArray(a) && a.length === b.length && a.every((x) => b.includes(x));
  const old = ((await eda.pcb_PrimitiveRegion.getAll()) || []).filter((p) => {
    const id = p.getState_PrimitiveId();
    let name; try { name = p.getState_RegionName(); } catch (e) { name = undefined; }
    let rt; try { rt = p.getState_RuleType(); } catch (e) { rt = undefined; }
    return (name && /^cli-ko/i.test(name)) || (A.removeIds || []).includes(id) || (A.all && same(rt, ruleIds));
  }).map((p) => p.getState_PrimitiveId());
  if (old.length) await eda.pcb_PrimitiveRegion.delete(old);
  if (A.clear) return { ok: true, removed: old.length };
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const made = [];
  let k = 0;
  for (const z of A.zones || []) {
    k++;
    let src;
    if (z.rectMm) {
      const [x1, y1, x2, y2] = z.rectMm.map(mm2mil);
      src = ['R', ox + Math.min(x1, x2), oy + Math.max(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1), 0, 0];
    } else src = ['CIRCLE', ox + mm2mil(z.xMm), oy + mm2mil(z.yMm), mm2mil(z.radiusMm || 0.8)];
    for (const layer of A.layers || [1, 2]) {
      const poly = eda.pcb_MathPolygon.createPolygon(src);
      const r = await eda.pcb_PrimitiveRegion.create(layer, poly, ruleIds, 'cli-ko' + k + '-L' + layer, 5, false);
      made.push({ zone: k, layer, id: r && r.getState_PrimitiveId() });
    }
  }
  return { ok: made.every((m) => m.id), removed: old.length, regions: made, next: 're-run pcb-route (existing: "remove"), then pcb-pour and pcb-check' };
});
