"use strict";
// FC EDA Bridge - hand-written EasyEDA Pro extension (no bundler).
// Connects to the local server tools/eda_bridge/server.py at ws://127.0.0.1:8776 and runs
// generic RPC calls against the `eda` API. Reconnects by itself whenever the link is down.
var edaEsbuildExportName = (() => {
  const VERSION = "1.0.0-rc.6";
  // Server reads this JSON catalog too. Only apply_plan can execute writes.
  const POLICY = {
    "read": ["project_scan", "project_snapshot", "schematic_plan", "ping", "info", "dump_pcb", "list_api", "call", "invoke",
      "board_inventory", "pcb_scoped_read", "pcb_netlist", "sheet_state"],
    "geometry": ["apply_plan", "set_net", "repour", "modify", "create", "delete", "rebuildCopperRegion"],
    "selection": ["select", "clearSelected", "selectNet", "setSelectedPrimitives"],
    "lifecycle": ["save", "saveDocument", "openDocument", "closeDocument", "activateDocument"],
    "rules": ["saveRuleConfiguration", "overwriteCurrentRuleConfiguration", "overwriteNetRules"],
    "paths": ["lib_Device.search","lib_Device.getByLcscIds","lib_Device.get","lib_Symbol.getGeometry",
      "lib_Footprint.getGeometry","sch_Primitive.getPrimitivesBBox","sch_PrimitiveAttribute.getAll","sch_Drc.check","sch_PrimitiveComponent.get", "sch_PrimitiveComponent.getAll",
      "sch_PrimitiveComponent.getAllPinsByPrimitiveId", "sch_PrimitiveWire.get", "sch_PrimitiveWire.getAll",
      "sch_Netlist.getNetlist", "sch_ManufactureData.getNetlistFile",
      "sch_Net.getAllNets", "sch_Net.getAllNetsName", "sch_Net.getNet", "sch_Net.getCurrentProjectAllNets",
      "pcb_Drc.check", "pcb_Drc.getCurrentRuleConfiguration", "pcb_Net.getNetlist",
      "pcb_Net.getAllNetsName", "pcb_Net.getAllNets", "pcb_Net.getAllPrimitivesByNet",
      "pcb_SelectControl.getSelectedPrimitives", "pcb_SelectControl.getAllSelectedPrimitives",
      "pcb_SelectControl.getAllSelectedPrimitives_PrimitiveId", "pcb_Primitive.findPrimitives",
      "pcb_Primitive.getPrimitiveByPrimitiveId", "pcb_Primitive.getPrimitiveTypeByPrimitiveId",
      "pcb_Primitive.getPrimitivesByPrimitiveId", "pcb_PrimitiveComponent.getAllPinsByPrimitiveId",
      "dmt_SelectControl.getCurrentDocumentInfo", "sys_Environment.getEditorCurrentVersion",
      "dmt_Pcb.getAllPcbsInfo", "dmt_Board.getAllBoardsInfo", "dmt_Schematic.getAllSchematicsInfo",
      "dmt_Schematic.getAllSchematicPagesInfo", "dmt_Project.getCurrentProjectInfo",
      "dmt_EditorControl.getSplitScreenTree",
      "sch_PrimitiveText.get", "sch_PrimitiveText.getAll",
      "lib_Footprint.get", "lib_Footprint.getDocumentSource",
      "lib_LibrariesList.getProjectLibraryUuid", "lib_LibrariesList.getSystemLibraryUuid",
      "lib_LibrariesList.getPersonalLibraryUuid"],
    "guarded": ["sch_PrimitiveText.modify", "sch_PrimitivePin.modify", "sch_PrimitiveWire.create",
      "sch_PrimitiveWire.modify", "sch_PrimitiveWire.delete", "sch_PrimitiveComponent.modify"],
    "scopedNavigation": ["dmt_EditorControl.openDocument", "dmt_EditorControl.activateDocument",
      "dmt_EditorControl.waitForDocumentReady"],
    "getter": "^pcb_Primitive[A-Za-z]+[.](get|getAll|getAllPrimitiveId)$",
    "instance": "^(getState_[A-Za-z0-9_]+|getCopperRegion|isAsync)$"
  };
  const WS_ID = "fc-eda-bridge";
  const URI = "ws://127.0.0.1:8776";
  const RETRY_MS = 3000;        // retry interval while down
  const OPEN_TIMEOUT_MS = 2500; // register() -> onOpen deadline
  const SILENCE_MS = 12000;     // server pings every 4 s; no traffic for this long = link dead
  const ALLOWED = [/^pcb_/, /^sch_/, /^dmt_/, /^lib_/, /^sys_Message/, /^sys_Dialog/, /^sys_Environment/];

  // State lives on globalThis so menu actions see the live connection even if EasyEDA
  // evaluates this file again for a menu click (0.1.0 showed "idle" while connected).
  const st = globalThis.__fcEdaBridgeState ||
    (globalThis.__fcEdaBridgeState = { phase: "idle", lastRx: 0, lastError: "", openTimer: null, loopTimer: null, connects: 0 });
  const api = () => (typeof eda !== "undefined" ? eda : globalThis.eda);

  function log(msg) {
    try { api().sys_Log.warn("[fc-bridge] " + msg); } catch (e) { try { console.warn("[fc-bridge] " + msg); } catch (e2) {} }
  }

  // ---------- serialization ----------
  function plain(v, depth) {
    depth = depth || 0;
    if (v === null || v === undefined || typeof v !== "object") return typeof v === "function" ? undefined : v;
    if (depth > 12) return "[depth]";
    if (Array.isArray(v)) return v.map((x) => plain(x, depth + 1));
    const out = {};
    let getters = 0;
    let proto = v;
    const seen = {};
    while (proto && proto !== Object.prototype) {
      for (const k of Object.getOwnPropertyNames(proto)) {
        if (seen[k] || !k.startsWith("getState_")) continue;
        seen[k] = 1;
        if (typeof v[k] === "function" && v[k].length === 0) {
          try { out[k.slice(9)] = plain(v[k](), depth + 1); getters++; } catch (e) { out.__error = errText(e); }
        }
      }
      proto = Object.getPrototypeOf(proto);
    }
    if (getters || out.__error) return out;
    for (const k of Object.keys(v)) {
      const x = v[k];
      if (typeof x !== "function") out[k] = plain(x, depth + 1);
    }
    return out;
  }

  // ---------- operations ----------
  // Only the two native netlist APIs can return export text. Never expose a general file reader.
  async function schematicRead(path, args) {
    const before = await context();
    if (before.type !== 1 || !before.pcb || !before.project || !before.session)
      throw new Error("Open a schematic page before querying schematic connectivity");
    const [ns, fn] = path.split(".");
    const e = api();
    const file = path === "sch_ManufactureData.getNetlistFile";
    const text = path === "sch_Netlist.getNetlist";
    let result;
    if (file || (text && typeof e.sch_Netlist?.getNetlist !== "function")) {
      const exporter = e.sch_ManufactureData;
      if (typeof exporter?.getNetlistFile !== "function") throw new Error("schematic export unavailable");
      const data = await exporter.getNetlistFile(...(file ? args : [undefined,args[0]]));
      if (typeof data?.text !== "function") throw new Error("unreadable schematic export");
      result = await data.text();
    } else {
      if (typeof e[ns]?.[fn] !== "function") throw new Error("no such API: " + path);
      result = plain(await e[ns][fn](...args));
    }
    if (!equal(before, await context())) throw new Error("schematic or session changed during read");
    if ((file || text) && (typeof result !== "string" || !result.trim()))
      throw new Error("empty schematic netlist");
    return result;
  }

  function resolve(path) {
    if (typeof path !== "string" || (!POLICY.paths.includes(path) && !new RegExp(POLICY.getter).test(path)))
      throw new Error("unsupported or unsafe call");
    const [ns, fn] = path.split(".");
    if (!ns || !fn || !ALLOWED.some((r) => r.test(ns))) throw new Error("path not allowed: " + path);
    if (ns.startsWith("sch_")) return args => schematicRead(path, args || []);
    const obj = api()[ns];
    if (!obj || typeof obj[fn] !== "function") throw new Error("no such API: " + path);
    return (args) => obj[fn].apply(obj, args || []);
  }

  // Any value of the form {"$call": "ns.fn", "args": [...]} - at top level or nested inside an object or
  // array (e.g. a modify() property bag) - is evaluated inside EasyEDA first and its raw result
  // (e.g. an IPCB_Polygon from pcb_MathPolygon.createPolygon) is passed on unchanged.
  async function resolveValue(a) {
    if (Array.isArray(a)) return resolveArgs(a);
    if (a && typeof a === "object") {
      if (typeof a.$call === "string") {
        const v = await resolve(a.$call)(await resolveArgs(a.args));
        if (v === undefined || v === null) throw new Error(a.$call + " returned nothing (invalid input?)");
        return v;
      }
      const o = Object.create(null);
      for (const k of Object.keys(a)) o[k] = await resolveValue(a[k]);
      return o;
    }
    return a;
  }

  async function resolveArgs(args) {
    const out = [];
    for (const a of args || []) out.push(await resolveValue(a));
    return out;
  }

  // Errors thrown by the EasyEDA API are often plain objects; String() gives "[object Object]".
  function errText(e) {
    if (e && typeof e.message === "string" && e.message) return e.message;
    if (e && typeof e === "object") {
      try { const j = JSON.stringify(e, Object.getOwnPropertyNames(e)); if (j && j !== "{}") return j; } catch (x) {}
      try { return Object.keys(e).map(k => k + "=" + String(e[k])).join(", ") || String(e); } catch (x) {}
    }
    return String(e);
  }

  async function safe(fn) { try { return await fn(); } catch (e) { return { __error: errText(e) }; } }

  async function dumpPcb() {
    const e = api();
    const out = { doc: plain(await safe(() => e.dmt_SelectControl.getCurrentDocumentInfo())) };
    out.lines = plain(await safe(() => e.pcb_PrimitiveLine.getAll()));
    out.arcs = plain(await safe(() => e.pcb_PrimitiveArc.getAll()));
    out.vias = plain(await safe(() => e.pcb_PrimitiveVia.getAll()));
    out.pours = plain(await safe(() => e.pcb_PrimitivePour.getAll()));
    out.fills = plain(await safe(() => e.pcb_PrimitivePoured.getAll()));
    out.freePads = plain(await safe(() => e.pcb_PrimitivePad.getAll()));
    out.nets = plain(await safe(() => e.pcb_Net.getAllNetsName()));
    const comps = await safe(() => e.pcb_PrimitiveComponent.getAll());
    out.components = [];
    if (Array.isArray(comps)) {
      for (const c of comps) {
        const pc = plain(c);
        if (!pc || !pc.PrimitiveId) { out.components.push({__error:"invalid component"}); continue; }
        const id = pc.PrimitiveId;
        pc.pads = plain(await safe(() => e.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)));
        out.components.push(pc);
      }
    } else {
      out.components = plain(comps);
    }
    out.coverage = {};
    for (const key of ["lines","arcs","vias","pours","fills","freePads","nets","components"]) {
      const rows = out[key];
      const bad = invalid(rows) || (Array.isArray(rows) && rows.some(r =>
        key === "nets" ? typeof r !== "string" : !r || !r.PrimitiveId ||
        (key === "components" && !Array.isArray(r.pads))));
      out.coverage[key] = {state: !Array.isArray(rows) ? "error" : bad ? "partial" : "complete"};
      if (!Array.isArray(rows)) {
        out.coverage[key].reason = rows && rows.__error || "invalid section";
        out[key] = [];
      }
    }
    out.teardrops = [];
    out.coverage.teardrops = {state:"unknown", reason:"no verified typed enumeration"};
    return out;
  }

  function invalid(x) {
    return x === "[depth]" || (x && typeof x === "object" &&
      ("__error" in x || Object.values(x).some(invalid)));
  }

  function one(x) { return Array.isArray(x) ? x[0] : x; }

  async function context() {
    const e = api();
    const project = await safe(() => e.dmt_Project.getCurrentProjectInfo());
    const doc = plain(await safe(() => e.dmt_SelectControl.getCurrentDocumentInfo()));
    const parent = doc && doc.parentProjectUuid;
    const projectId = project && project.uuid;
    return {project:parent && projectId && parent !== projectId ? null : parent || projectId,
      pcb:doc && doc.uuid, type:doc && doc.documentType, tab:doc && doc.tabId, session:st.session};
  }

  async function check(expected, deadline, type = 3) {
    const actual = await context();
    if (!actual.project || !actual.pcb || actual.type !== type || !actual.session ||
        st.phase !== "up" || !equal(JSON.parse(JSON.stringify(actual)),expected) ||
        Date.now() >= deadline) throw new Error("expired or changed context: " + JSON.stringify(actual));
  }

  const classes = {lines:"pcb_PrimitiveLine", vias:"pcb_PrimitiveVia", arcs:"pcb_PrimitiveArc", pours:"pcb_PrimitivePour"};
  async function target(step) {
    const cls = api()[classes[step.kind]];
    const obj = await cls.get(step.id);
    const state = obj && JSON.parse(JSON.stringify(plain(obj)));
    if (!state || state.PrimitiveId !== step.id || state.PrimitiveLock !== false ||
        invalid(state) || !equal(state, step.before)) throw new Error("locked, missing or changed target");
    return {cls, obj};
  }

  function equal(a,b) {
    if (a === b) return true;
    return !!a && !!b && typeof a === "object" && typeof b === "object" &&
      Array.isArray(a) === Array.isArray(b) && Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every(k => Object.prototype.hasOwnProperty.call(b,k) && equal(a[k],b[k]));
  }

  async function selection(ids) {
    if (ids === undefined) return;
    const control = api().pcb_SelectControl;
    const rows = control.getAllSelectedPrimitives_PrimitiveId ?
      await control.getAllSelectedPrimitives_PrimitiveId() :
      plain(await control.getSelectedPrimitives()).map(x => x.PrimitiveId);
    if (!Array.isArray(ids) || !ids.length || new Set(ids).size !== ids.length ||
        !Array.isArray(rows) || !equal(rows.slice().sort(), ids.slice().sort()))
      throw new Error("selection changed");
  }

  // Protocol 2 uses expected.pcb for the active document UUID, including a schematic page.
  const textId = x => typeof x === "string" && x.trim().length > 0 && !/[\x00-\x1f]/.test(x);
  const record = x => x && typeof x === "object" && !Array.isArray(x);
  const serialized = x => JSON.parse(JSON.stringify(plain(x)));

  function indexed(rows) {
    if (!Array.isArray(rows) || invalid(rows)) throw new Error("incomplete schematic read");
    const result = Object.create(null);
    for (const row of rows) {
      if (!textId(row?.PrimitiveId) || result[row.PrimitiveId]) throw new Error("missing or duplicate primitive ID");
      result[row.PrimitiveId] = row;
    }
    return result;
  }

  async function sheetState(expected, deadline) {
    await check(expected, deadline, 1);
    const components = indexed(serialized(await api().sch_PrimitiveComponent.getAll()));
    const wires = indexed(serialized(await api().sch_PrimitiveWire.getAll()));
    for (const wire of Object.values(wires)) {
      if (typeof wire.Net !== "string" || !Array.isArray(wire.Line) || !wire.Line.length)
        throw new Error("incomplete wire state");
    }
    const data = JSON.parse(await schematicRead("sch_Netlist.getNetlist", ["EasyEDA"]));
    if (data.projectId !== expected.project || !record(data.components))
      throw new Error("missing or mismatched schematic netlist");
    const pins = Object.create(null);
    for (const part of Object.values(data.components)) {
      const ref = part.props?.Designator;
      if (!textId(ref) || !record(part.pinInfoMap)) throw new Error("incomplete component pin map");
      for (const pin of Object.values(part.pinInfoMap)) {
        const key = JSON.stringify([ref,pin.number]);
        if (!textId(pin.number) || typeof pin.net !== "string" || key in pins)
          throw new Error("invalid or ambiguous pin");
        pins[key] = pin.net;
      }
    }
    await check(expected, deadline, 1);
    return {components,wires,pins};
  }

  function paths(line) {
    return Array.isArray(line[0]) ? line : [line];
  }

  // Native flat Line groups contain consecutive endpoint pairs. A proposed Line
  // is a continuous polyline. Never invent edges between independent pairs.
  function segments(line, observed=false) {
    if (!Array.isArray(line) || !line.length) throw new Error("invalid wire path");
    const result = [];
    for (const path of paths(line)) {
      if (!Array.isArray(path) || path.length < 4 || path.length % 2 || !path.every(Number.isFinite))
        throw new Error("invalid wire path");
      const start = result.length;
      const packed = observed && path===line && path.length%4===0 &&
        !path.some((x,i)=>i%4===0 && x===path[i+2] && path[i+1]===path[i+3]);
      for (let i=2; i<path.length; i+=packed?4:2) {
        const a = path.slice(i-2,i), b = path.slice(i,i+2);
        if (observed && equal(a,b)) continue;
        if ((a[0] === b[0]) === (a[1] === b[1])) throw new Error("use nonzero orthogonal segments");
        result.push(JSON.stringify([a,b].sort()));
      }
      // A point-only native group still occupies a junction.
      if (observed && result.length===start) result.push(JSON.stringify([path.slice(0,2),path.slice(0,2)]));
    }
    return result;
  }

  // Reject implicit junctions and collinear overlaps. Interior crossings are not junctions.
  function checkWirePath(line, wires, net) {
    const proposed = segments(line);
    if (new Set(proposed).size !== proposed.length) throw new Error("repeated wire segment");
    function on([x,y], [[a,b],[c,d]]) {
      return x >= Math.min(a,c) && x <= Math.max(a,c) && y >= Math.min(b,d) && y <= Math.max(b,d);
    }
    function checkPair(a,b,sameNet) {
      for (const [left,right] of [[a,b],[b,a]]) {
        for (const pt of left) {
          if (!on(pt,right)) continue;
          if (!sameNet) throw new Error("wire would touch a different net");
          if (!right.some(end=>equal(pt,end))) throw new Error("split the segment at the requested junction");
        }
      }
      if (equal(a,b)) throw new Error("wire segment already exists");
    }
    const parts = proposed.map(s=>JSON.parse(s));
    for (let i=0; i<parts.length; i++) {
      for (let j=0; j<i; j++) checkPair(parts[i],parts[j],true);
    }
    for (const wire of Object.values(wires)) {
      for (const segment of segments(wire.Line,true)) {
        const existing = JSON.parse(segment);
        for (const part of parts) checkPair(existing,part,wire.Net === net);
      }
    }
  }

  async function schematicPlan(request, deadline = Date.now()+180000) {
    const expected = serialized(await context());
    const baseline = await sheetState(expected, deadline);
    const {components,wires,pins} = baseline;
    const {action} = request;
    if (!textId(action)) throw new Error("missing operation");
    const fields = {
      place:["libraryUuid","uuid","x","y","rotation","mirror","designator","subPart"],
      wire:["net","line"],rename:["old","net"]
    };
    if (!Array.isArray(fields[action]) || Object.keys(request).some(k=>k !== "action" && !fields[action].includes(k)))
      throw new Error("unknown schematic operation or parameter");
    const steps = [];
    const named = net => Object.values(wires).some(w=>w.Net===net) || Object.values(pins).includes(net) ||
      Object.values(components).some(c=>c.Net===net);
    if (action === "place") {
      const {libraryUuid,uuid,x,y,rotation,mirror,designator,subPart} = request;
      if (![libraryUuid,uuid].every(textId) || ![x,y].every(Number.isFinite) ||
          ![0,90,180,270].includes(rotation) || typeof mirror !== "boolean" ||
          (subPart != null && !textId(subPart))) throw new Error("invalid device or placement");
      if (designator != null && (!textId(designator) ||
          Object.values(components).some(c=>c.Designator === designator) ||
          Object.keys(pins).some(k=>JSON.parse(k)[0]===designator)))
        throw new Error("invalid or occupied designator");
      steps.push({action,kind:"component",id:null});
    } else if (action === "wire") {
      if (!textId(request.net) || !Array.isArray(request.line) || !request.line.every(Number.isFinite))
        throw new Error("provide one continuous path and an exact net name");
      checkWirePath(request.line,wires,request.net);
      steps.push({action,kind:"wire",id:null});
    } else if (action === "rename") {
      if (![request.old,request.net].every(textId) || request.old === request.net || named(request.net))
        throw new Error("invalid name or destination net already exists");
      if (Object.values(components).some(c=>c.Net===request.old))
        throw new Error("net controlled by a port or flag requires separate review");
      for (const wire of Object.values(wires)) {
        if (wire.Net !== request.old) continue;
        if (wire.PrimitiveLock || wire.Locked || wire.Lock) throw new Error("locked wire");
        steps.push({action,kind:"wire",id:wire.PrimitiveId});
      }
      steps.sort((a,b)=>a.id.localeCompare(b.id));
      if (!steps.length) throw new Error("no matching wire on active page");
    } else throw new Error("unknown schematic operation");
    const affectedPins = action === "rename" ?
      Object.keys(pins).filter(k=>pins[k]===request.old).sort().map(k=>JSON.parse(k)) : [];
    if (affectedPins.length) {
      const local = new Set(Object.values(components).map(c=>c.Designator));
      if (affectedPins.some(([ref])=>!local.has(ref)))
        throw new Error("rename includes pins outside the active page");
    }
    return {kind:"schematic",expected,request,steps,affectedPins,baseline};
  }

  function verifySheet(before, after, plan, row, final) {
    const r = plan.request;
    const components = {...after.components}, wires = {...after.wires};
    if (r.action === "place") {
      const c = components[row.primitiveId];
      if (!c || before.components[row.primitiveId] || c.Component?.uuid !== (row.localBinding?.uuid ?? r.uuid) ||
          (row.localBinding && (c.Symbol?.uuid!==row.localBinding.symbol || c.Footprint?.uuid!==row.localBinding.footprint)) ||
          c.Component?.libraryUuid !== r.libraryUuid || c.X !== r.x || c.Y !== r.y ||
          c.Rotation !== r.rotation || c.Mirror !== r.mirror ||
          (r.subPart && c.SubPartName !== r.subPart) || (r.designator && r.designator !== c.Designator))
        throw new Error("placement readback mismatch");
      row.designator = c.Designator;
      delete components[row.primitiveId];
    }
    if (!equal(components,before.components)) throw new Error("unexpected component changes");
    if (r.action === "wire") {
      // EasyEDA may merge the new polyline into an existing same-net wire group.
      if (wires[row.primitiveId]?.Net !== r.net) throw new Error("unexpected wire net");
      const separate = source => {
        const other = {}, lines = [];
        for (const [id,w] of Object.entries(source)) {
          if (w.Net === r.net) lines.push(...segments(w.Line,true));
          else other[id] = w;
        }
        return {other,lines};
      };
      const a = separate(before.wires), b = separate(wires);
      if (!equal(a.other,b.other) || !equal([...a.lines,...segments(r.line)].sort(),b.lines.sort()))
        throw new Error("wire geometry or scope mismatch");
    } else {
      const expected = {...before.wires};
      if (r.action === "rename") {
        for (const step of plan.steps) {
          if (wires[step.id]?.Net === r.net) expected[step.id] = {...expected[step.id],Net:r.net};
        }
        if (wires[row.id]?.Net !== r.net || (final && plan.steps.some(s=>wires[s.id]?.Net!==r.net)))
          throw new Error("rename readback mismatch");
      }
      if (!equal(expected,wires)) throw new Error("unexpected wire changes");
    }
    row.pinChanges = [];
    for (const key of new Set([...Object.keys(before.pins),...Object.keys(after.pins)])) {
      const from = before.pins[key], to = after.pins[key], [ref,number] = JSON.parse(key);
      if (from === to) {
        if (final && r.action === "rename" && from === r.old) throw new Error("old net persists in exported pins");
        continue;
      }
      row.pinChanges.push({ref,number,from,to});
      if (r.action === "place" && ref === row.designator && from === undefined && to !== undefined) continue;
      if (r.action === "rename" && from === r.old && to === r.net) continue;
      if (r.action === "wire" && to === r.net && (from === "" || /^\$[0-9]+N/.test(from))) continue;
      throw new Error("unexpected connectivity change");
    }
  }

  async function applySchematic(plan, deadline) {
    const {recovery,...reviewed} = plan;
    const {expected,request:r,steps,affectedPins} = reviewed;
    await check(expected,deadline,1);
    if (!equal(reviewed,await schematicPlan(r,deadline))) throw new Error("stale schematic plan");
    await confirmPlan(JSON.stringify({project:expected.project,page:expected.pcb,tab:expected.tab,
      request:r,steps,affectedPins,recovery},null,1),deadline);
    return executeSchematic(reviewed,deadline);
  }

  // Imported catalog parts get new project-local UUIDs on 4.1. Validate their
  // source against manufacturer, supplier, library, unit and physical pins.
  async function localBinding(live, request, id) {
    if (live.Component?.uuid===request.uuid) return;
    if (!textId(live.Component?.uuid) || live.Component.libraryUuid!==request.libraryUuid ||
        !textId(live.Symbol?.uuid) || !textId(live.Footprint?.uuid))
      throw new Error("unresolved project library binding");
    const e=api(), item=await e.lib_Device.get(request.uuid,request.libraryUuid);
    const props=item?.property, sym=item?.association?.symbol;
    if (item?.uuid!==request.uuid || item.libraryUuid!==request.libraryUuid ||
        !textId(props?.manufacturerId) || !textId(props.manufacturer) ||
        live.ManufacturerId!==props.manufacturerId || live.Manufacturer!==props.manufacturer ||
        !textId(props.supplierId) || live.SupplierId!==props.supplierId ||
        live.Component.name!==item.name || !textId(sym?.uuid) || !textId(sym.libraryUuid) ||
        !Array.isArray(item.subPartNames) || (item.subPartNames.length && !item.subPartNames.includes(live.SubPartName)))
      throw new Error("device attribution failed");
    const geo=await e.lib_Symbol.getGeometry(sym.uuid,sym.libraryUuid,live.SubPartName);
    const actual=serialized(await e.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id));
    if (geo?.uuid!==sym.uuid || !Array.isArray(geo.pins) || !geo.pins.length ||
        !Array.isArray(actual) || actual.length!==geo.pins.length ||
        new Set(actual.map(p=>p.PinNumber)).size!==actual.length ||
        actual.some(p=>!geo.pins.some(q=>q.pinNumber===p.PinNumber && q.pinName===p.PinName)))
      throw new Error("unverified local symbol pins");
    return {uuid:live.Component.uuid,symbol:live.Symbol.uuid,footprint:live.Footprint.uuid};
  }

  async function executeSchematic(reviewed,deadline) {
    const {expected,request:r,steps} = reviewed;
    let prior = reviewed.baseline;
    const report = steps.map(s=>({...s,status:"unattempted"}));
    const component = api().sch_PrimitiveComponent, wire = api().sch_PrimitiveWire;
    for (let i=0; i<steps.length; i++) {
      const row = report[i];
      try {
        if (!equal(prior,await sheetState(expected,deadline))) throw new Error("sheet changed since review");
        await check(expected,deadline,1);
        let obj;
        if (r.action === "rename" && prior.wires[row.id].Net === r.net) {
          // A previous modify can propagate to other approved members of this net.
          obj = prior.wires[row.id];
        } else {
          row.status = "uncertain";
          if (r.action === "place") {
            obj = await component.create({libraryUuid:r.libraryUuid,uuid:r.uuid},r.x,r.y,
              r.subPart ?? undefined,r.rotation,r.mirror);
          } else if (r.action === "wire") {
            obj = await wire.create(r.line,r.net);
          } else {
            obj = await wire.modify(row.id,{net:r.net});
          }
        }
        const id = row.primitiveId = plain(obj)?.PrimitiveId;
        if (!textId(id) || (row.id && row.id !== id)) throw new Error("missing or unexpected result ID");
        await check(expected,deadline,1);
        const cls = r.action === "place" ? component : wire;
        let live = plain(await cls.get(id));
        if (r.action==="place") {
          if (prior.components[id]) throw new Error("reused component ID");
          if (r.designator && live?.Designator!==r.designator && live?.Component?.uuid!==r.uuid) {
            // The first primitive read may still report R? until annotation completes.
            for (let retry=0;retry<8 && live?.Designator!==r.designator;retry++) {
              await new Promise(resolve=>setTimeout(resolve,200));
              await check(expected,deadline,1);
              live=plain(await cls.get(id));
            }
          }
          row.localBinding=await localBinding(live,r,id);
          await check(expected,deadline,1);
        }
        if (live?.PrimitiveId !== id || invalid(live)) throw new Error("primitive readback failed");
        if (r.action === "place" && r.designator && live.Designator !== r.designator) {
          if (prior.components[id] || live.Component?.uuid !== (row.localBinding?.uuid ?? r.uuid) || live.Component?.libraryUuid !== r.libraryUuid ||
              live.X !== r.x || live.Y !== r.y) throw new Error("unexpected placement target");
          await check(expected,deadline,1);
          if (!await component.modify(id,{designator:r.designator})) throw new Error("designator assignment failed");
        }
        const after = await sheetState(expected,deadline);
        verifySheet(prior,after,reviewed,row,i===steps.length-1);
        prior = after;
        row.status = "completed";
      } catch (e) {
        row.error = errText(e);
        break;
      }
    }
    return report;
  }

  // Page discovery is read-only. Canvas access requires a visible, ready document.
  async function inventory() {
    const expected = serialized(await context()), sch = api().dmt_Schematic;
    const parents = await sch.getAllSchematicsInfo();
    const pages = await sch.getAllSchematicPagesInfo();
    if (!Array.isArray(parents) || !Array.isArray(pages) || !pages.length ||
        !expected.project || !expected.session || expected.type !== 1)
      throw new Error("active schematic and complete page inventory required");
    const seen = new Set();
    const result = pages.map(p=>{
      const matches = parents.filter(s=>s.uuid===p.parentSchematicUuid && s.parentProjectUuid===expected.project);
      if (!textId(p.uuid) || seen.has(p.uuid) || !textId(p.name) || matches.length!==1)
        throw new Error("unresolved page or parent");
      seen.add(p.uuid);
      const parent = matches[0];
      return {id:p.uuid,name:p.name,schematic:parent.uuid,schematicName:parent.name,board:parent.parentBoardName || ""};
    }).sort((a,b)=>a.id.localeCompare(b.id));
    const declared = parents.flatMap(s=>Array.isArray(s.page)?s.page:[]);
    if (!seen.has(expected.pcb) || declared.length!==pages.length ||
        new Set(declared.map(p=>p.uuid)).size!==pages.length ||
        parents.some(s=>!Array.isArray(s.page) || s.parentProjectUuid!==expected.project ||
          s.page.some(p=>!result.some(r=>r.id===p.uuid && r.schematic===s.uuid && r.name===p.name)))) throw new Error("incomplete page inventory");
    await check(expected,Date.now()+10000,1);
    return {project:expected.project,session:expected.session,expected,pages:result};
  }

  async function visit(previous, id, deadline, originalTab) {
    await check(previous,deadline,1);
    const ctrl = api().dmt_EditorControl;
    let tab = previous.tab;
    if (previous.pcb !== id || (originalTab && originalTab!==tab)) {
      tab = originalTab || await ctrl.openDocument(id);
      if (!textId(tab)) throw new Error("cannot open planned sheet");
      const now = serialized(await context());
      if (!equal(now,previous) && !(now.tab===tab && now.pcb===id &&
          now.project===previous.project && now.session===previous.session))
        throw new Error("focus changed during navigation");
      if (now.tab!==tab && !await ctrl.activateDocument(tab)) throw new Error("activation failed");
    }
    const next = {...previous,tab,pcb:id};
    if (!textId(tab) || !await ctrl.waitForDocumentReady(tab,Math.min(15000,Math.max(1,deadline-Date.now()))))
      throw new Error("sheet not ready");
    await check(next,deadline,1);
    return next;
  }

  async function box(id) {
    const b = await api().sch_Primitive.getPrimitivesBBox([id]);
    const v = [b?.minX,b?.minY,b?.maxX,b?.maxY];
    if (!v.every(Number.isFinite) || v[0]>v[2] || v[1]>v[3]) throw new Error("missing bounds for "+id);
    return v;
  }

  async function readPage(meta, ctx, deadline) {
    const e = api(), state = await sheetState(ctx,deadline);
    const page = {...meta,components:[],wires:[],ports:[],flags:[],obstacles:[],graphics:[],coverage:"complete",
      annotationCoverage:{Text:"complete",Attribute:"complete",nc:"complete"}};
    for (const [id,c] of Object.entries(state.components)) {
      const {X:x,Y:y,Rotation:rotation,Mirror:mirror,Designator:ref} = c;
      const bounds = await box(id);
      if (c.ComponentType==="sheet") continue;
      if (c.ComponentType==="netport" || c.ComponentType==="netflag") {
        const port = c.ComponentType==="netport";
        const value = port ? c.Direction || c.NetPortDirection || c.OtherProperty?.NetPortDirection :
          c.Identification || c.NetFlagType || c.OtherProperty?.NetFlagType;
        const obj = {id,x,y,net:c.Net,rotation,mirror};
        obj[port?"direction":"flag"] = value || "unknown";
        if (!textId(c.Net)) throw new Error("unidentified port or power flag");
        page[port?"ports":"flags"].push(obj);
        continue;
      }
      if (c.ComponentType==="part" && (![x,y,rotation].every(Number.isFinite) || typeof mirror!=="boolean" ||
          !textId(c.Component?.uuid) || !textId(c.Component?.libraryUuid))) throw new Error("incomplete device or transform: "+id);
      if (c.ComponentType!=="part" || !textId(ref)) {
        if (c.ComponentType!=="nonElectrical_symbol") throw new Error("unresolved component type or reference: "+id);
        page.graphics.push({id,type:c.ComponentType,bounds});
        page.obstacles.push(bounds);
        continue;
      }
      const raw = serialized(await e.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id));
      if (!Array.isArray(raw) || invalid(raw) || !raw.length) throw new Error("pin coverage unavailable: "+ref);
      const pins = raw.map(p=>{
        const number = p.PinNumber, net = state.pins[JSON.stringify([ref,number])];
        if (!textId(number) || ![p.X,p.Y].every(Number.isFinite) ||
            (typeof net!=="string" && p.NoConnected!==true)) throw new Error("unresolved pin "+ref+"."+number);
        // NoConnected is tri-state: a missing or non-boolean value is unknown, never false.
        const nc = typeof p.NoConnected==="boolean" ? p.NoConnected : "unknown";
        if (nc==="unknown") page.annotationCoverage.nc = "partial";
        return {number,name:p.PinName || "",x:p.X,y:p.Y,net:net ?? "",nc};
      }).sort((a,b)=>a.number.localeCompare(b.number));
      const numbers = new Set(pins.map(p=>p.number));
      if (numbers.size!==pins.length || Object.keys(state.pins).some(k=>{
        const [designator,number]=JSON.parse(k);
        return ref===designator && !numbers.has(number);
      })) throw new Error("incomplete or ambiguous physical pin set: "+ref);
      page.components.push({id,ref,x,y,rotation,mirror,bounds,pins,uuid:c.Component?.uuid,
        libraryUuid:c.Component?.libraryUuid,subPart:c.SubPartName,locked:c.PrimitiveLock,group:c.GroupId,
        symbol:c.Symbol?.uuid,footprint:c.Footprint?.uuid,symbolLibrary:c.Symbol?.libraryUuid,
        footprintLibrary:c.Footprint?.libraryUuid,name:c.Name,manufacturer:c.Manufacturer,
        orderCode:c.ManufacturerId,supplier:c.Supplier,supplierId:c.SupplierId,properties:c.OtherProperty,
        bom:c.AddIntoBom,pcb:c.AddIntoPcb});
    }
    for (const [id,w] of Object.entries(state.wires))
      page.wires.push({id,line:w.Line,net:w.Net,locked:w.PrimitiveLock,group:w.GroupId});
    for (const type of ["Text","Bus","Arc","Circle","Polygon","Rectangle","Object","GenericPort","Attribute"]) {
      const cls=e["sch_Primitive"+type];
      let raw;
      if (typeof cls?.getAll==="function") raw=await cls.getAll();
      // GenericPort is a v5 primitive. On v4 net ports are components above.
      else if (type==="GenericPort" && /^4[.]/.test(await e.sys_Environment.getEditorCurrentVersion())) continue;
      else throw new Error("missing "+type+" inventory");
      const objects = indexed(serialized(raw));
      for (const [id,obj] of Object.entries(objects)) {
        // EasyEDA 4.1 regenerates non-drawing attributes on import, including
        // title timestamps. Component properties are read on their owners.
        if (type==="Attribute" && (obj.Visible===false ||
            (obj.X===null && obj.Y===null && obj.KeyVisible==null && obj.ValueVisible==null) ||
            (obj.ValueVisible===false && obj.KeyVisible===false))) continue;
        const bounds = await box(id);
        if (type==="Attribute" && obj.KeyVisible==null && obj.ValueVisible==null &&
            (obj.X==null || obj.Y==null) && bounds.every(v=>v===0)) continue;
        // Native Text state is Content. Unicode and line breaks are kept verbatim.
        const content = obj.Content ?? obj.Text ?? obj.Value;
        const graphic={id,type,bounds,text:content};
        if (type==="Text") {
          if (typeof content!=="string") {
            graphic.text = null;
            page.annotationCoverage.Text = "partial";
          }
          Object.assign(graphic,{x:obj.X,y:obj.Y,rotation:obj.Rotation,style:{color:obj.TextColor,font:obj.FontName,
            size:obj.FontSize,bold:obj.Bold,italic:obj.Italic,underline:obj.UnderLine,align:obj.AlignMode}});
        }
        if (type==="Attribute" && typeof content!=="string" && content!==null) page.annotationCoverage.Attribute = "partial";
        if (type==="Attribute" && textId(obj.ParentPrimitiveId)) {
          graphic.owner=obj.ParentPrimitiveId;
          graphic.key=obj.Key;
        }
        page.graphics.push(graphic);
        page.obstacles.push(bounds);
      }
    }
    for (const key of ["components","wires","ports","flags","graphics"]) page[key].sort((a,b)=>a.id.localeCompare(b.id));
    page.obstacles.sort();
    await check(ctx,deadline,1);
    return serialized(page);
  }

  async function captureProject(deadline) {
    const scan = await inventory(), initial = scan.expected;
    let active = initial;
    const pages = [], errors = [], rules = [];
    for (const meta of scan.pages) {
      active = await visit(active,meta.id,deadline);
      try {
        pages.push(await readPage(meta,active,deadline));
      } catch (e) {
        await check(active,deadline,1);
        errors.push({page:meta.id,error:errText(e)});
        pages.push({...meta,coverage:"partial"});
      }
      if (!rules.some(r=>r.schematic===meta.schematic)) {
        const tree = await safe(()=>schematicRead("sch_Drc.check",[true,false,true]));
        // Native ERC leaves can own optional fields with value undefined.
        // Compare exactly what crossed the JSON transport, including all findings.
        rules.push(serialized({schematic:meta.schematic,tree}));
      }
    }
    await visit(active,initial.pcb,deadline,initial.tab);
    if (!equal(scan,await inventory())) throw new Error("project changed during scan");
    return {...scan,pages,errors,rules,coverage:errors.length?"partial":"complete"};
  }

  // One reviewed operation list, consumed in order. Never accept replacement steps
  // from a continuation request. Loss of the session invalidates the run.
  let pendingRun;
  async function beginRun(plan,deadline) {
    pendingRun = undefined;
    const {expected,steps,baseline,recovery,runId,mode} = plan;
    await check(expected,deadline,1);
    if (!/^[a-f0-9]{32}$/.test(runId) || !["working-copy","transfer","local"].includes(mode) ||
        !Array.isArray(baseline) || !baseline.length || baseline.some(p=>p.coverage!=="complete"))
      throw new Error("invalid project scope");
    if (mode==="local" && (steps.length!==1 || steps[0].action!=="wire"))
      throw new Error("complex edits require a verified copy");
    const pages = new Set(baseline.map(p=>p.id));
    for (const step of steps) {
      if (!textId(step.page)) throw new Error("missing page");
      if (step.action==="create-page") {
        if (pages.has(step.page) || !textId(step.name) || !baseline.some(p=>p.schematic===step.schematic))
          throw new Error("invalid new sheet");
        pages.add(step.page);
      } else if (!pages.has(step.page)) throw new Error("unplanned page");
      else if (step.action==="wire") {
        if (![step.from,step.to,step.net].every(textId)) throw new Error("missing wire endpoints");
        segments(step.line);
      } else if (step.action==="place") {
        if (![step.libraryUuid,step.uuid,step.designator].every(textId) || !Array.isArray(step.pins) ||
            !step.pins.length || ![step.x,step.y].every(Number.isFinite)) throw new Error("invalid device");
      } else if (step.action==="port" || step.action==="flag") {
        if (!textId(step.net) || ![step.x,step.y].every(Number.isFinite) ||
            (step.action==="port" ? !["IN","OUT","BI"].includes(step.direction) :
              !["Power","Ground","AnalogGround","ProtectGround"].includes(step.flag))) throw new Error("invalid port or flag");
      } else throw new Error("unsupported operation");
    }
    const required = {
      "create-page":["dmt_Schematic.createSchematicPage","dmt_Schematic.modifySchematicPageName",
                     "dmt_EditorControl.openDocument","dmt_EditorControl.activateDocument"],
      port:["sch_PrimitiveComponent.createNetPort"], flag:["sch_PrimitiveComponent.createNetFlag"],
      place:["sch_PrimitiveComponent.create","sch_PrimitiveComponent.modify","sch_PrimitiveComponent.get"],
      wire:["sch_PrimitiveWire.create","sch_PrimitiveWire.get"]
    };
    for (const step of steps) for (const path of required[step.action]) {
      const [ns,fn] = path.split(".");
      if (typeof api()[ns]?.[fn]!=="function") throw new Error("missing editor capability: "+path);
    }
    const original = await captureProject(deadline);
    if (!equal(original.rules,plan.rules)) throw new Error("electrical checks changed since review");
    if (!equal(original.pages,baseline) || !equal(original.expected,expected) || original.coverage!=="complete")
      throw new Error("reviewed project changed");
    const prompt = JSON.stringify({mode,project:expected.project,tab:expected.tab,recovery,steps},null,1);
    await confirmPlan(prompt,deadline);
    const current = await captureProject(deadline);
    if (!equal(original,current)) throw new Error("project changed during approval");
    pendingRun = {runId,steps,expected,initial:expected,index:0,deadline,aliases:new Map(),
      pages:new Map(current.pages.map(p=>[p.id,p]))};
    return {runId,approved:true};
  }

  function terminal(page, endpoint) {
    const matches = [];
    for (const part of page.components) for (const pin of part.pins)
      if (part.ref+"."+pin.number===endpoint) matches.push(pin);
    if (matches.length!==1 || matches[0].nc) throw new Error("unresolved or NC endpoint: "+endpoint);
    return matches[0];
  }

  async function stepOnPage(run,step,meta,deadline) {
    const ctx = run.expected = await visit(run.expected,meta.id,deadline);
    const {components,wires,ports,flags,obstacles,graphics,coverage,...identity} = meta;
    const before = await readPage(identity,ctx,deadline);
    if (!equal(meta,before)) throw new Error("page changed before write");
    const {action,net,x,y,rotation=0,mirror=false} = step;
    const cls = api().sch_PrimitiveComponent;
    const baseline = await sheetState(ctx,deadline);
    const row = {action,id:null,status:"uncertain"};
    if (action==="port" || action==="flag") {
      await check(ctx,deadline,1);
      const obj = action==="port" ? await cls.createNetPort(step.direction,net,x,y,rotation,mirror)
        : await cls.createNetFlag(step.flag,net,x,y,rotation,mirror);
      row.primitiveId = plain(obj)?.PrimitiveId;
      if (!textId(row.primitiveId) || baseline.components[row.primitiveId]) throw new Error("unconfirmed port or flag");
      const updated = await sheetState(ctx,deadline);
      const added = updated.components[row.primitiveId];
      if (!added || added.Net!==net || added.X!==x || added.Y!==y ||
          added.ComponentType!==(action==="port"?"netport":"netflag")) throw new Error("port or flag readback failed");
      delete updated.components[row.primitiveId];
      for (const part of meta.components) for (const pin of part.pins) {
        const key = JSON.stringify([part.ref,pin.number]);
        if (pin.x===x && pin.y===y && !pin.nc && baseline.pins[key]==="" && updated.pins[key]===net)
          baseline.pins[key] = net;
      }
      if (!equal(updated,baseline)) throw new Error("unexpected connectivity or geometry after port creation");
    } else {
      if (action==="wire") {
        for (const [endpoint,pt] of [[step.from,step.line.slice(0,2)],[step.to,step.line.slice(-2)]]) {
          const pin = terminal(meta,endpoint);
          if (!equal(pt,[pin.x,pin.y]) || (pin.net && pin.net!==net))
            throw new Error("endpoint or net mismatch: "+endpoint);
        }
      }
      const request = action==="wire" ? {action,line:step.line,net} : {action,x,y,rotation,mirror,
        designator:step.designator,libraryUuid:step.libraryUuid,uuid:step.uuid,subPart:step.subPart};
      const onePlan = await schematicPlan(request,deadline);
      if (!equal(onePlan.baseline,baseline) || !equal(onePlan.expected,ctx)) throw new Error("stale edit target");
      const [result] = await executeSchematic(onePlan,deadline);
      if (result.status!=="completed") throw new Error(result.error || "unconfirmed edit");
      Object.assign(row,result);
    }
    const after = await readPage(identity,ctx,deadline);
    if (action==="wire") {
      if (terminal(after,step.from).net!==net || terminal(after,step.to).net!==net ||
          row.pinChanges.some(p=>![step.from,step.to].includes(p.ref+"."+p.number)))
        throw new Error("wire did not connect exactly the reviewed pins");
    }
    if (action==="place") {
      const part = after.components.find(c=>c.id===row.primitiveId);
      if (!part || (step.symbol && (row.localBinding?.symbol ?? step.symbol)!==part.symbol) ||
          (step.footprint && (row.localBinding?.footprint ?? step.footprint)!==part.footprint) ||
          !equal(step.bounds,part.bounds) || part.pins.length!==step.pins.length ||
          step.pins.some(p=>!part.pins.some(q=>q.number===p.number && q.x===p.x && q.y===p.y && q.nc===!!p.nc)))
        throw new Error("placed pin geometry differs from plan");
    }
    if (action==="port" || action==="flag") {
      const marker = after[action==="port"?"ports":"flags"].find(p=>p.id===row.primitiveId);
      const field = action==="port"?"direction":"flag";
      if (!marker || marker[field]!==step[field] || marker.rotation!==rotation || marker.mirror!==mirror)
        throw new Error("marker type or transform not verified");
    }
    const preserved=after.graphics.filter(g=>!(g.type==="Attribute" && g.owner===row.primitiveId &&
      !meta.graphics.some(old=>old.id===g.id) && (action!=="wire" || g.text===net)));
    if (!equal(meta.graphics,preserved)) throw new Error("unexpected graphics change");
    run.pages.set(meta.id,after);
    return {...row,status:"completed",page:meta.id};
  }

  async function advanceRun(command,deadline) {
    const run = pendingRun;
    pendingRun = undefined;
    if (!run || run.runId!==command.runId || run.index!==command.index)
      throw new Error("expired or out-of-order project step");
    deadline = Math.min(deadline,run.deadline);
    await check(run.expected,deadline,1);
    const latest = await captureProject(deadline);
    if (latest.coverage!=="complete" || latest.pages.length!==run.pages.size ||
        latest.pages.some(page=>!equal(page,run.pages.get(page.id))))
      throw new Error("project changed before step");
    const step = run.steps[run.index];
    let row;
    if (step.action==="create-page") {
      const sch = api().dmt_Schematic;
      const id = await sch.createSchematicPage(step.schematic);
      if (!textId(id) || run.pages.has(id)) throw new Error("unconfirmed sheet creation");
      const actual = serialized(await context());
      if (actual.pcb===id && actual.session===run.expected.session && actual.project===run.expected.project)
        run.expected = actual;
      await check(run.expected,deadline,1);
      const created = (await inventory()).pages.find(p=>p.id===id);
      if (!created || created.schematic!==step.schematic) throw new Error("unexpected sheet parent");
      if (created.name!==step.name) {
        await check(run.expected,deadline,1);
        if (!await sch.modifySchematicPageName(id,step.name)) throw new Error("could not name new sheet");
      }
      const page = (await inventory()).pages.find(p=>p.id===id);
      if (page?.name!==step.name) throw new Error("sheet name mismatch");
      run.expected = await visit(run.expected,id,deadline);
      const empty = await readPage(page,run.expected,deadline);
      if (empty.components.length || empty.wires.length || empty.ports.length || empty.flags.length)
        throw new Error("new sheet is not empty");
      run.pages.set(id,empty);
      run.aliases.set(step.page,id);
      row = {action:step.action,page:id,status:"completed"};
    } else {
      const id = run.aliases.get(step.page) || step.page;
      row = await stepOnPage(run,step,run.pages.get(id),deadline);
    }
    run.index++;
    if (run.index===run.steps.length) {
      await visit(run.expected,run.initial.pcb,deadline,run.initial.tab);
    } else pendingRun = run;
    return row;
  }

  async function confirmPlan(prompt, deadline) {
    const confirmed = await new Promise(resolve => {
      const timer = setTimeout(() => resolve(false), Math.max(0,deadline-Date.now()));
      api().sys_Dialog.showConfirmationMessage(prompt, "Review FC Bridge changes", "Apply once", "Cancel",
        answer => {clearTimeout(timer); resolve(answer);});
    });
    if (confirmed !== true) throw new Error("not approved");
  }

  async function applyPlan(plan, deadline) {
    if (plan.kind==="project-next" && Number.isFinite(deadline)) return advanceRun(plan,deadline);
    pendingRun = undefined;
    const {steps, expected, selected} = plan;
    if (!plan.recovery || typeof plan.recovery.file !== "string" ||
        !/^[a-f0-9]{64}$/.test(plan.recovery.sha256)) throw new Error("invalid recovery reference");
    if (!Array.isArray(steps) || !steps.length || !plan.recovery || !Number.isFinite(deadline))
      throw new Error("missing scope or recovery point");
    if (plan.kind === "project-begin") return beginRun(plan,deadline);
    if (plan.kind === "schematic") return applySchematic(plan, deadline);
    if (plan.kind === "sheet-edit") return applySheetEdit(plan, deadline);
    await check(expected, deadline);
    const ids = new Set();
    const preview = [];
    for (const step of steps) {
      if (!Object.prototype.hasOwnProperty.call(classes,step.kind) || typeof step.id !== "string" || !step.id ||
          !["retag","repour"].includes(step.action) || ids.has(step.action + ":" + step.id) ||
          (step.action === "repour" ? step.kind !== "pours" : typeof step.net !== "string" || !step.net))
        throw new Error("invalid plan step");
      ids.add(step.action + ":" + step.id);
      preview.push([step.action,step.kind,step.id,step.before.Net,step.net,step.before.Layer]);
    }
    if (selected && !equal([...new Set(steps.map(s=>s.id))].sort(),selected.slice().sort()))
      throw new Error("selection outside plan");
    await selection(selected);
    const prompt = JSON.stringify({expected, recovery:plan.recovery, evidence:plan.evidence,
      columns:["action","kind","id","old net","new net","layer"], operations:preview},null,1);
    await confirmPlan(prompt,deadline);
    // Validate all initial targets before changing any. A pour may be retagged first.
    const checked = new Set();
    for (const step of steps) {
      if (!checked.has(step.id)) await target(step);
      checked.add(step.id);
    }
    await selection(selected);
    await check(expected,deadline);
    const report = steps.map(({action,kind,id}) => ({action,kind,id,status:"unattempted"}));
    for (let i=0; i<steps.length; i++) {
      const step = steps[i], row = report[i];
      try {
        await check(expected,deadline);
        const {cls,obj} = await target(step);
        await selection(selected);
        await check(expected,deadline);
        row.status = "uncertain";
        if (step.action === "retag") {
          await cls.modify(step.id,{net:step.net});
          await check(expected,deadline);
          const after = plain(await cls.get(step.id));
          if (!after || after.PrimitiveId !== step.id || after.Net !== step.net)
            throw new Error("net readback failed");
          row.after = after.Net;
        } else {
          const fill = await obj.rebuildCopperRegion();
          if (!fill) throw new Error("fill not confirmed");
          await check(expected,deadline);
          const readback = plain(await obj.getCopperRegion());
          if (!readback || readback.PourPrimitiveId !== step.id || invalid(readback))
            throw new Error("fill readback failed");
        }
        await check(expected,deadline);
        row.status = "completed";
      } catch (e) {
        row.error = errText(e);
        break;
      }
    }
    return report;
  }

  // ---------- rc.6 read operations ----------
  const ser = x => x === undefined ? undefined : serialized(x);
  const omit = (obj, key) => { const out = {...obj}; delete out[key]; return out; };

  // Sheet state for guarded edits: sheetState plus part pin rows and Text primitives.
  async function editState(expected, deadline) {
    const base = await sheetState(expected, deadline), e = api();
    const pinRows = Object.create(null), coverage = {texts:"complete", pinRows:"complete", nc:"complete"};
    for (const [id,c] of Object.entries(base.components)) {
      if (c.ComponentType !== "part") continue;
      const rows = ser(await safe(() => e.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id)));
      if (!Array.isArray(rows) || invalid(rows)) {
        coverage.pinRows = coverage.nc = "partial";
        continue;
      }
      pinRows[id] = rows;
      // Rows are kept verbatim; a non-boolean NoConnected is unknown, never false.
      if (rows.some(r => typeof r?.NoConnected !== "boolean")) coverage.nc = "partial";
    }
    let texts = Object.create(null);
    if (typeof e.sch_PrimitiveText?.getAll !== "function") coverage.texts = "unavailable";
    else {
      try { texts = indexed(ser(await e.sch_PrimitiveText.getAll())); }
      catch (err) { texts = Object.create(null); coverage.texts = "unavailable"; }
    }
    await check(expected, deadline, 1);
    return {components:base.components, wires:base.wires, pins:base.pins, pinRows, texts, coverage};
  }

  async function sheetStateOp() {
    const expected = serialized(await context());
    if (expected.type !== 1 || !expected.project || !expected.session)
      throw new Error("Open a schematic page before reading sheet state");
    return {context:expected, ...await editState(expected, Date.now()+120000)};
  }

  function splitScreenTabs(tree) {
    if (!record(tree)) throw new Error("no editor split-screen tree");
    const rows = [];
    const walk = node => {
      if (!record(node)) throw new Error("invalid split-screen node");
      for (const t of Array.isArray(node.tabs) ? node.tabs : [])
        rows.push({tabId:t?.tabId ?? null, title:t?.title ?? null, documentType:t?.documentType ?? null, splitScreenId:node.id ?? null});
      for (const child of Array.isArray(node.children) ? node.children : []) walk(child);
    };
    walk(tree);
    return rows;
  }

  // Read-only project, board, document and tab inventory. Never navigates.
  async function boardInventory() {
    const e = api(), live = serialized(await context());
    const info = ser(await safe(() => e.dmt_Project.getCurrentProjectInfo()));
    const uuid = textId(info?.uuid) ? info.uuid : null;
    const project = {uuid, name:info?.friendlyName ?? info?.name ?? null};
    const list = d => { if (!Array.isArray(d)) throw new Error("invalid list"); return d; };
    async function section(path, rowsOf, owned) {
      const [ns,fn] = path.split(".");
      if (typeof e[ns]?.[fn] !== "function") return {state:"unavailable", rows:[], reason:"missing "+path};
      const raw = ser(await safe(() => e[ns][fn]()));
      if (raw && raw.__error) return {state:"error", rows:[], reason:raw.__error};
      let rows;
      try { rows = rowsOf(raw); } catch (err) { return {state:"error", rows:[], reason:errText(err)}; }
      const foreign = owned ? raw.filter(x => !uuid || x?.parentProjectUuid !== uuid).length : 0;
      return foreign ? {state:"error", rows, reason:foreign+" row(s) outside the current project"} : {state:"complete", rows};
    }
    const boards = await section("dmt_Board.getAllBoardsInfo", d => list(d).map(b =>
      ({name:b?.name ?? null, schematic:b?.schematic?.uuid ?? null, pcb:b?.pcb?.uuid ?? null})), true);
    const pcbs = await section("dmt_Pcb.getAllPcbsInfo", d => list(d).map(p => ({uuid:p?.uuid ?? null, name:p?.name ?? null,
      parentBoardName:p?.parentBoardName ?? null, parentProjectUuid:p?.parentProjectUuid ?? null})), true);
    const schematics = await section("dmt_Schematic.getAllSchematicsInfo", d => list(d).map(s => {
      if (!Array.isArray(s?.page)) throw new Error("incomplete schematic page list");
      return {uuid:s.uuid ?? null, name:s.name ?? null, parentBoardName:s.parentBoardName ?? null,
        pages:s.page.map(p => ({uuid:p?.uuid ?? null, name:p?.name ?? null}))};
    }), true);
    const tabs = await section("dmt_EditorControl.getSplitScreenTree", splitScreenTabs, false);
    tabs.active = live.tab ?? null;
    if (!equal(live, serialized(await context()))) throw new Error("document changed during board_inventory");
    return {project, session:live.session, live, boards, pcbs, schematics, tabs};
  }

  function netlistParams(format = "EasyEDA", timeoutMs = 60000) {
    if (!textId(format) || !Number.isInteger(timeoutMs) || timeoutMs < 1000 || timeoutMs > 600000)
      throw new Error("invalid netlist format or timeoutMs (1000..600000)");
    return {format, timeoutMs};
  }

  // Bounded native netlist export. Timeout, empty, invalid and error stay distinct.
  // A timed-out native export may keep running inside the editor.
  async function boundedNetlist(format, timeoutMs) {
    const net = api().pcb_Net, start = Date.now();
    if (typeof net?.getNetlist !== "function") return {state:"error", elapsedMs:0, error:"pcb_Net.getNetlist unavailable"};
    let timer;
    const expired = new Promise(resolve => { timer = setTimeout(() => resolve({timeout:true}), timeoutMs); });
    const native = (async () => net.getNetlist(format))().then(value => ({value}), err => ({error:errText(err)}));
    const outcome = await Promise.race([native, expired]);
    clearTimeout(timer);
    const elapsedMs = Date.now() - start;
    if (outcome.timeout) return {state:"timeout", elapsedMs, error:"no netlist within "+timeoutMs+" ms"};
    if ("error" in outcome) return {state:"error", elapsedMs, error:outcome.error};
    if (typeof outcome.value !== "string")
      return {state:"invalid", elapsedMs, error:"netlist is "+(outcome.value === null ? "null" : typeof outcome.value)};
    if (!outcome.value.trim()) return {state:"empty", elapsedMs};
    return {state:"complete", elapsedMs, text:outcome.value};
  }

  async function pcbNetlist(p) {
    const {format, timeoutMs} = netlistParams(p?.format, p?.timeoutMs);
    const before = serialized(await context());
    if (before.type !== 3 || !before.project || !before.session) throw new Error("Open a PCB document before reading its netlist");
    const result = await boundedNetlist(format, timeoutMs);
    if (!equal(before, serialized(await context()))) throw new Error("document changed during pcb_netlist");
    return {context:before, format, ...result};
  }

  async function navigate(name, ...args) {
    const path = "dmt_EditorControl."+name;
    if (!POLICY.scopedNavigation.includes(path)) throw new Error("navigation outside scopedNavigation: "+path);
    const ctrl = api().dmt_EditorControl;
    if (typeof ctrl?.[name] !== "function") throw new Error("missing editor capability: "+path);
    return ctrl[name](...args);
  }

  // Open one PCB of the current project, read it and return to the prior tab.
  // Never saves, syncs or closes tabs. Save or sync prompts are inferred from readiness and focus.
  async function pcbScopedRead(p) {
    p = p || {};
    const {project, pcb} = p, include = p.include ?? ["dump"], readyTimeoutMs = p.readyTimeoutMs ?? 30000;
    if (![project,pcb].every(textId) || !Array.isArray(include) || !include.length ||
        new Set(include).size !== include.length || include.some(x => !["dump","netlist"].includes(x)))
      throw new Error("invalid scoped read request");
    if (!Number.isInteger(readyTimeoutMs) || readyTimeoutMs < 1 || readyTimeoutMs > 60000)
      throw new Error("invalid readyTimeoutMs (1..60000)");
    const net = include.includes("netlist") ? netlistParams(p.netlistFormat, p.netlistTimeoutMs) : null;
    const prior = serialized(await context());
    if (prior.project !== project || !prior.session) throw new Error("active project does not match the requested project");
    const listing = typeof api().dmt_Pcb?.getAllPcbsInfo === "function" ? ser(await api().dmt_Pcb.getAllPcbsInfo()) : null;
    const owned = Array.isArray(listing) ? listing.filter(r => r?.uuid === pcb && r.parentProjectUuid === project) : [];
    if (owned.length !== 1) throw new Error("PCB not in current project");
    const result = {project, pcb, prior, opened:false, restored:null, stopped:null};
    const drift = now => now.project !== project || now.session !== prior.session ? "project_changed" : "focus_changed";
    let navigated = false, failure;
    try {
      let current = prior;
      if (prior.pcb !== pcb || prior.type !== 3) {
        navigated = true;
        const tab = await navigate("openDocument", pcb);
        if (!textId(tab)) result.stopped = "open_failed";
        else {
          result.opened = true;
          if (await navigate("waitForDocumentReady", tab, readyTimeoutMs) !== true) result.stopped = "not_ready_or_prompt";
          else {
            const now = serialized(await context());
            if (now.type !== 3 || now.pcb !== pcb || now.project !== project || now.session !== prior.session)
              result.stopped = drift(now);
            else current = now;
          }
        }
      }
      for (const part of result.stopped ? [] : include) {
        if (part === "dump") result.dump = {...await dumpPcb(), context:current};
        else result.netlist = {context:current, format:net.format, ...await boundedNetlist(net.format, net.timeoutMs)};
        const now = serialized(await context());
        if (!equal(now, current)) {
          delete result[part];
          result.stopped = drift(now);
          break;
        }
      }
    } catch (err) { failure = err; }
    if (navigated) {
      try {
        if (!equal(serialized(await context()), prior)) {
          if (!textId(prior.tab)) throw new Error("no prior tab");
          await navigate("activateDocument", prior.tab);
        }
        result.restored = equal(serialized(await context()), prior);
      } catch (err) {
        result.restored = false;
        result.restoreError = errText(err);
      }
    }
    if (failure) throw new Error(errText(failure)+"; prior tab restored: "+result.restored);
    return result;
  }

  // ---------- guarded sheet-edit executor ----------
  // Python builds the plan. The extension accepts only this closed set of step ops.
  const SHEET_EDITS = ["text-replace","nc-wire","wire-split","device-replace","footprint-bind"];
  const STEP_FIELDS = {
    "text.modify":["op","id","before","set"],
    "pin.noConnect":["op","id","component","ref","number","before","set"],
    "wire.create":["op","line","net","allowContacts"],
    "wire.modify":["op","id","before","set"],
    "wire.delete":["op","id","before"],
    "component.modify":["op","id","before","set","acceptReassignedFootprint"]
  };
  const OPTIONAL_FIELDS = {"component.modify":["acceptReassignedFootprint"]};
  const STEP_WRITES = {"text.modify":"sch_PrimitiveText.modify", "pin.noConnect":"sch_PrimitivePin.modify",
    "wire.create":"sch_PrimitiveWire.create", "wire.modify":"sch_PrimitiveWire.modify",
    "wire.delete":"sch_PrimitiveWire.delete", "component.modify":"sch_PrimitiveComponent.modify"};
  const STEP_READS = {"text.modify":["sch_PrimitiveText.get"],
    "pin.noConnect":["sch_PrimitiveComponent.getAllPinsByPrimitiveId"],
    "wire.create":["sch_PrimitiveWire.get","sch_PrimitiveWire.getAll"], "wire.modify":["sch_PrimitiveWire.get"],
    "wire.delete":["sch_PrimitiveWire.get"], "component.modify":["sch_PrimitiveComponent.get"]};
  const COMPONENT_SET = {manufacturer:"Manufacturer", manufacturerId:"ManufacturerId", supplier:"Supplier",
    supplierId:"SupplierId", name:"Name", footprint:"Footprint"};
  const PRESERVED = ["Designator","UniqueId","X","Y","Rotation","Mirror","AddIntoBom","AddIntoPcb","Symbol",
    "SubPartName","Component","PrimitiveLock","GroupId"];
  const PLAN_KEYS = ["kind","format","edit","expected","request","baseline","steps","expect","review","recovery"];
  const BASELINE_KEYS = ["components","wires","pins","pinRows","texts","coverage"];
  const own = (o,k) => Object.prototype.hasOwnProperty.call(o,k);
  const exactKeys = (o, keys, optional = []) => record(o) && Object.keys(o).every(k => keys.includes(k)) &&
    keys.every(k => optional.includes(k) || own(o,k));
  const point = p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite);
  const flatLine = l => Array.isArray(l) && l.length >= 4 && l.length % 2 === 0 && l.every(Number.isFinite);
  const anyLine = l => flatLine(l) || (Array.isArray(l) && l.length > 0 && l.every(flatLine));
  const samePoint = (a,b) => a[0] === b[0] && a[1] === b[1];
  const pinKey = k => { try { const v = JSON.parse(k); return Array.isArray(v) && v.length === 2 && v.every(textId); } catch (e) { return false; } };

  // Same normalisation as Python: number, x, y, width, height, rotation, sorted layerIds; sorted by (number, x, y).
  function normPads(pads) {
    if (!Array.isArray(pads) || !pads.length) throw new Error("missing footprint pads");
    return pads.map(p => {
      const number = p?.number ?? p?.padNumber;
      const row = {number, x:p?.x, y:p?.y, width:p?.width, height:p?.height, rotation:p?.rotation,
        layerIds:Array.isArray(p?.layerIds) ? p.layerIds.slice().sort((a,b) => a-b) : null};
      if (typeof number !== "string" || ![row.x,row.y,row.width,row.height,row.rotation].every(Number.isFinite) ||
          !row.layerIds || !row.layerIds.every(Number.isFinite)) throw new Error("incomplete footprint pad");
      return row;
    }).sort((a,b) => a.number < b.number ? -1 : a.number > b.number ? 1 : a.x - b.x || a.y - b.y);
  }

  function validateSheetEdit(plan) {
    if (!exactKeys(plan, PLAN_KEYS) || plan.format !== 1 || !SHEET_EDITS.includes(plan.edit) ||
        !record(plan.expected) || plan.expected.type !== 1 || !record(plan.request) || !record(plan.review) ||
        !exactKeys(plan.baseline, BASELINE_KEYS) || !Array.isArray(plan.steps) || !plan.steps.length)
      throw new Error("invalid sheet-edit plan structure");
    const expect = plan.expect;
    if (!exactKeys(expect, ["pins","groups","unchanged"], ["pins","groups"]) || expect.unchanged !== "all-other" ||
        (expect.pins !== undefined && !record(expect.pins)) || (expect.groups !== undefined && !Array.isArray(expect.groups)))
      throw new Error("invalid sheet-edit expectations");
    for (const [key,rule] of Object.entries(expect.pins || {})) {
      const forms = record(rule) ? Object.keys(rule) : [];
      if (!pinKey(key) || forms.length !== 1 || !["sameAs","net","notSameAs"].includes(forms[0]) ||
          typeof rule[forms[0]] !== "string" || (forms[0] !== "net" && !pinKey(rule[forms[0]])))
        throw new Error("invalid pin expectation "+key);
    }
    const grouped = new Set();
    for (const group of expect.groups || []) {
      if (!Array.isArray(group) || !group.length || group.some(k => !pinKey(k) || grouped.has(k)))
        throw new Error("invalid pin group");
      group.forEach(k => grouped.add(k));
    }
    const targets = new Set();
    plan.steps.forEach((step,i) => {
      const fields = STEP_FIELDS[step?.op];
      const refuse = why => new Error("refused step "+i+": "+why);
      if (!fields) throw refuse("unknown op");
      if (!exactKeys(step, fields, OPTIONAL_FIELDS[step.op] || [])) throw refuse("unexpected or missing field");
      if (step.op !== "wire.create") {
        if (!textId(step.id) || targets.has(step.id)) throw refuse("missing or repeated target");
        targets.add(step.id);
        if (!record(step.before) || step.before.PrimitiveId !== step.id) throw refuse("missing prior state");
      }
      const {set} = step;
      if (step.op === "text.modify") {
        if (!exactKeys(set,["content"]) || typeof set.content !== "string" || set.content.includes("\x00"))
          throw refuse("invalid text content");
      } else if (step.op === "pin.noConnect") {
        if (!exactKeys(set,["noConnected"]) || set.noConnected !== false || ![step.component,step.ref,step.number].every(textId) ||
            step.before.PinNumber !== step.number) throw refuse("invalid pin target");
      } else if (step.op === "wire.create") {
        if (!flatLine(step.line) || !(step.net === null || typeof step.net === "string") ||
            !Array.isArray(step.allowContacts) || !step.allowContacts.every(point)) throw refuse("invalid wire");
        segments(step.line);
      } else if (step.op === "wire.modify") {
        if (!exactKeys(set,["line"]) || !anyLine(set.line)) throw refuse("invalid wire geometry");
        segments(set.line);
      } else if (step.op === "component.modify") {
        const keys = record(set) ? Object.keys(set) : [];
        if (!keys.length || keys.some(k => !own(COMPONENT_SET,k)) ||
            keys.some(k => k === "footprint" ? !exactKeys(set.footprint,["uuid","libraryUuid"]) ||
              !textId(set.footprint.uuid) || !textId(set.footprint.libraryUuid) : typeof set[k] !== "string"))
          throw refuse("invalid component fields");
        const accept = step.acceptReassignedFootprint;
        if (accept !== undefined) {
          if (!exactKeys(accept,["libraryUuid","pads"]) || !set.footprint || accept.libraryUuid !== set.footprint.libraryUuid)
            throw refuse("invalid reassigned footprint acceptance");
          normPads(accept.pads);
        }
      }
      const write = STEP_WRITES[step.op];
      if (!POLICY.guarded.includes(write)) throw refuse("write path not guarded");
      for (const path of [write, ...STEP_READS[step.op]]) {
        const [ns,fn] = path.split(".");
        if (typeof api()[ns]?.[fn] !== "function") throw refuse("missing editor capability "+path);
      }
    });
  }

  // Proposed wire contacts. A proposed vertex on an existing wire, or an existing vertex on a proposed
  // segment, is allowed only at an allowContacts point that is a vertex of both. Interior crossings
  // never connect and are only recorded. Net names never relax this check.
  function checkContacts(line, wires, allowContacts) {
    const proposed = segments(line).map(s => JSON.parse(s));
    if (new Set(proposed.map(s => JSON.stringify(s))).size !== proposed.length) throw new Error("repeated wire segment");
    const vertices = [];
    for (let i = 0; i < line.length; i += 2) vertices.push([line[i],line[i+1]]);
    const allowed = pt => allowContacts.some(a => samePoint(a,pt));
    const on = ([x,y],[[a,b],[c,d]]) => x >= Math.min(a,c) && x <= Math.max(a,c) && y >= Math.min(b,d) && y <= Math.max(b,d);
    const crossings = [], contacts = [];
    for (const [id,wire] of Object.entries(wires)) {
      const existing = segments(wire.Line, !wire.planned).map(s => JSON.parse(s));
      const ends = existing.flat();
      const isEnd = pt => ends.some(e => samePoint(e,pt));
      for (const seg of existing) {
        for (const pt of vertices) {
          if (!on(pt,seg)) continue;
          if (!allowed(pt) || !isEnd(pt)) throw new Error("unintended contact at "+pt.join(",")+" with wire "+id);
          if (!contacts.some(c => samePoint(c,pt))) contacts.push(pt);
        }
        for (const pt of seg) for (const part of proposed) {
          if (!on(pt,part)) continue;
          if (!allowed(pt) || !vertices.some(v => samePoint(v,pt)))
            throw new Error("unintended contact at "+pt.join(",")+" with wire "+id);
        }
        for (const part of proposed) {
          const [h,v] = seg[0][1] === seg[1][1] ? [seg,part] : [part,seg];
          if (h[0][1] !== h[1][1] || v[0][0] !== v[1][0] || samePoint(h[0],h[1]) || samePoint(v[0],v[1])) continue;
          const x = v[0][0], y = h[0][1];
          if (on([x,y],h) && on([x,y],v) && !contacts.some(c => samePoint(c,[x,y])) && !crossings.some(c => samePoint(c,[x,y])))
            crossings.push([x,y]);
        }
      }
    }
    return {crossings, contacts};
  }

  function projectedWires(wires, steps, upto) {
    const out = {...wires};
    steps.slice(0,upto).forEach((step,i) => {
      if (step.op === "wire.modify") out[step.id] = {...out[step.id], Line:step.set.line, planned:true};
      if (step.op === "wire.delete") delete out[step.id];
      if (step.op === "wire.create") out["@planned"+i] = {Net:step.net ?? "", Line:step.line, planned:true};
    });
    return out;
  }

  function stepTarget(state, step) {
    if (step.op === "text.modify") return state.texts[step.id];
    if (step.op === "pin.noConnect") {
      const rows = state.pinRows[step.component];
      if (state.components[step.component]?.Designator !== step.ref || !Array.isArray(rows)) return undefined;
      const matches = rows.filter(r => r?.PrimitiveId === step.id);
      return matches.length === 1 ? matches[0] : undefined;
    }
    if (step.op === "component.modify") return state.components[step.id];
    return state.wires[step.id];
  }

  const setOf = list => [...new Set(list)].sort();

  async function runSheetStep(step, row, expected, deadline) {
    const e = api();
    if (step.op === "text.modify") {
      row.status = "uncertain";
      await e.sch_PrimitiveText.modify(step.id, {content:step.set.content});
      await check(expected, deadline, 1);
      if (!equal(ser(await e.sch_PrimitiveText.get(step.id)), {...step.before, Content:step.set.content}))
        throw new Error("text readback mismatch");
    } else if (step.op === "pin.noConnect") {
      row.status = "uncertain";
      await e.sch_PrimitivePin.modify(step.id, {noConnected:false});
      await check(expected, deadline, 1);
      const rows = ser(await e.sch_PrimitiveComponent.getAllPinsByPrimitiveId(step.component));
      const pin = Array.isArray(rows) ? rows.filter(r => r?.PrimitiveId === step.id) : [];
      if (pin.length !== 1 || !equal(pin[0], {...step.before, NoConnected:false})) throw new Error("pin readback mismatch");
    } else if (step.op === "wire.create") {
      row.crossings = checkContacts(step.line, indexed(ser(await e.sch_PrimitiveWire.getAll())), step.allowContacts).crossings;
      await check(expected, deadline, 1);
      row.status = "uncertain";
      const id = row.primitiveId = plain(await e.sch_PrimitiveWire.create(step.line, step.net ?? undefined))?.PrimitiveId;
      if (!textId(id)) throw new Error("wire creation returned no ID");
      await check(expected, deadline, 1);
      const wire = ser(await e.sch_PrimitiveWire.get(id));
      if (!record(wire) || wire.PrimitiveId !== id) throw new Error("created wire readback failed");
      const present = new Set(segments(wire.Line, true));
      if (!segments(step.line).every(s => present.has(s))) throw new Error("created wire geometry mismatch");
    } else if (step.op === "wire.modify") {
      row.status = "uncertain";
      await e.sch_PrimitiveWire.modify(step.id, {line:step.set.line});
      await check(expected, deadline, 1);
      const wire = ser(await e.sch_PrimitiveWire.get(step.id));
      if (!record(wire) || !equal(setOf(segments(wire.Line, true)), setOf(segments(step.set.line))))
        throw new Error("wire geometry readback mismatch");
      if (!equal(omit(wire,"Line"), omit(step.before,"Line"))) throw new Error("wire fields changed");
    } else if (step.op === "wire.delete") {
      row.status = "uncertain";
      await e.sch_PrimitiveWire.delete(step.id);
      await check(expected, deadline, 1);
      const left = ser(await e.sch_PrimitiveWire.get(step.id));
      if (left !== undefined && left !== null && !(Array.isArray(left) && !left.length)) throw new Error("wire still present");
    } else {
      row.status = "uncertain";
      await e.sch_PrimitiveComponent.modify(step.id, step.set);
      await check(expected, deadline, 1);
      const c = ser(await e.sch_PrimitiveComponent.get(step.id));
      if (!record(c) || c.PrimitiveId !== step.id) throw new Error("component readback failed");
      for (const [key,value] of Object.entries(step.set)) {
        if (key !== "footprint") {
          if (c[COMPONENT_SET[key]] !== value) throw new Error("field readback mismatch: "+COMPONENT_SET[key]);
          continue;
        }
        const fp = c.Footprint;
        if (fp?.uuid === value.uuid && fp?.libraryUuid === value.libraryUuid) continue;
        // EasyEDA may reassign a project footprint ID on binding. Accept only identical pads in the same library.
        const accept = step.acceptReassignedFootprint;
        if (!accept || !textId(fp?.uuid) || fp.libraryUuid !== accept.libraryUuid) throw new Error("footprint readback mismatch");
        const geometry = ser(await e.lib_Footprint.getGeometry(fp.uuid, fp.libraryUuid));
        if (!equal(normPads(geometry?.pads), normPads(accept.pads))) throw new Error("reassigned footprint pads differ");
        row.reassigned = {from:value.uuid, to:fp.uuid};
      }
      for (const field of PRESERVED)
        if (own(step.before,field) && !equal(c[field], step.before[field])) throw new Error("preserved field changed: "+field);
      const missing = PRESERVED.filter(f => !own(step.before,f));
      if (missing.length) row.unverified = missing;
    }
  }

  // Compare the whole sheet after the edit with the reviewed baseline plus the completed steps.
  function verifyEdit(plan, after, rows) {
    const {baseline:before, steps, expect} = plan, issues = [], incomplete = [];
    const texts = {...before.texts}, pinRows = {...before.pinRows}, components = {...before.components};
    const unknown = new Set(), created = new Set(), modified = new Set(), deleted = new Set();
    const expectedSegments = [];
    let wiresUnknown = false;
    steps.forEach((s,i) => {
      const row = rows[i];
      if (row.status !== "completed") {
        if (row.status === "uncertain") {
          incomplete.push("step "+i+" ("+s.op+") uncertain");
          if (s.op === "wire.create") wiresUnknown = true;
          else unknown.add(s.op === "pin.noConnect" ? s.component : s.id);
        }
        return;
      }
      if (row.unverified) incomplete.push("step "+i+" preserved fields not in plan: "+row.unverified.join(","));
      if (s.op === "text.modify") texts[s.id] = {...texts[s.id], Content:s.set.content};
      else if (s.op === "pin.noConnect")
        pinRows[s.component] = pinRows[s.component].map(r => r.PrimitiveId === s.id ? {...r, NoConnected:false} : r);
      else if (s.op === "component.modify") {
        const c = components[s.id] = {...components[s.id]};
        for (const [key,value] of Object.entries(s.set)) {
          if (key === "footprint") c.Footprint = {...c.Footprint, uuid:row.reassigned?.to ?? value.uuid, libraryUuid:value.libraryUuid};
          else c[COMPONENT_SET[key]] = value;
        }
      } else if (s.op === "wire.create") {
        created.add(row.primitiveId);
        expectedSegments.push(...segments(s.line));
      } else if (s.op === "wire.modify") {
        modified.add(s.id);
        expectedSegments.push(...segments(s.set.line));
      } else if (s.op === "wire.delete") deleted.add(s.id);
    });
    if (rows.some(r => r.status === "unattempted")) incomplete.push("not all steps attempted");
    const compare = (name, want, got) => {
      for (const id of new Set([...Object.keys(want), ...Object.keys(got)])) {
        if (unknown.has(id)) continue;
        let a = want[id], b = got[id];
        if (name === "component" && a && b) {
          // Footprint names follow their IDs; compare the binding by ID and library only.
          const fa = a.Footprint, fb = b.Footprint;
          if ((fa || fb) && (fa?.uuid !== fb?.uuid || fa?.libraryUuid !== fb?.libraryUuid)) {
            issues.push("unexpected component change "+id);
            continue;
          }
          a = omit(a,"Footprint");
          b = omit(b,"Footprint");
        }
        if (!equal(a,b)) issues.push("unexpected "+name+" change "+id);
      }
    };
    compare("text", texts, after.texts);
    compare("pin row", pinRows, after.pinRows);
    compare("component", components, after.components);
    if (!wiresUnknown) {
      for (const [id,w] of Object.entries(before.wires)) {
        if (unknown.has(id) || modified.has(id) || deleted.has(id)) continue;
        expectedSegments.push(...segments(w.Line, true));
        // A created wire may merge into an existing group; its geometry is checked as a whole below.
        if (!created.has(id) && !equal(w, after.wires[id])) issues.push("unexpected wire change "+id);
      }
      for (const id of deleted) if (after.wires[id]) issues.push("deleted wire still present "+id);
      for (const id of Object.keys(after.wires))
        if (!before.wires[id] && !created.has(id)) issues.push("unexpected new wire "+id);
      const actual = Object.values(after.wires).flatMap(w => segments(w.Line, true));
      if (![...unknown].some(id => before.wires[id]) && !equal(actual.sort(), expectedSegments.sort()))
        issues.push("wire segment set differs from plan");
    }
    if (steps.some(s => s.op === "pin.noConnect") && (after.coverage?.nc !== "complete" || after.coverage?.pinRows !== "complete"))
      incomplete.push("No Connect state unknown after edit");
    if (steps.some(s => s.op === "text.modify") && after.coverage?.texts !== "complete") incomplete.push("text coverage unavailable");
    if (rows.every(r => r.status === "completed")) {
      const P = after.pins, B = before.pins, linked = (a,b) => typeof a === "string" && a !== "" && a === b;
      const mentioned = new Set();
      for (const [key,rule] of Object.entries(expect.pins || {})) {
        mentioned.add(key);
        if (!(key in P)) { issues.push("pin missing "+key); continue; }
        if (rule.sameAs !== undefined && !linked(P[key], P[rule.sameAs])) issues.push("pin "+key+" not connected to "+rule.sameAs);
        if (rule.net !== undefined && P[key] !== rule.net) issues.push("pin "+key+" not on net "+rule.net);
        if (rule.notSameAs !== undefined && linked(P[key], P[rule.notSameAs])) issues.push("pin "+key+" joined to "+rule.notSameAs);
      }
      const groupNets = [];
      for (const group of expect.groups || []) {
        group.forEach(k => mentioned.add(k));
        const nets = new Set(group.map(k => P[k]));
        const [net] = nets;
        if (nets.size !== 1 || typeof net !== "string" || !net) issues.push("group not joined: "+group.join(" "));
        else if (groupNets.includes(net)) issues.push("groups merged on "+net);
        else groupNets.push(net);
      }
      const others = keys => keys.filter(k => !mentioned.has(k)).sort();
      const left = others(Object.keys(B)), right = others(Object.keys(P));
      if (!equal(left, right)) issues.push("pin set changed outside the plan");
      else {
        // Other pins keep their partition; automatic $nNm names may renumber, named nets may not change.
        const partition = map => {
          const by = Object.create(null);
          for (const k of left) if (map[k]) (by[map[k]] = by[map[k]] || []).push(k);
          return Object.values(by).map(g => JSON.stringify(g)).sort();
        };
        if (!equal(partition(B), partition(P)) || left.some(k => !B[k] !== !P[k] ||
            (B[k] && !/^\$[0-9]+N/.test(B[k]) && P[k] !== B[k])))
          issues.push("connectivity changed outside the plan");
      }
    } else incomplete.push("pin expectations not evaluated");
    const state = issues.length ? "failed" : incomplete.length ? "incomplete" : "verified";
    return {state, issues, incomplete};
  }

  async function applySheetEdit(plan, deadline) {
    validateSheetEdit(plan);
    const {recovery, ...reviewed} = plan, {expected, baseline, steps} = reviewed;
    await check(expected, deadline, 1);
    const live = await editState(expected, deadline);
    if (!equal(live, baseline)) throw new Error("stale sheet-edit plan");
    for (const step of steps)
      if (step.op !== "wire.create" && !equal(stepTarget(live, step), step.before)) throw new Error("stale target "+step.id);
    steps.forEach((step,i) => {
      if (step.op === "wire.create") checkContacts(step.line, projectedWires(live.wires, steps, i), step.allowContacts);
    });
    await confirmPlan(JSON.stringify({project:expected.project, page:expected.pcb, tab:expected.tab, edit:reviewed.edit,
      review:reviewed.review, steps:steps.map(s => ({op:s.op, id:s.id ?? null, set:s.set, line:s.line, net:s.net})),
      recovery}, null, 1), deadline);
    if (!equal(await editState(expected, deadline), baseline)) throw new Error("sheet changed during approval");
    // No retry, save, PCB sync or rollback. The first failure stops the remaining steps.
    const rows = steps.map((s,index) => ({index, op:s.op, id:s.id ?? null, status:"unattempted"}));
    for (let i = 0; i < steps.length; i++) {
      try {
        await check(expected, deadline, 1);
        await runSheetStep(steps[i], rows[i], expected, deadline);
        rows[i].status = "completed";
      } catch (err) {
        rows[i].error = errText(err);
        break;
      }
    }
    let verification;
    try { verification = verifyEdit(reviewed, await editState(expected, deadline), rows); }
    catch (err) { verification = {state:"incomplete", issues:[], incomplete:["readback failed: "+errText(err)]}; }
    return {rows, verification};
  }

  // invoke: {get: "ns.get", id, method, args} -> call an instance method on a primitive fetched by id.
  async function invoke(p) {
    const obj = one(await resolve(p.get)([p.id]));
    if (!obj) throw new Error("no primitive " + p.id + " via " + p.get);
    if (typeof p.method !== "string" || !new RegExp(POLICY.instance).test(p.method) || typeof obj[p.method] !== "function")
      throw new Error("method not allowed or missing: " + p.method);
    return plain(await obj[p.method].apply(obj, await resolveArgs(p.args)));
  }

  // list_api: {ns} -> function names of a namespace; {get, id} -> method names of that primitive.
  async function listApi(p) {
    const names = (o) => {
      const out = new Set();
      for (let q = o; q && q !== Object.prototype; q = Object.getPrototypeOf(q))
        for (const k of Object.getOwnPropertyNames(q)) if (k !== "constructor" && typeof o[k] === "function") out.add(k);
      return Array.from(out).sort();
    };
    if (p.ns) {
      if (!ALLOWED.some((r) => r.test(p.ns)) || !api()[p.ns]) throw new Error("namespace not allowed: " + p.ns);
      return names(api()[p.ns]);
    }
    const obj = one(await resolve(p.get)([p.id]));
    if (!obj) throw new Error("no primitive " + p.id);
    return names(obj);
  }

  async function info() {
    const e = api();
    return {
      extension: VERSION, protocol: 2, context: await context(),
      capabilities: Object.fromEntries([
        "dmt_Schematic.getAllSchematicPagesInfo","dmt_Schematic.getAllSchematicsInfo",
        "dmt_Schematic.createSchematicPage","dmt_Schematic.modifySchematicPageName",
        "dmt_EditorControl.openDocument","dmt_EditorControl.activateDocument","dmt_EditorControl.waitForDocumentReady",
        "sch_PrimitiveGenericPort.getAll",
        "sch_Drc.check","sch_Primitive.getPrimitivesBBox","sch_PrimitiveComponent.getAllPinsByPrimitiveId",
        "sch_PrimitiveComponent.createNetFlag","sch_PrimitiveComponent.createNetPort",
        "lib_Device.search","lib_Device.getByLcscIds","lib_Device.get","lib_Symbol.getGeometry",
        "lib_Footprint.getGeometry","sys_FileManager.getProjectFile","sys_FileManager.importProjectByProjectFile",
        "dmt_Pcb.getAllPcbsInfo","dmt_Board.getAllBoardsInfo","dmt_Project.getCurrentProjectInfo",
        "dmt_EditorControl.getSplitScreenTree","sch_PrimitiveText.get","sch_PrimitiveText.getAll",
        "lib_Footprint.get","lib_Footprint.getDocumentSource","lib_LibrariesList.getProjectLibraryUuid",
        "lib_LibrariesList.getSystemLibraryUuid","lib_LibrariesList.getPersonalLibraryUuid","pcb_Net.getNetlist"
      ].map(path=>{const [ns,fn]=path.split(".");return [path,typeof e[ns]?.[fn]==="function"];})),
      sheetEdits: Object.fromEntries(Object.entries(STEP_WRITES).map(([op,path])=>{
        const [ns,fn]=path.split(".");return [op,typeof e[ns]?.[fn]==="function"];})),
      schematicEdits: ["sch_PrimitiveComponent","sch_PrimitiveWire"].every(ns =>
        ["create","get","getAll","modify"].every(fn => typeof e[ns]?.[fn] === "function")),
      schematicNetlist: typeof e.sch_ManufactureData?.getNetlistFile === "function" ||
        typeof e.sch_Netlist?.getNetlist === "function",
      editor: await safe(() => e.sys_Environment.getEditorCurrentVersion()),
      doc: plain(await safe(() => e.dmt_SelectControl.getCurrentDocumentInfo())),
    };
  }

  async function handle(msg) {
    if (msg.op === "ping") return "pong";
    if (msg.op === "info") return info();
    if (msg.op === "project_scan") return inventory();
    if (msg.op === "project_snapshot") {
      if (st.busy) throw new Error("editor busy");
      st.busy = true;
      try { return await captureProject(Date.now()+300000); } finally { st.busy = false; }
    }
    if (msg.op === "schematic_plan") return schematicPlan(msg.params);
    if (msg.op === "sheet_state") return sheetStateOp();
    if (msg.op === "board_inventory") return boardInventory();
    if (msg.op === "pcb_netlist") return pcbNetlist(msg.params);
    if (msg.op === "pcb_scoped_read") {
      if (st.busy) throw new Error("editor busy");
      st.busy = true;
      try { return await pcbScopedRead(msg.params); } finally { st.busy = false; }
    }
    if (msg.op === "dump_pcb") {
      const before = await context();
      const raw = await dumpPcb();
      if (!equal(before,await context())) throw new Error("document changed during dump");
      return {...raw, context:before};
    }
    if (msg.op === "apply_plan") {
      if (st.busy) throw new Error("plan in progress");
      st.busy = true;
      try { return await applyPlan(msg.params, msg.deadline); } finally { st.busy = false; }
    }
    if (msg.op === "invoke") return invoke(msg.params || {});
    if (msg.op === "list_api") return listApi(msg.params || {});
    if (msg.op === "call") return plain(await resolve(msg.path)(await resolveArgs(msg.args)));
    throw new Error("unknown op: " + msg.op);
  }

  // ---------- connection ----------
  function send(obj) { api().sys_WebSocket.send(WS_ID, JSON.stringify(obj)); }

  async function onMessage(event) {
    st.lastRx = Date.now();
    let msg;
    try { msg = JSON.parse(event.data); } catch (e) { return; }
    if (msg.kind === "ping") { try { send({ kind: "pong" }); } catch (e) { markDown("send failed: " + e); } return; }
    if (msg.kind !== "req") return;
    const session = st.session;
    let reply;
    try { reply = { kind: "res", id: msg.id, ok: true, result: await handle(msg) }; }
    catch (err) { reply = { kind: "res", id: msg.id, ok: false, error: errText(err) }; }
    if (session !== st.session) return;
    try { send(reply); } catch (e) { markDown("send failed: " + e); }
  }

  function markDown(why) {
    if (st.phase === "down") return;
    pendingRun = undefined;
    st.session = null;
    st.phase = "down";
    st.lastError = why;
    log("link down: " + why);
    try { api().sys_WebSocket.close(WS_ID); } catch (e) {}
  }

  function open() {
    if (st.phase === "connecting" || st.phase === "up") return;
    st.phase = "connecting";
    const generation = st.generation = (st.generation || 0) + 1;
    try { api().sys_WebSocket.close(WS_ID); } catch (e) {}
    clearTimeout(st.openTimer);
    st.openTimer = setTimeout(() => { if (st.phase === "connecting") markDown("open timeout"); }, OPEN_TIMEOUT_MS);
    try {
      api().sys_WebSocket.register(WS_ID, URI, event => {
        if (generation === st.generation && st.phase === "up") return onMessage(event);
      }, async () => {
        if (generation !== st.generation || st.phase !== "connecting") return;
        clearTimeout(st.openTimer);
        st.phase = "up";
        st.lastRx = Date.now();
        st.connects++;
        st.session = Date.now().toString(36) + "-" + st.connects;
        try {
          const hello = await info();
          if (generation === st.generation && st.phase === "up")
            send({kind:"hello", version:VERSION, info:hello});
        } catch (e) { markDown("hello failed: " + e); }
      });
    } catch (e) {
      clearTimeout(st.openTimer);
      markDown("register failed: " + ((e && e.message) || e));
    }
  }

  function loop() {
    if (st.phase === "up" && Date.now() - st.lastRx > SILENCE_MS) markDown("no traffic for " + SILENCE_MS + " ms");
    if (st.phase === "down" || st.phase === "idle") open();
  }

  function activate() {
    if (!st.loopTimer) st.loopTimer = setInterval(loop, RETRY_MS);
    open();
  }

  function connect() {
    pendingRun = undefined;
    st.session = null;
    st.phase = "down";
    activate();
  }

  function showStatus() {
    const age = st.lastRx ? Math.round((Date.now() - st.lastRx) / 1000) + " s ago" : "never";
    const text = "State: " + st.phase + "\nLast server message: " + age + "\nServer: " + URI + "\nConnects: " + st.connects +
      (st.lastError ? "\nLast error: " + st.lastError : "") + "\nVersion: " + VERSION;
    try { api().sys_Dialog.showInformationMessage(text, "FC EDA Bridge"); } catch (e) { log(text); }
  }

  return { activate, connect, showStatus };
})();
