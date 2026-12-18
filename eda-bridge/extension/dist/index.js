"use strict";
// FC EDA Bridge - hand-written EasyEDA Pro extension (no bundler).
// Connects to the local server tools/eda_bridge/server.py at ws://127.0.0.1:8776 and runs
// generic RPC calls against the `eda` API. Reconnects by itself whenever the link is down.
var edaEsbuildExportName = (() => {
  const VERSION = "0.2.1";
  // Server reads this JSON catalog too. Only apply_plan can execute writes.
  const POLICY = {
    "read": ["ping", "info", "dump_pcb", "list_api", "call", "invoke"],
    "geometry": ["apply_plan", "set_net", "repour", "modify", "create", "delete", "rebuildCopperRegion"],
    "selection": ["select", "clearSelected", "selectNet", "setSelectedPrimitives"],
    "lifecycle": ["save", "saveDocument", "openDocument", "closeDocument"],
    "rules": ["saveRuleConfiguration", "overwriteCurrentRuleConfiguration", "overwriteNetRules"],
    "paths": ["sch_Netlist.getNetlist", "sch_ManufactureData.getNetlistFile",
      "sch_Net.getAllNets", "sch_Net.getAllNetsName", "sch_Net.getNet", "sch_Net.getCurrentProjectAllNets",
      "pcb_Drc.check", "pcb_Drc.getCurrentRuleConfiguration", "pcb_Net.getNetlist",
      "pcb_Net.getAllNetsName", "pcb_Net.getAllNets", "pcb_Net.getAllPrimitivesByNet",
      "pcb_SelectControl.getSelectedPrimitives", "pcb_SelectControl.getAllSelectedPrimitives",
      "pcb_SelectControl.getAllSelectedPrimitives_PrimitiveId", "pcb_Primitive.findPrimitives",
      "pcb_Primitive.getPrimitiveByPrimitiveId", "pcb_Primitive.getPrimitiveTypeByPrimitiveId",
      "pcb_Primitive.getPrimitivesByPrimitiveId", "pcb_PrimitiveComponent.getAllPinsByPrimitiveId",
      "dmt_SelectControl.getCurrentDocumentInfo", "sys_Environment.getEditorCurrentVersion"],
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

  async function check(expected, deadline) {
    const actual = await context();
    if (!actual.project || !actual.pcb || actual.type !== 3 || !actual.session ||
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

  async function applyPlan(plan, deadline) {
    const {steps, expected, selected} = plan;
    if (!plan.recovery || typeof plan.recovery.file !== "string" ||
        !/^[a-f0-9]{64}$/.test(plan.recovery.sha256)) throw new Error("invalid recovery reference");
    if (!Array.isArray(steps) || !steps.length || !plan.recovery || !Number.isFinite(deadline))
      throw new Error("missing scope or recovery point");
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
    const confirmed = await new Promise(resolve => {
      const timer = setTimeout(() => resolve(false), Math.max(0,deadline-Date.now()));
      api().sys_Dialog.showConfirmationMessage(prompt, "Review FC Bridge changes", "Apply once", "Cancel",
        answer => {clearTimeout(timer); resolve(answer);});
    });
    if (confirmed !== true) throw new Error("not approved");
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
      schematicNetlist: typeof e.sch_ManufactureData?.getNetlistFile === "function" ||
        typeof e.sch_Netlist?.getNetlist === "function",
      editor: await safe(() => e.sys_Environment.getEditorCurrentVersion()),
      doc: plain(await safe(() => e.dmt_SelectControl.getCurrentDocumentInfo())),
    };
  }

  async function handle(msg) {
    if (msg.op === "ping") return "pong";
    if (msg.op === "info") return info();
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
