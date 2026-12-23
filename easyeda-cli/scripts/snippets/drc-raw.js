// Read-only (it only refreshes ratlines). DRC with object ids, gaps in mil and unrouted connections, for `explain_drc`.
// Right after edits the editor can report connections as open although they are joined, so ratlines are recalculated
// first and "No Connection" results are only kept when a second run repeats them.
// args: { pcbName?: string, settleMs?: number (default 1500) }
return guarded(async () => {
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const settle = A.settleMs === undefined ? 1500 : A.settleMs;
  const refresh = async () => { try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) { /* older clients */ } await sleep(settle); };
  await refresh();
  const run = async () => { const r = await eda.pcb_Drc.checkDetailed({ includeGroups: true }); let q = { total: null, items: [] }; try { q = await eda.pcb_Document.getRatlines({ limit: 200 }); } catch (e) { /* reported as null */ } return { r, q }; };
  let { r, q } = await run(); let reruns = 0;
  if ((r.violations || []).some((v) => /connection/i.test(v.errorType || '')) || q.total) { await refresh(); ({ r, q } = await run()); reruns = 1; }
  const x10 = (n) => (typeof n === 'number' ? Math.round(n * 1000) / 100 : null); // checkDetailed reports distances in 10 mil units
  return {
    ok: true, state: r.state, total: r.totalCount, failedRules: r.failedItems || 0, reruns,
    violations: (r.violations || []).map((v) => [v.errorType, v.layerIds || [], v.position ? Math.round(v.position.x) : null, v.position ? Math.round(v.position.y) : null, v.obj1 || '', v.obj1Type || '', v.obj2 || '', v.obj2Type || '', x10(v.minDistance), x10(v.clearance)]),
    unrouted: q.total, ratlines: (q.items || []).slice(0, 60).map((i) => [i.net, ...['start', 'end'].flatMap((k) => (i[k] ? [Math.round(i[k].x), Math.round(i[k].y)] : [null, null]))]),
  };
});
