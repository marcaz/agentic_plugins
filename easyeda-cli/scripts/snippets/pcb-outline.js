// Draw the board outline as a rounded rectangle with its lower-left corner at (originMm) and,
// optionally, non-plated mounting holes inset from the corners. Replaces any existing outline.
// Board coordinates: mil internally, Y up; this snippet takes millimetres.
// Choose whole-millimetre sizes (5 mm steps where reasonable) and a 1-2 mm corner radius.
// args: { widthMm, heightMm, cornerMm?: 1.5, originMm?: [0, 0], lineWidthMil?: 10,
//         holes?: { diameterMm: 3.2, insetMm: 3.5 } | [{ xMm, yMm, diameterMm }] , pcbName?: string }
return guarded(async () => {
  if (!(A.widthMm > 0) || !(A.heightMm > 0)) return fail('PARAM_REQUIRED', 'widthMm and heightMm (> 0) are required');
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const [ox, oy] = (A.originMm || [0, 0]).map(mm2mil);
  const w = mm2mil(A.widthMm); const h = mm2mil(A.heightMm);
  const r = mm2mil(A.cornerMm === undefined ? 1.5 : A.cornerMm);
  // Remove the old outline (polylines on BOARD_OUTLINE = 11).
  const old = (await eda.pcb_PrimitivePolyline.getAll()) || [];
  const oldOutline = old.filter((p) => { try { return p.getState_Layer() === 11; } catch (e) { return false; } }).map((p) => p.getState_PrimitiveId());
  if (oldOutline.length) await eda.pcb_PrimitivePolyline.delete(oldOutline);
  // 'R' rectangle: (x, y) is the TOP-left corner, the rectangle extends down to y - height.
  const poly = eda.pcb_MathPolygon.createPolygon(['R', ox, oy + h, w, h, 0, r]);
  if (!poly) return fail('POLYGON_INVALID', 'createPolygon rejected the outline');
  const line = await eda.pcb_PrimitivePolyline.create('', 11, poly, A.lineWidthMil || 10, false);
  if (!line) return fail('OUTLINE_FAILED', 'polyline create returned nothing');
  const holes = [];
  let holeSpecs = [];
  if (Array.isArray(A.holes)) holeSpecs = A.holes;
  else if (A.holes) {
    const d = A.holes.diameterMm || 3.2; const i = A.holes.insetMm || 3.5;
    holeSpecs = [[i, i], [A.widthMm - i, i], [i, A.heightMm - i], [A.widthMm - i, A.heightMm - i]].map(([x, y]) => ({ xMm: x, yMm: y, diameterMm: d }));
  }
  // Remove earlier holes made by this snippet (pads numbered MH*).
  const pads = (await eda.pcb_PrimitivePad.getAll()) || [];
  const oldHoles = pads.filter((p) => { try { return /^MH\d+$/.test(p.getState_PadNumber()); } catch (e) { return false; } }).map((p) => p.getState_PrimitiveId());
  if (oldHoles.length) await eda.pcb_PrimitivePad.delete(oldHoles);
  for (let k = 0; k < holeSpecs.length; k++) {
    const hs = holeSpecs[k];
    const dmil = mm2mil(hs.diameterMm || 3.2);
    const pad = await eda.pcb_PrimitivePad.create(12, 'MH' + (k + 1), ox + mm2mil(hs.xMm), oy + mm2mil(hs.yMm), 0, ['ELLIPSE', dmil, dmil], '', ['ROUND', dmil], 0, 0, 0, false);
    holes.push({ id: pad && pad.getState_PrimitiveId(), xMm: hs.xMm, yMm: hs.yMm, diameterMm: hs.diameterMm || 3.2 });
  }
  const bb = await eda.pcb_Primitive.getPrimitivesBBox([line.getState_PrimitiveId()]);
  return {
    ok: true, pcb: pcb.name, outlineId: line.getState_PrimitiveId(), replaced: oldOutline.length,
    sizeMm: [A.widthMm, A.heightMm], cornerMm: A.cornerMm === undefined ? 1.5 : A.cornerMm, originMm: A.originMm || [0, 0],
    bboxMil: bb, holes,
  };
});
