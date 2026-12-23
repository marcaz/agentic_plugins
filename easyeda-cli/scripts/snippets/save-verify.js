// WRITES (saves) and briefly closes the board tab. Saves the board, closes and reopens its tab and compares the copper.
// Needed because an edit can look right and pass DRC, yet lose copper on reload: the editor splits a track on screen when another
// one ends on it, and that split is not saved (seen live on 4.1.128).
// args: { uuid: string, confirmed: true (the user agreed to save) }
return guarded(async () => {
  if (A.confirmed !== true) return fail('NOT_CONFIRMED', 'saving needs the user\'s yes: ask, then pass confirmed:true');
  const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  if (!doc || doc.uuid !== A.uuid) return fail('WRONG_DOCUMENT', 'the active document is not that board');
  const key = (b) => [...b.lines.map((l) => { const a = f1_(l[4]) + ',' + f1_(l[5]); const c = f1_(l[6]) + ',' + f1_(l[7]); return ['T', l[1], l[2], f1_(l[3]), ...(a < c ? [a, c] : [c, a])].join('|'); }), ...b.vias.map((v) => ['V', v[1], f1_(v[2]), f1_(v[3]), f1_(v[5])].join('|'))];
  const before = await boardCopper();
  if (!(await eda.pcb_Document.save())) return fail('SAVE_FAILED', 'save returned false; nothing was closed');
  await sleep(3000);
  if (!(await eda.dmt_EditorControl.closeDocument(doc.tabId))) return fail('CLOSE_FAILED', 'the board was saved but its tab could not be closed, so the reload check did not run');
  await openDoc(A.uuid, 90000); await sleep(1500);
  const after = await boardCopper(); const a = new Set(key(before)); const b = new Set(key(after));
  // Only tracks near a difference are returned: the caller decides whether straight pieces were merely merged.
  const nets = new Set([...a].filter((x) => !b.has(x)).concat([...b].filter((x) => !a.has(x))).map((x) => x.split('|')[1])); const of = (l) => l.filter((x) => nets.has(x[1]));
  return { ok: true, before: of(before.lines), after: of(after.lines), viasBefore: before.vias.length, viasAfter: after.vias.length, rev: boardRev(after) };
});
