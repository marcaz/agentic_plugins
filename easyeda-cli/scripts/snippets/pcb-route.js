// Autoroute the active board with the job API (ULTRA_FAST engine, as the editor docs recommend)
// and poll until the job ends. Geometry is committed only when the state is "completed".
// Give the CLI call a --timeout larger than waitMs. Re-run with existing: "remove", confirmRemove: true to re-route from scratch.
// args: { pcbName?: string, waitMs?: number (default 240000), existing?: "keep"|"remove" (default "keep";
//           "remove" deletes ALL copper that is on the board and needs confirmRemove: true when there is any),
//         classes?: [{ name: "PWR", nets: ["VBUS","+3V3","GND"], width: 20 (mil), priority?: 20 }],
//         skipNets?: ["GND"] (e.g. leave GND to the pour),
//         guardSkipped?: true | false | mm (default 0.15 mm: the SMD pads of skipNets get temporary no-wire keep-outs,
//           pad + this margin, for the duration of the job; the engine otherwise ran tracks across them),
//         layers?: [1, 2] (signal layer ids) or [{ id: 1, dir: "V"|"H"|null, use?, cost?, bias? }],
//           default: all enabled signal layers; 2 layers -> dir null (no forced H/V), more -> alternating V/H,
//         preset?: "default" | "tidy" (fewer vias and zig-zags, corners cut, power nets first and wider; see TIDY below),
//         powerWidth?: mil | null, signalWidth?: mil | null (tidy only: widths of the two catch-all classes added
//           after the caller's classes; defaults 16 and 8; null = no width, the engine then uses the design rule),
//         via?: "default" | "min" | [diameter, hole] mil (default: the default via of the board rules),
//         boardRules?: false (do not send the board's design rules; the engine then picks the SMALLEST legal via by itself),
//         engine?: object deep-merged last into the engineConfig (IPCB_AutoRouteEngineConfig; caller values win,
//           arrays replace whole, null replaces the engine default), e.g. { cost: { via: 80 }, rounds: 3 } }
// returns: { engineConfig (exactly what was sent, reuse it as `engine` to reproduce a run), preset, jobId, status,
//            unroutedRatlines, log }
// Engine config fields were checked with `doc api --class-name IPCB_AutoRouteEngineConfig` (4.1.128); only
// optimization ULTRA_FAST (2) reads engineConfig. Lengths are mil, costs are dimensionless.
// Verified live on 4.1.128 (smoketest board, 2026-12-11):
// - The engine ignores existing pours and engine.pours: a net that is not in skipNets is routed with tracks
//   and vias in full. Pour-first ground therefore needs skipNets:["GND"], then pcb-pour, pcb-stitch, pcb-check.
// - A net may be both in a class and in skipNets: it is skipped, no error.
// - With existing:"keep" the kept fan-out stubs are widened to the class width, and a kept stub can stay
//   under the new track (pcb-score counts the overlap once).
// - Around fine-pitch pads the engine keeps an "apron" where tracks leave straight along the pad axis. After
//   hand-drawn stubs that gives a hump or an extra via at the stub end: pass engine:{fan:{apron:0}} then.
// - corner.chamfer cuts corners after routing: 0 leaves humps at stub ends, 30 pulled them in by about 0.9 mm.
return guarded(async () => {
  // ---- "tidy" preset: tuned on 4.1.128 smoketest, 2026-12-11 (2-layer USB-C + LDO board, 14 routing runs) ----
  // The docs give no engine defaults. via/turn45/shortRun were raised together (60/2/4 -> 200/6/10), not one by one.
  const TIDY = {
    engine: {
      cost: {
        via: 200,     // cost of a layer change; 60 still added a via beside a fan-out via, 200 and 400 did not
        turn45: 6,    // cost per 45-degree bend; higher = fewer zig-zags
        shortRun: 10, // cost of short segments between bends (staircase suppression)
      },
      corner: { chamfer: 30 }, // mil; corner cutting after routing (0 = humps at stub ends stay, 30 = flattened)
    },
    powerPriority: 20, // class priority for power classes (bigger routes earlier; default classes have none)
    powerWidth: 16,    // mil, catch-all power class (about 0.5 A on 1 oz outer copper by the 10 mil / 0.3 A rule)
    signalWidth: 8,    // mil, catch-all signal class (without it the engine used 10 mil here)
    // Nets treated as power (glob, case-insensitive here; the engine matches the same globs itself).
    powerNets: ['+*', 'VCC*', 'VDD*', 'VBUS*', 'VBAT*', 'VIN*', 'VSYS*', 'GND', '*GND', '3V3*', '5V*', '1V8*', '1V1*'],
    powerClassName: /pwr|power|supply|vcc|vbus|vbat|gnd/i, // caller classes with such a name count as power
    twoLayerDir: null, // 2-layer boards: no forced H/V direction per layer
  };
  // ---------------------------------------------------------------------------------------------------

  const preset = A.preset || 'default';
  if (!['default', 'tidy'].includes(preset)) return fail('BAD_ARGS', 'preset must be "default" or "tidy", got ' + JSON.stringify(A.preset));
  if (A.engine !== undefined && (A.engine === null || typeof A.engine !== 'object' || Array.isArray(A.engine))) return fail('BAD_ARGS', 'engine must be an object');

  const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  // Same semantics as the engine: plain objects merge recursively, arrays and null replace.
  const merge = (base, over) => {
    const out = Object.assign({}, base);
    for (const k of Object.keys(over || {})) out[k] = isObj(out[k]) && isObj(over[k]) ? merge(out[k], over[k]) : (isObj(over[k]) ? merge({}, over[k]) : over[k]);
    return out;
  };
  const globRe = (g) => new RegExp('^' + String(g).replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$', 'i');

  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const signal = (await eda.pcb_Layer.getAllLayers()).filter((l) => l.type === 'SIGNAL' && l.layerStatus === 1).map((l) => l.id);
  const layerArg = A.layers || signal;
  const twoLayer = layerArg.length === 2;
  const layers = layerArg.map((l, i) => {
    if (isObj(l)) return Object.assign({}, l); // caller-defined layer option, used as given
    return { id: l, dir: twoLayer ? TIDY.twoLayerDir : (i % 2 ? 'H' : 'V') };
  });

  let engineConfig = { layers };
  if (A.classes) engineConfig.classes = A.classes.map((c) => Object.assign({}, c));
  if (A.skipNets) engineConfig.skipNets = A.skipNets;

  if (preset === 'tidy') {
    engineConfig = merge(engineConfig, TIDY.engine);
    const powerRes = TIDY.powerNets.map(globRe);
    const isPower = (c) => TIDY.powerClassName.test(String(c.name || '')) || (c.nets || []).some((n) => powerRes.some((re) => re.test(String(n))));
    const classes = (engineConfig.classes || []).map((c) => (c.priority === undefined && isPower(c) ? Object.assign({}, c, { priority: TIDY.powerPriority }) : c));
    // Catch-all classes, last so caller classes (first match wins) keep their widths.
    const num = (v, d, name) => { if (v === undefined) return d; if (v === null) return null; if (!(v > 0)) throw Object.assign(new Error(name + ' must be a width in mil or null'), { code: 'BAD_ARGS' }); return v; };
    const pw = num(A.powerWidth, TIDY.powerWidth, 'powerWidth'); const sw = num(A.signalWidth, TIDY.signalWidth, 'signalWidth');
    classes.push(Object.assign({ name: 'CLI_TIDY_PWR', nets: TIDY.powerNets.slice(), priority: TIDY.powerPriority }, pw === null ? {} : { width: pw }));
    if (sw !== null) classes.push({ name: 'CLI_TIDY_SIG', nets: ['*'], width: sw });
    engineConfig.classes = classes;
  }
  // Send the board's own rules. Without them 4.1.128 reads the clearances but takes the minimum via (seen live: 18/11.8 mil on a
  // board whose default is 24/12). The engine knows one clearance and one via size for the whole run.
  let viaRule = null;
  if (A.boardRules !== false) {
    const rules = await boardRulesMil();
    const v = Array.isArray(A.via) ? { d: A.via[0], h: A.via[1] } : A.via === 'min' ? { d: rules.via.minD, h: rules.via.minH } : { d: rules.via.defD, h: rules.via.defH };
    if (rules.via.minD && (v.d < rules.via.minD - 0.02 || v.h < rules.via.minH - 0.02)) return fail('RULE_CONFLICT', 'via ' + v.d + '/' + v.h + ' mil is below the board minimum ' + rules.via.minD + '/' + rules.via.minH);
    const er = Object.assign({}, rules.engine); if (v.d) er.via = v;
    engineConfig = merge(engineConfig, { rules: er }); viaRule = rules.via;
  }
  if (A.engine) engineConfig = merge(engineConfig, A.engine);
  if (viaRule && viaRule.minD && engineConfig.rules && engineConfig.rules.via && (engineConfig.rules.via.d < viaRule.minD - 0.02 || engineConfig.rules.via.h < viaRule.minH - 0.02)) return fail('RULE_CONFLICT', 'engine.rules.via is below the board minimum ' + viaRule.minD + '/' + viaRule.minH + ' mil');
  const existing = A.existing || 'keep';
  if (existing === 'remove' && A.confirmRemove !== true) {
    const n = ((await eda.pcb_PrimitiveLine.getAll()) || []).filter((l) => isCopper_(st_(l, 'Layer'))).length + ((await eda.pcb_PrimitiveVia.getAll()) || []).length;
    if (n) return fail('NOT_CONFIRMED', 'existing:"remove" would delete ' + n + ' tracks and vias: ask the user, then pass confirmRemove:true. To repair a few nets use the propose_route tool instead', { objects: n });
  }
  const viasBefore = new Set(((await eda.pcb_PrimitiveVia.getAll()) || []).map((v) => st_(v, 'PrimitiveId')));

  // Guard the SMD pads of skipped nets with temporary no-wire keep-outs (removed again below, whatever happens).
  // Seen on 4.1.128 (smoketest 18x14, 4 runs): with skipNets:["GND"] the engine ran a 16 mil VBUS track across
  // the USB-C GND pad A1B12, a POLYGON pad (a VBUS-GND short, DRC "Safe Spacing"); rules.padClearance and class
  // neck changed nothing, a keep-out over the pad fixed it. Skipped nets are not routed, so the keep-outs block nothing they need.
  const guardMm = A.guardSkipped === false ? 0 : (typeof A.guardSkipped === 'number' ? A.guardSkipped : 0.15);
  const guards = [];
  if (guardMm > 0 && A.skipNets && A.skipNets.length) {
    const skipRes = A.skipNets.map(globRe);
    const gs = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
    const m = mm2mil(guardMm);
    for (const c of (await eda.pcb_PrimitiveComponent.getAll()) || []) {
      for (const p of (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(gs(c, 'PrimitiveId'))) || []) {
        const net = gs(p, 'Net') || ''; const layer = gs(p, 'Layer');
        if (!net || !skipRes.some((re) => re.test(net)) || (layer !== 1 && layer !== 2)) continue;
        const shape = gs(p, 'Pad'); let x = gs(p, 'X'); let y = gs(p, 'Y');
        if (!Array.isArray(shape) || !Number.isFinite(x)) continue;
        let hw; let hh;
        if (shape[0] === 'POLYGON' && Array.isArray(shape[1])) {
          // Polygon pads (USB-C GND/VBUS pads are) carry absolute points: [x, y, 'L', x, y, ..., 'ARC', angle, x, y].
          // These are the pads the engine ran over; the guard takes the extent of the end points.
          const src = shape[1]; const xs = []; const ys = []; let mode = 'L'; let i = 0;
          while (i < src.length) {
            if (typeof src[i] === 'string') { mode = src[i]; i++; continue; }
            if (mode === 'ARC' || mode === 'CARC') i++; // skip the angle
            if (typeof src[i] === 'number' && typeof src[i + 1] === 'number') { xs.push(src[i]); ys.push(src[i + 1]); }
            i += 2;
          }
          if (!xs.length) continue;
          const x0 = Math.min(...xs); const x1 = Math.max(...xs); const y0 = Math.min(...ys); const y1 = Math.max(...ys);
          x = (x0 + x1) / 2; y = (y0 + y1) / 2; hw = (x1 - x0) / 2 + m; hh = (y1 - y0) / 2 + m;
        } else {
          if (typeof shape[1] !== 'number' || typeof shape[2] !== 'number') continue;
          const a = (gs(p, 'Rotation') || 0) * Math.PI / 180; const co = Math.abs(Math.cos(a)); const si = Math.abs(Math.sin(a));
          hw = (shape[1] * co + shape[2] * si) / 2 + m; hh = (shape[1] * si + shape[2] * co) / 2 + m;
        }
        const poly = eda.pcb_MathPolygon.createPolygon(['R', x - hw, y + hh, 2 * hw, 2 * hh, 0, 0]);
        const r = poly && await eda.pcb_PrimitiveRegion.create(layer, poly, [5], 'cli-guard', 5, false);
        if (r) guards.push(r.getState_PrimitiveId());
      }
    }
  }
  const dropGuards = async () => { if (guards.length) { try { await eda.pcb_PrimitiveRegion.delete(guards); } catch (e) { /* reported below */ } } };
  let job;
  try {
    job = await eda.pcb_Document.startAutoRouting({
      optimization: 2, // EPCB_AutoRoutingOptimization.ULTRA_FAST
      existingPrimitiveMode: existing,
      engineConfig,
    });
  } catch (e) { await dropGuards(); throw e; }
  if (!job || !job.jobId) { await dropGuards(); return fail('ROUTE_START_FAILED', 'startAutoRouting returned no jobId', { engineConfig, preset }); }
  const until = Date.now() + (A.waitMs || 240000);
  let st;
  while (Date.now() < until) {
    st = await eda.pcb_Document.getAutoJobStatus(job.jobId);
    if (st && ['completed', 'failed', 'canceled', 'cancelled'].includes(String(st.state).toLowerCase())) break;
    await sleep(2000);
  }
  // The job reads the board when it starts; keep the guards until it has ended (or was cancelled below).
  const state0 = st && String(st.state).toLowerCase();
  if (state0 === 'running' || state0 === 'queued' || !state0) { try { await eda.pcb_Document.cancelAutoJob(job.jobId); } catch (e) { /* ignore */ } }
  await dropGuards();
  let guardsLeft = 0;
  if (guards.length) { const left = new Set(guards); guardsLeft = ((await eda.pcb_PrimitiveRegion.getAll()) || []).filter((r) => left.has(r.getState_PrimitiveId())).length; }
  let log = null;
  try { const l = await eda.pcb_Document.getAutoJobLog(job.jobId); log = l && l.logs ? l.logs.slice(-15) : l; } catch (e) { log = String(e.message || e); }
  const state = st && String(st.state).toLowerCase();
  if (state !== 'completed') {
    if (!state || state === 'running' || state === 'queued') { try { await eda.pcb_Document.cancelAutoJob(job.jobId); } catch (e) { /* ignore */ } }
    return fail('ROUTE_NOT_COMPLETED', 'autoroute job ended in state ' + state + (st && st.error ? ': ' + st.error.message : ''), { jobId: job.jobId, status: st, log, engineConfig, preset, guards: guards.length, guardsLeft });
  }
  let ratlines = null;
  try { const r = await eda.pcb_Document.getRatlines({ limit: 200 }); ratlines = r.total !== undefined ? r.total : (r.items || []).length; } catch (e) { ratlines = 'unavailable'; }
  if (viaRule && viaRule.minD) {
    const small = ((await eda.pcb_PrimitiveVia.getAll()) || []).filter((v) => !viasBefore.has(st_(v, 'PrimitiveId')) && (st_(v, 'Diameter') < viaRule.minD - 0.05 || st_(v, 'HoleDiameter') < viaRule.minH - 0.05)).map((v) => [st_(v, 'PrimitiveId'), st_(v, 'Net'), st_(v, 'Diameter'), st_(v, 'HoleDiameter')]);
    if (small.length) return fail('UNDERSIZED_VIAS', small.length + ' new via(s) are below the board minimum ' + viaRule.minD + '/' + viaRule.minH + ' mil', { vias: small.slice(0, 20), jobId: job.jobId, unroutedRatlines: ratlines, engineConfig, preset });
  }
  if (guardsLeft) return fail('GUARDS_LEFT', guardsLeft + ' temporary pad keep-outs could not be removed: run pcb-keepout {clear:true, all:true}', { jobId: job.jobId, unroutedRatlines: ratlines, engineConfig, preset });
  return { ok: true, jobId: job.jobId, status: st, unroutedRatlines: ratlines, log, engineConfig, preset, guards: guards.length };
});
