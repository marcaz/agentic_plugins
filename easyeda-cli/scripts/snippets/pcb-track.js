// Manual copper: fan-out stubs from pads, explicit tracks, vias. Use before pcb-route with
// existing:"keep" when the autorouter leaves fine-pitch pads (USB-C, QFN) in a bad direction.
// The net is taken from the pad for stubs. Coordinates in mm relative to originMm (board lower-left).
// Ops:
//   { op: "stub", pad: "J1.A4B9", dir: "up"|"down"|"left"|"right", lengthMm: 1.5, widthMil?: 12, layer?: 1, via?: bool }
//   { op: "track", net: "VBUS", pointsMm: [[x,y],[x,y],...], widthMil?: 10, layer?: 1 }
//   { op: "via", net: "GND", xMm, yMm, holeMil?: 12, diameterMil?: 24 }
//   { op: "delete", ids: ["c8cb5241226e8ec1"] }  delete tracks/vias by id (obj1/obj2 from pcb-check)
//   { op: "clear", net: "VBUS" }   delete all copper tracks and vias of a net ("*" = every net) to start over
// args: { ops: [...], originMm?: [0,0], pcbName?: string }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const comps = await eda.pcb_PrimitiveComponent.getAll();
  const byDes = {};
  for (const c of comps) byDes[c.getState_Designator()] = c;
  async function pad(ref) {
    const i = ref.lastIndexOf('.');
    const c = byDes[ref.slice(0, i)];
    if (!c) throw Object.assign(new Error('no component ' + ref.slice(0, i)), { code: 'NOT_FOUND' });
    const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())) || [];
    const p = pins.find((x) => String(x.getState_PadNumber()) === ref.slice(i + 1));
    if (!p) throw Object.assign(new Error('no pad ' + ref + ' (pads: ' + pins.map((x) => x.getState_PadNumber()).join(', ') + ')'), { code: 'PIN_NOT_FOUND' });
    return { x: p.getState_X(), y: p.getState_Y(), net: p.getState_Net() };
  }
  const D = { up: [0, 1], down: [0, -1], left: [-1, 0], right: [1, 0] };
  const results = []; let failures = 0;
  for (let k = 0; k < (A.ops || []).length; k++) {
    const o = A.ops[k];
    try {
      if (o.op === 'stub') {
        const p = await pad(o.pad);
        const d = D[o.dir]; if (!d) throw Object.assign(new Error('dir must be up/down/left/right'), { code: 'PARAM_INVALID' });
        const L = mm2mil(o.lengthMm || 1.5);
        const ex = p.x + d[0] * L; const ey = p.y + d[1] * L;
        const line = await eda.pcb_PrimitiveLine.create(p.net, o.layer || 1, p.x, p.y, ex, ey, o.widthMil || 12, false);
        let via = null;
        if (o.via) via = await eda.pcb_PrimitiveVia.create(p.net, ex, ey, o.holeMil || 12, o.diameterMil || 24);
        results.push({ i: k, op: 'stub', pad: o.pad, net: p.net, endMm: [mil2mm(ex - ox), mil2mm(ey - oy)], id: line && line.getState_PrimitiveId(), via: via && via.getState_PrimitiveId() });
      } else if (o.op === 'track') {
        const pts = o.pointsMm || [];
        const ids = [];
        for (let j = 0; j + 1 < pts.length; j++) {
          const l = await eda.pcb_PrimitiveLine.create(o.net, o.layer || 1, ox + mm2mil(pts[j][0]), oy + mm2mil(pts[j][1]), ox + mm2mil(pts[j + 1][0]), oy + mm2mil(pts[j + 1][1]), o.widthMil || 10, false);
          ids.push(l && l.getState_PrimitiveId());
        }
        results.push({ i: k, op: 'track', net: o.net, segments: ids.length });
      } else if (o.op === 'via') {
        const v = await eda.pcb_PrimitiveVia.create(o.net, ox + mm2mil(o.xMm), oy + mm2mil(o.yMm), o.holeMil || 12, o.diameterMil || 24);
        results.push({ i: k, op: 'via', id: v && v.getState_PrimitiveId() });
      } else if (o.op === 'clear') {
        // getAllPrimitivesByNet returns objects without getters on 4.1.128, so filter getAll() by net.
        const all = o.net === '*';
        const lines = ((await eda.pcb_PrimitiveLine.getAll()) || []).filter((p) => all ? !!p.getState_Net() || [1, 2].includes(p.getState_Layer()) : p.getState_Net() === o.net).filter((p) => [1, 2].includes(p.getState_Layer()) || p.getState_Layer() >= 15 && p.getState_Layer() <= 44).map((p) => p.getState_PrimitiveId());
        const vias = ((await eda.pcb_PrimitiveVia.getAll()) || []).filter((p) => all || p.getState_Net() === o.net).map((p) => p.getState_PrimitiveId());
        if (lines.length) await eda.pcb_PrimitiveLine.delete(lines);
        if (vias.length) await eda.pcb_PrimitiveVia.delete(vias);
        results.push({ i: k, op: 'clear', net: o.net, lines: lines.length, vias: vias.length });
      } else if (o.op === 'delete') {
        // Delete tracks/vias by primitive id (e.g. obj1/obj2 of a DRC violation from pcb-check).
        const ids = o.ids || [];
        const vias = ((await eda.pcb_PrimitiveVia.getAll()) || []).map((p) => p.getState_PrimitiveId()).filter((id) => ids.includes(id));
        const lines = ((await eda.pcb_PrimitiveLine.getAll()) || []).map((p) => p.getState_PrimitiveId()).filter((id) => ids.includes(id));
        if (vias.length) await eda.pcb_PrimitiveVia.delete(vias);
        if (lines.length) await eda.pcb_PrimitiveLine.delete(lines);
        const missing = ids.filter((id) => !vias.includes(id) && !lines.includes(id));
        results.push({ i: k, op: 'delete', vias: vias.length, lines: lines.length, notFound: missing });
      } else throw Object.assign(new Error('unknown op ' + o.op), { code: 'PARAM_INVALID' });
    } catch (e) { failures++; results.push({ i: k, op: o.op, failed: true, code: e.code || 'EXCEPTION', message: String(e.message || e) }); }
  }
  return { ok: failures === 0, results, error: failures ? { code: 'PARTIAL', message: failures + ' ops failed' } : undefined };
});
