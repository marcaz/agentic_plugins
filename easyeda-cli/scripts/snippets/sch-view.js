// Read-only. Connectivity of one schematic page as compact text (cheaper and more exact than a screenshot):
// per part `pin name -> net` (unconnected pins and No-Connect marked), per net its pins, single-pin nets,
// isolated parts. Nets come from the schematic netlist (all pages); pins on other pages are marked with ^.
// Optional picture of the page: png:true with file (absolute .png path, must not exist), cropped to the drawing.
// args: { pageName?: string, schematicName?: string, json?: boolean (add parts/nets as objects),
//         png?: boolean, file?: "C:/.../page.png", width?: 800, region?: {minX, minY, maxX, maxY} (schematic units) }
// PNG source (4.1.128): sch_ManufactureData.getPngFile returns a ZIP of all pages when the schematic has more
// than one page, so it is used only for one-page schematics; otherwise sch_Document.renderRegion renders the page.
return guarded(async () => {
  if (A.png && !(A.file && /\.png$/i.test(String(A.file)))) return fail('PARAM_REQUIRED', 'png:true needs file: an absolute .png path that does not exist yet');
  const t = await pageTarget(A);
  const id = { projectId: t.projectId, schematicName: t.schematicName, pageName: t.pageName };
  await openDoc(t.pageUuid);
  await schConsistent();
  const g = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
  const natural = (a, b) => String(a).localeCompare(String(b), undefined, { numeric: true });

  // Parts drawn on this page (canvas) and their pin geometry / No-Connect marks (Source).
  const canvas = (await eda.sch_PrimitiveComponent.getAll()) || [];
  const onPage = {}; // designator -> [primitiveId] (multi-unit parts have several)
  const box = [Infinity, Infinity, -Infinity, -Infinity];
  const grow = (x, y) => { if (Number.isFinite(x) && Number.isFinite(y)) { box[0] = Math.min(box[0], x); box[1] = Math.min(box[1], y); box[2] = Math.max(box[2], x); box[3] = Math.max(box[3], y); } };
  let flags = 0;
  for (const c of canvas) {
    const type = g(c, 'ComponentType');
    if (type === 'part') { const d = g(c, 'Designator'); grow(g(c, 'X'), g(c, 'Y')); if (d) (onPage[d] = onPage[d] || []).push(g(c, 'PrimitiveId')); }
    else if (type === 'netflag' || type === 'netport') { flags++; grow(g(c, 'X'), g(c, 'Y')); }
  }
  // No-Connect marks: the canvas pin has getState_NoConnected (verified 4.1.128); Source getGeometry has no such field.
  const nc = {}; // "REF.pin" -> true
  const pinNames = {};
  for (const [d, ids] of Object.entries(onPage)) for (const pid of ids) {
    let pins = [];
    try { pins = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) { pins = []; }
    for (const q of pins) {
      const n = g(q, 'PinNumber');
      if (g(q, 'NoConnected')) nc[d + '.' + n] = true;
      pinNames[d + '.' + n] = g(q, 'PinName');
      grow(g(q, 'X'), g(q, 'Y'));
    }
  }

  // Netlist of the whole schematic: connectivity is in components[].pinInfoMap, there is no nets list.
  let nl;
  try { nl = JSON.parse(await eda.sch_Netlist.getNetlist('JLCEDA')); } catch (e) { return fail('NETLIST_UNAVAILABLE', 'sch_Netlist.getNetlist failed: ' + String(e && e.message || e)); }
  const parts = []; const nets = {}; const isolated = []; const unconnected = []; const notInNetlist = [];
  const seen = new Set();
  for (const c of Object.values(nl.components || {})) {
    const p = c.props || {}; const ref = p.Designator; if (!ref) continue;
    seen.add(ref);
    const here = !!onPage[ref];
    const pins = Object.values(c.pinInfoMap || {}).sort((a, b) => natural(a.number, b.number));
    for (const q of pins) if (q.net) (nets[q.net] = nets[q.net] || []).push({ ref, pin: String(q.number), here });
    if (pins.length && pins.every((q) => !q.net)) isolated.push(ref + (here ? '' : '^'));
    if (!here) continue;
    const row = { ref, value: p['Manufacturer Part'] || p.DeviceName || p.Value || '', lcsc: p['Supplier Part'] || '', footprint: p.FootprintName || '', pins: [] };
    for (const q of pins) {
      const key = ref + '.' + q.number;
      const state = q.net ? q.net : nc[key] ? 'NC' : null;
      row.pins.push({ n: String(q.number), name: q.name || pinNames[key] || '', net: q.net || null, nc: !!nc[key] });
      if (!state) unconnected.push(key);
    }
    parts.push(row);
  }
  for (const d of Object.keys(onPage)) if (!seen.has(d)) notInNetlist.push(d);
  parts.sort((a, b) => natural(a.ref, b.ref));
  const netNames = Object.keys(nets).sort(natural);
  const pageNets = netNames.filter((n) => nets[n].some((x) => x.here));
  const singlePin = netNames.filter((n) => nets[n].length === 1).map((n) => n + ' (' + nets[n][0].ref + '.' + nets[n][0].pin + (nets[n][0].here ? '' : '^') + ')');

  const T = [];
  T.push('page ' + t.pageName + ' of ' + t.schematicName + ': ' + parts.length + ' parts, ' + flags + ' net flags/ports, ' + pageNets.length + ' nets on this page (' + netNames.length + ' in the schematic)');
  T.push('PARTS  pin(name)->net; "-" = unconnected, NC = No-Connect mark');
  for (const p of parts) {
    const pins = p.pins.map((q) => q.n + (q.name && q.name !== q.n ? '(' + q.name + ')' : '') + '->' + (q.net || (q.nc ? 'NC' : '-')));
    T.push(p.ref + ' ' + (p.value || '?') + (p.lcsc ? ' ' + p.lcsc : '') + ': ' + pins.join(' '));
  }
  T.push('NETS  (^ = pin on another page)');
  for (const n of pageNets) T.push(n + ': ' + nets[n].map((x) => x.ref + '.' + x.pin + (x.here ? '' : '^')).join(' '));
  T.push('unconnected pins (no net, no NC): ' + (unconnected.join(' ') || 'none'));
  T.push('single-pin nets: ' + (singlePin.join(', ') || 'none'));
  T.push('isolated parts (no pin on a net): ' + (isolated.join(' ') || 'none'));
  if (notInNetlist.length) T.push('on the page but not in the netlist: ' + notInNetlist.join(' '));

  const out = {
    ok: true, page: t.pageName, schematic: t.schematicName,
    counts: { parts: parts.length, netsOnPage: pageNets.length, netsInSchematic: netNames.length, unconnected: unconnected.length, singlePinNets: singlePin.length, isolated: isolated.length },
    text: T.join('\n'),
  };
  if (A.json) { out.parts = parts; out.nets = Object.fromEntries(pageNets.map((n) => [n, nets[n].map((x) => x.ref + '.' + x.pin + (x.here ? '' : '^'))])); }

  if (A.png) {
    const f = String(A.file).replace(/\\/g, '/'); const i = f.lastIndexOf('/');
    const width = Math.max(200, Math.min(4096, Number(A.width) || 800));
    const schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
    const sch = schs.find((s) => s.name === t.schematicName);
    const single = sch && (sch.page || []).length === 1;
    let file = null; let method = null;
    if (single && !A.region) {
      const png = await eda.sch_ManufactureData.getPngFile(f.slice(i + 1), { width });
      if (png && !/zip/i.test(String(png.type) + String(png.name))) { file = png; method = 'sch_ManufactureData.getPngFile'; }
    }
    if (!file) {
      // Wires can reach beyond the parts: include them, then add a margin.
      try { for (const w of (await eda.sch_PrimitiveWire.getAll()) || []) { const l = g(w, 'Line'); const flat = Array.isArray(l) ? l.flat(3) : []; for (let k = 0; k + 1 < flat.length; k += 2) grow(flat[k], flat[k + 1]); } } catch (e) { /* parts and flags only */ }
      const m = 80;
      const region = A.region || (box[0] === Infinity ? { minX: 0, minY: 0, maxX: 1170, maxY: 825 } : { minX: box[0] - m, minY: box[1] - m, maxX: box[2] + m, maxY: box[3] + m });
      const r = await eda.sch_Document.renderRegion(Object.assign({}, id, { region, width, format: 'png' }));
      if (!r || r.ok !== true) return Object.assign(fail('RENDER_FAILED', 'renderRegion: ' + JSON.stringify(r && r.error)), { text: out.text, counts: out.counts });
      file = r.value; method = 'sch_Document.renderRegion'; out.pngRegion = region;
    }
    const saved = await saveTo(f.slice(0, i), f.slice(i + 1), file);
    out.png = { file: saved.path, bytes: saved.size, width, method };
  }
  return out;
});
