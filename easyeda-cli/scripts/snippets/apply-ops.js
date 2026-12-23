// WRITES to the board. Applies one proposal: delete, move, create. Refuses when the board changed since the proposal was made
// (rev), checks afterwards that every object really exists, and puts the old copper back when a step fails. Pours are not rebuilt
// here (run pour-rebuild next).
// args: { uuid: string, rev: string, ops: { delete: [ids], deleteGeom?: [records], move: [{ref, id, to: {x, y, rot}, from}], create: [records] },
//         name?: string, deadline?: epoch ms (set by the bridge: no write starts after the caller has given up waiting) }
// record: ["T", net, layer, width, x1, y1, x2, y2] | ["V", net, x, y, hole, diameter, viaType?] in mil
// All pcb_* calls act on the ACTIVE document, and a call that timed out keeps running: so the active board is checked before every
// single write. Seen live: a timed-out script deleted a net on another board after the tab had been switched.
return guarded(async () => {
  if (!(await isActive(A.uuid))) return fail('WRONG_DOCUMENT', 'the active document is not the board of this proposal: open it, then retry');
  const before = await boardCopper(); const rev = boardRev(before);
  if (rev !== A.rev) return fail('STALE_BOARD', 'the board changed since the proposal was made: make a new proposal', { rev });
  const ops = A.ops; const near = (a, b) => Math.abs(a - b) < 0.15; const errors = [];
  const same = (r, t) => (r[0] === 'T' ? t[1] === r[1] && t[2] === r[2] && ((near(t[4], r[4]) && near(t[5], r[5]) && near(t[6], r[6]) && near(t[7], r[7])) || (near(t[4], r[6]) && near(t[5], r[7]) && near(t[6], r[4]) && near(t[7], r[5]))) : t[1] === r[1] && near(t[2], r[2]) && near(t[3], r[3]));
  const match = (r, b) => (r[0] === 'T' ? b.lines : b.vias).find((t) => same(r, t));
  const del = new Set(ops.delete || []); for (const r of ops.deleteGeom || []) { const m = match(r, before); if (m) del.add(m[0]); else errors.push('not found for removal: ' + JSON.stringify(r)); }
  const oldLines = before.lines.filter((l) => del.has(l[0])); const oldVias = before.vias.filter((l) => del.has(l[0]));
  if (errors.length || oldLines.length + oldVias.length !== del.size) return fail('OBJECTS_MISSING', 'nothing was changed: ' + (del.size - oldLines.length - oldVias.length) + ' object(s) to delete do not exist; ' + errors.slice(0, 3).join('; '));
  if (oldLines.some((l) => l[8]) || oldVias.some((v) => v[7] || v[6] === 1)) return fail('LOCKED', 'nothing was changed: the proposal would delete locked copper or a blind via');
  const guard = async () => { if (!(await isActive(A.uuid))) throw new Error('another document became active during the edit'); if (A.deadline && Date.now() > A.deadline) throw new Error('the time limit was reached'); };
  const make = async (r) => (r[0] === 'T' ? eda.pcb_PrimitiveLine.create(r[1], r[2], r[4], r[5], r[6], r[7], r[3], false) : r[6] ? eda.pcb_PrimitiveVia.create(r[1], r[2], r[3], r[4], r[5], r[6]) : eda.pcb_PrimitiveVia.create(r[1], r[2], r[3], r[4], r[5]));
  let group = null; try { const g = await eda.pcb_Document.beginCommandGroup(A.name || 'easyeda-cli proposal'); group = g && g.groupId; } catch (e) { group = null; }
  const commit = async () => { if (group && (await isActive(A.uuid))) { try { await eda.pcb_Document.commitCommandGroup(group); } catch (e) { /* only the grouping of the editor's undo is lost */ } } group = null; };
  const made = []; // [record, id]
  try {
    if (oldLines.length) { await guard(); if (!(await eda.pcb_PrimitiveLine.delete(oldLines.map((l) => l[0])))) throw new Error('deleting tracks returned false'); }
    if (oldVias.length) { await guard(); if (!(await eda.pcb_PrimitiveVia.delete(oldVias.map((l) => l[0])))) throw new Error('deleting vias returned false'); }
    for (const m of ops.move || []) { await guard(); const c = await eda.pcb_PrimitiveComponent.modify(m.id, { x: m.to.x, y: m.to.y, rotation: m.to.rot }); if (!c || !near(c.getState_X(), m.to.x) || !near(c.getState_Y(), m.to.y)) throw new Error('moving ' + m.ref + ' failed'); }
    for (const r of [...(ops.create || [])].sort((a, b) => (a[0] === 'V' ? 0 : 1) - (b[0] === 'V' ? 0 : 1))) { await guard(); const p = await make(r); if (!p) throw new Error('could not create ' + JSON.stringify(r)); made.push([r, p.getState_PrimitiveId()]); }
    await guard();
  } catch (e) { errors.push(String(e && e.message || e)); }
  if (!(await backTo(A.uuid))) return fail('APPLY_INTERRUPTED', errors.join('; ') + '. The board could not be opened again, so it is only partly changed and nothing was put back: tell the user', { restored: false, made: made.length });
  let now = await boardCopper();
  if (!errors.length) {
    const missing = (ops.create || []).filter((r) => !match(r, now)); const left = [...now.lines, ...now.vias].filter((x) => del.has(x[0])).length;
    if (missing.length) errors.push(missing.length + ' created object(s) are not on the board, e.g. ' + JSON.stringify(missing[0])); if (left) errors.push(left + ' deleted object(s) are still there');
  }
  if (!errors.length) { await commit(); now = await boardCopper(); return { ok: true, deleted: del.size, moved: (ops.move || []).length, created: made.length, revBefore: rev, rev: boardRev(now) }; }
  // Put everything back by hand (rollbackCommandGroup has returned true without restoring positions). New copper is found by id and by
  // geometry, because the editor gives a track new ids when it splits it.
  const problems = []; const strays = made.filter(([r, id]) => ![...now.lines, ...now.vias].some((t) => t[0] === id) && !match(r, now)).map(([r]) => r);
  const step = async (f) => { if (!(await backTo(A.uuid))) throw new Error('the board could not be opened again'); return f(); };
  try {
    const had = new Set([...before.lines, ...before.vias].map((x) => x[0])); const on = (r, l) => { const [x1, y1, x2, y2] = r.slice(4); const L = (x2 - x1) ** 2 + (y2 - y1) ** 2 || 1; const inside = (x, y) => { const u = ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / L; return u > -0.01 && u < 1.01 && Math.hypot(x - x1 - u * (x2 - x1), y - y1 - u * (y2 - y1)) < 0.15; }; return l[1] === r[1] && l[2] === r[2] && inside(l[4], l[5]) && inside(l[6], l[7]); };
    const nl = now.lines.filter((l) => !had.has(l[0]) && made.some(([r, id]) => id === l[0] || (r[0] === 'T' && on(r, l)))).map((l) => l[0]); const nv = now.vias.filter((v) => !had.has(v[0]) && made.some(([r, id]) => id === v[0] || (r[0] === 'V' && same(r, v)))).map((v) => v[0]);
    if (nl.length) await step(() => eda.pcb_PrimitiveLine.delete(nl)); if (nv.length) await step(() => eda.pcb_PrimitiveVia.delete(nv));
    for (const m of ops.move || []) await step(() => eda.pcb_PrimitiveComponent.modify(m.id, { x: m.from.x, y: m.from.y, rotation: m.from.rot }));
    const have = await boardCopper(); for (const v of oldVias) { const r = ['V', ...v.slice(1, 6), v[6]]; if (!match(r, have) && !(await step(() => make(r)))) problems.push(r); } for (const l of oldLines) { const r = ['T', ...l.slice(1, 8)]; if (!match(r, have) && !(await step(() => make(r)))) problems.push(r); }
  } catch (e) { problems.push(String(e && e.message || e)); }
  await commit(); const rev2 = (await backTo(A.uuid)) ? boardRev(await boardCopper()) : null; const good = rev2 === rev;
  return fail('APPLY_FAILED', errors.join('; ') + (good ? '. The board was put back exactly.' : '. The board could NOT be put back exactly: tell the user and use the editor undo.') + (strays.length ? ' ' + strays.length + ' new object(s) may have landed on another open document: check it.' : ''), { restored: good, rev: rev2, notRestored: problems.slice(0, 5), strays: strays.length ? strays.slice(0, 20) : undefined });
});
