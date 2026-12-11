"use strict";
// FC EDA Bridge - hand-written EasyEDA Pro extension (no bundler).
// Connects to the local server tools/eda_bridge/server.py at ws://127.0.0.1:8776 and runs
// generic RPC calls against the `eda` API. Reconnects by itself whenever the link is down.
var edaEsbuildExportName = (() => {
  const VERSION = "0.1.7";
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
          try { out[k.slice(9)] = plain(v[k](), depth + 1); getters++; } catch (e) {}
        }
      }
      proto = Object.getPrototypeOf(proto);
    }
    if (getters) return out;
    for (const k of Object.keys(v)) {
      const x = v[k];
      if (typeof x !== "function") out[k] = plain(x, depth + 1);
    }
    return out;
  }

  // ---------- operations ----------
  function resolve(path) {
    const [ns, fn] = String(path).split(".");
    if (!ns || !fn || !ALLOWED.some((r) => r.test(ns))) throw new Error("path not allowed: " + path);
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
      const o = {};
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
    out.freePads = plain(await safe(() => e.pcb_PrimitivePad.getAll()));
    out.nets = plain(await safe(() => e.pcb_Net.getAllNetsName()));
    const comps = (await safe(() => e.pcb_PrimitiveComponent.getAll())) || [];
    out.components = [];
    if (Array.isArray(comps)) {
      for (const c of comps) {
        const pc = plain(c);
        const id = pc.PrimitiveId;
        pc.pads = plain(await safe(() => e.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)));
        out.components.push(pc);
      }
    } else {
      out.components = plain(comps);
    }
    return out;
  }

  // set_net: {net, lines:[], arcs:[], vias:[], pours:[]} -> before/after per id
  async function setNet(p) {
    const e = api();
    const kinds = { lines: e.pcb_PrimitiveLine, arcs: e.pcb_PrimitiveArc, vias: e.pcb_PrimitiveVia, pours: e.pcb_PrimitivePour };
    const report = [];
    for (const kind of Object.keys(kinds)) {
      const cls = kinds[kind];
      for (const id of p[kind] || []) {
        const row = { kind, id };
        try {
          const before = plain(await cls.get(id));
          row.before = before && (Array.isArray(before) ? before[0] : before);
          row.before = row.before ? row.before.Net : undefined;
          await cls.modify(id, { net: p.net });
          const after = plain(await cls.get(id));
          row.after = after && (Array.isArray(after) ? after[0] : after);
          row.after = row.after ? row.after.Net : undefined;
          row.ok = row.after === p.net;
        } catch (err) {
          row.ok = false;
          row.error = String((err && err.message) || err);
        }
        report.push(row);
      }
    }
    return report;
  }

  function one(x) { return Array.isArray(x) ? x[0] : x; }

  // repour: {ids?: [...], net?, layer?} -> rebuild matching pours (all when no filter), in pour order.
  // Uses IPCB_PrimitivePour.rebuildCopperRegion() (beta; the docs warn it can throw on API-created pours).
  async function repour(p) {
    const e = api();
    let pours = (await e.pcb_PrimitivePour.getAll()) || [];
    const want = (x) => {
      const s = plain(x);
      if (p.ids && p.ids.length && p.ids.indexOf(s.PrimitiveId) < 0) return false;
      if (p.net && s.Net !== p.net) return false;
      if (p.layer !== undefined && s.Layer !== p.layer) return false;
      return true;
    };
    pours = pours.filter(want);
    pours.sort((a, b) => ((plain(a).PourPriority || plain(a).Order || 0) - (plain(b).PourPriority || plain(b).Order || 0)));
    const report = [];
    for (const pour of pours) {
      const s = plain(pour);
      const row = { id: s.PrimitiveId, net: s.Net, layer: s.Layer, name: s.PourName };
      const t0 = Date.now();
      try {
        if (typeof pour.rebuildCopperRegion !== "function") throw new Error("rebuildCopperRegion not available");
        const fill = await pour.rebuildCopperRegion();
        const f = plain(fill);
        row.ok = true;
        row.fills = f && f.PourFills ? f.PourFills.length : (fill ? 1 : 0);
      } catch (err) {
        row.ok = false;
        row.error = String((err && err.message) || err);
      }
      row.ms = Date.now() - t0;
      report.push(row);
    }
    return report;
  }

  // invoke: {get: "ns.get", id, method, args} -> call an instance method on a primitive fetched by id.
  async function invoke(p) {
    const obj = one(await resolve(p.get)([p.id]));
    if (!obj) throw new Error("no primitive " + p.id + " via " + p.get);
    if (!/^(get|set|is|rebuild|to|done|getState_|setState_)/.test(String(p.method)) || typeof obj[p.method] !== "function")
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
      extension: VERSION,
      editor: await safe(() => e.sys_Environment.getEditorCurrentVersion()),
      doc: plain(await safe(() => e.dmt_SelectControl.getCurrentDocumentInfo())),
    };
  }

  async function handle(msg) {
    if (msg.op === "ping") return "pong";
    if (msg.op === "info") return info();
    if (msg.op === "dump_pcb") return dumpPcb();
    if (msg.op === "set_net") return setNet(msg.params || {});
    if (msg.op === "repour") return repour(msg.params || {});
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
    let reply;
    try { reply = { kind: "res", id: msg.id, ok: true, result: await handle(msg) }; }
    catch (err) { reply = { kind: "res", id: msg.id, ok: false, error: errText(err) }; }
    try { send(reply); } catch (e) { markDown("send failed: " + e); }
  }

  function markDown(why) {
    if (st.phase === "down") return;
    st.phase = "down";
    st.lastError = why;
    log("link down: " + why);
    try { api().sys_WebSocket.close(WS_ID); } catch (e) {}
  }

  function open() {
    if (st.phase === "connecting" || st.phase === "up") return;
    st.phase = "connecting";
    try { api().sys_WebSocket.close(WS_ID); } catch (e) {}
    clearTimeout(st.openTimer);
    st.openTimer = setTimeout(() => { if (st.phase === "connecting") markDown("open timeout"); }, OPEN_TIMEOUT_MS);
    try {
      api().sys_WebSocket.register(WS_ID, URI, onMessage, async () => {
        clearTimeout(st.openTimer);
        st.phase = "up";
        st.lastRx = Date.now();
        st.connects++;
        try { send({ kind: "hello", version: VERSION, info: await info() }); } catch (e) { markDown("hello failed: " + e); }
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
