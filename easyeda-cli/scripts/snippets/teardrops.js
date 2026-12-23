// Finds teardrops whose track, via or part no longer exists. They stay behind when tracks are deleted through the API, cause DRC
// errors and have no API of their own, so they are read from (and removed through) the document source.
// mode "count" is read-only. mode "clean" WRITES: it replaces the document source without those records and checks that nothing else
// changed except straight track pairs that the editor merges on load. Save a backup first: eda.sys_FileManager.getDocumentSource().
// args: { uuid: string, mode?: "count" | "clean", confirmed?: true }
return guarded(async () => {
  const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  if (!doc || doc.uuid !== A.uuid) return fail('WRONG_DOCUMENT', 'the active document is not that board');
  const src = await eda.sys_FileManager.getDocumentSource(); if (!src) return fail('NO_SOURCE', 'getDocumentSource returned nothing');
  const rows = src.split('\n').map((l) => { const i = l.indexOf('||'); if (i < 0) return { l }; try { const h = JSON.parse(l.slice(0, i)); const t = l.slice(i + 2).replace(/\|\s*$/, ''); return { l, h, b: h.type === 'TEARDROP' && t ? JSON.parse(t) : null }; } catch (e) { return { l }; } });
  const ids = new Set(rows.filter((r) => r.h && r.h.id).map((r) => r.h.id)); const total = rows.filter((r) => r.b).length;
  const orphans = rows.filter((r) => r.b && Array.isArray(r.b.refs) && r.b.refs.length && !r.b.refs.every((x) => ids.has(x) || ids.has(String(x).slice(0, 16))));
  const list = orphans.slice(0, 40).map((r) => [r.h.id, r.b.netName, r.b.layerId]);
  if (A.mode !== 'clean' || !orphans.length) return { ok: true, total, orphans: orphans.length, list };
  if (A.confirmed !== true) return fail('NOT_CONFIRMED', 'cleaning rewrites the document source: ask the user, then pass confirmed:true', { orphans: orphans.length });
  // What must not change: every via and part, and the copper length per net, layer and width; plus the number of records of every other type.
  const kinds = (t) => { const c = {}; for (const l of t.split('\n')) { const m = /^\{"type":"(\w+)"/.exec(l); if (m && !['TEARDROP', 'LINE', 'POURED', 'DOCHEAD'].includes(m[1])) c[m[1]] = (c[m[1]] || 0) + 1; } return JSON.stringify(Object.entries(c).sort()); };
  const shape = async () => { const b = await boardCopper(); const len = {}; for (const l of b.lines) { const k = l[1] + '|' + l[2] + '|' + f1_(l[3]); len[k] = (len[k] || 0) + Math.hypot(l[6] - l[4], l[7] - l[5]); } return { fixed: JSON.stringify([b.vias.map((v) => v.slice(1).join()).sort(), b.comps.map((c) => [c.ref, c.x, c.y, c.rot].join()).sort(), b.sig]), len }; };
  const lenSame = (x, y) => [...new Set([...Object.keys(x), ...Object.keys(y)])].every((k) => Math.abs((x[k] || 0) - (y[k] || 0)) < 1);
  const before = await shape(); const k0 = kinds(src); const drop = new Set(orphans);
  // setDocumentSource writes into the ACTIVE document: check right before every use.
  if (!(await isActive(A.uuid)) || (A.deadline && Date.now() > A.deadline)) return fail('WRONG_DOCUMENT', 'another document became active or the time limit was reached: nothing was written');
  if (!(await eda.sys_FileManager.setDocumentSource(rows.filter((r) => !drop.has(r)).map((r) => r.l).join('\n')))) return fail('SET_SOURCE_FAILED', 'setDocumentSource returned false');
  await sleep(4000);
  if (!(await backTo(A.uuid))) return fail('CHECK_IMPOSSIBLE', 'the teardrops were removed, but the board could not be opened again to check it: tell the user');
  const after = await shape(); const good = before.fixed === after.fixed && lenSame(before.len, after.len) && kinds(await eda.sys_FileManager.getDocumentSource() || '') === k0;
  if (!good) {
    if (!(await isActive(A.uuid))) return fail('CHECK_IMPOSSIBLE', 'other objects changed as well, and the board is not active any more: nothing was put back, tell the user');
    await eda.sys_FileManager.setDocumentSource(src); await sleep(3000); const back = (await backTo(A.uuid)) ? await shape() : null;
    return fail('CHANGED', 'other objects changed as well, so the old source was written back', { restored: !!back && back.fixed === before.fixed && lenSame(back.len, before.len) });
  }
  return { ok: true, total, removed: orphans.length, list, note: 'not saved yet; rebuild the pours' };
});
