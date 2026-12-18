"use strict";
// Simulated EasyEDA Pro editor for extension tests. Every ID, name and coordinate is invented.
// boot() loads extension/dist/index.js in node:vm against a synthetic world and either drives the
// WebSocket callback in-process (call) or connects to a real server (opts.url, used by simbridge.py).
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = path.join(__dirname, "..", "extension", "dist", "index.js");
const clone = x => x === undefined ? undefined : JSON.parse(JSON.stringify(x));
// Editor-changing function names. sys_* (dialogs, sockets, logs) are never counted as writes.
const WRITE = /^(create|modify|delete|set|save|close|rebuild|overwrite|import|add|remove|update|copy|move|place|replace)/;
const pinKey = (ref, number) => JSON.stringify([ref, number]);

function policy() {
  const src = fs.readFileSync(SOURCE, "utf8");
  const start = src.indexOf("{", src.indexOf("const POLICY = "));
  const end = src.indexOf("\n  };", start);
  return JSON.parse(src.slice(start, end + 4));
}

// EasyEDA 4.1 reports flat wire lines as consecutive endpoint pairs.
function packLine(line) {
  if (!Array.isArray(line) || Array.isArray(line[0]) || line.length <= 4) return clone(line);
  const out = [];
  for (let i = 2; i < line.length; i += 2) out.push(line[i-2], line[i-1], line[i], line[i+1]);
  return out;
}

function wireSegments(line) {
  const result = [];
  if (Array.isArray(line[0])) {
    for (const p of line) for (let i = 2; i < p.length; i += 2) result.push([[p[i-2],p[i-1]],[p[i],p[i+1]]]);
  } else {
    for (let i = 0; i + 3 < line.length; i += 4) result.push([[line[i],line[i+1]],[line[i+2],line[i+3]]]);
  }
  return result;
}

function fixture() {
  const part = (id, ref, x, extra) => Object.assign({PrimitiveId:id, ComponentType:"part", Designator:ref, UniqueId:"uid-"+id,
    X:x, Y:0, Rotation:0, Mirror:false, AddIntoBom:true, AddIntoPcb:true,
    Component:{uuid:"dev-"+id, libraryUuid:"lib", name:"Device "+ref}, Symbol:{uuid:"sym-"+id, libraryUuid:"lib"},
    Footprint:{uuid:"fp-"+id, libraryUuid:"lib"}, SubPartName:"", Name:"Device "+ref, Manufacturer:"Example Co",
    ManufacturerId:"EX-"+ref, Supplier:"Example Supplier", SupplierId:"S-"+ref, PrimitiveLock:false, GroupId:""}, extra);
  const pad = (number, x) => ({padId:"pad"+number, padNumber:number, shape:"RECT", type:"SMD", plated:true,
    x, y:0, rotation:0, width:10, height:20, layerIds:[1,7,5]});
  return {
    project:"proj", projectName:"Synthetic Project", active:"page1", ready:true, confirm:true, editor:"4.1.128", seq:0,
    docs:{
      page1:{type:1, tab:"page1@proj", project:"proj", title:"Sheet One"},
      page2:{type:1, tab:"page2@proj", project:"proj", title:"Sheet Two"},
      pcb1:{type:3, tab:"pcb1@proj", project:"proj", title:"Board PCB", open:false}
    },
    boards:[{name:"Board", schematic:"sch1", pcb:"pcb1", parentProjectUuid:"proj"}],
    schematics:[{uuid:"sch1", name:"Schematic", parentProjectUuid:"proj", parentBoardName:"Board", pages:["page1","page2"]}],
    pcbs:[{uuid:"pcb1", name:"Board PCB", parentProjectUuid:"proj", parentBoardName:"Board"}],
    pageOf:{},
    components:{u1:part("u1","U1",0), r1:part("r1","R1",100)},
    pinRows:{
      u1:[{PrimitiveId:"u1p1", PinNumber:"1", PinName:"IO1", X:10, Y:0, NoConnected:false},
          {PrimitiveId:"u1p2", PinNumber:"2", PinName:"IO2", X:10, Y:10, NoConnected:true},
          {PrimitiveId:"u1p3", PinNumber:"3", PinName:"IO3", X:10, Y:20, NoConnected:false}],
      r1:[{PrimitiveId:"r1p1", PinNumber:"1", PinName:"A", X:90, Y:0, NoConnected:false},
          {PrimitiveId:"r1p2", PinNumber:"2", PinName:"B", X:110, Y:0, NoConnected:false}]
    },
    wires:{w1:{PrimitiveId:"w1", Net:"SIG", Line:[10,0,50,0,90,0], PrimitiveLock:false, GroupId:""}},
    texts:{t1:{PrimitiveId:"t1", Content:"Prüfpunkt Ω\nzweite Zeile", X:40, Y:60, Rotation:0, TextColor:"#000000",
      FontName:"Default", FontSize:10, Bold:false, Italic:true, UnderLine:false, AlignMode:0}},
    attributes:{},
    footprints:{"lib/fp-u1":{uuid:"fp-u1", pads:[pad("1",0), pad("2",20)]},
                "lib/fp-alt":{uuid:"fp-alt", pads:[pad("1",0), pad("2",20)]}},
    reassign:{},
    netlists:{pcb1:"synthetic pcb netlist"}
  };
}

function normalise(world) {
  for (const w of Object.values(world.wires)) w.Line = packLine(w.Line);
  world.pageOf = world.pageOf || {};
  return world;
}

// Union-find connectivity: endpoints touching a segment join; interior crossings never join.
// Wires sharing a non-empty Net name join. Net flags and ports join their Net name.
function connectivity(world) {
  const parent = new Map();
  const add = k => { if (!parent.has(k)) parent.set(k, k); return k; };
  const find = k => { add(k); while (parent.get(k) !== k) k = parent.get(k); return k; };
  const union = (a, b) => { a = find(a); b = find(b); if (a !== b) parent.set(a, b); };
  const page = id => world.pageOf[id] ?? "page1";
  const on = ([x,y], [[a,b],[c,d]]) => x >= Math.min(a,c) && x <= Math.max(a,c) && y >= Math.min(b,d) && y <= Math.max(b,d);
  const same = (p, q) => p[0] === q[0] && p[1] === q[1];
  const segs = [];
  for (const w of Object.values(world.wires)) {
    wireSegments(w.Line).forEach((s, i) => {
      const node = add("s:"+w.PrimitiveId+":"+i);
      segs.push({node, page:page(w.PrimitiveId), s});
      if (w.Net) union(node, "n:"+w.Net);
    });
  }
  for (const a of segs) for (const b of segs) {
    if (a === b || a.page !== b.page) continue;
    if (a.s.some(p => on(p, b.s)) || b.s.some(p => on(p, a.s))) union(a.node, b.node);
  }
  const terminals = [];
  for (const c of Object.values(world.components)) {
    if (c.ComponentType === "part") {
      for (const p of world.pinRows[c.PrimitiveId] || [])
        terminals.push({node:add("p:"+c.PrimitiveId+":"+p.PinNumber), page:page(c.PrimitiveId), pt:[p.X,p.Y], key:pinKey(c.Designator, p.PinNumber)});
    } else if (c.Net) {
      const node = add("m:"+c.PrimitiveId);
      union(node, "n:"+c.Net);
      terminals.push({node, page:page(c.PrimitiveId), pt:[c.X,c.Y]});
    }
  }
  for (const t of terminals) {
    for (const g of segs) if (g.page === t.page && g.s.some(p => same(p, t.pt))) union(t.node, g.node);
    for (const u of terminals) if (u !== t && u.page === t.page && same(u.pt, t.pt)) union(t.node, u.node);
  }
  const names = new Map();
  let auto = 0;
  for (const k of [...parent.keys()].sort()) {
    const root = find(k);
    if (k.startsWith("n:") && (!names.has(root) || k.slice(2) < names.get(root))) names.set(root, k.slice(2));
  }
  const pins = {};
  for (const t of terminals.filter(t => t.key)) {
    const root = find(t.node);
    const linked = [...parent.keys()].some(k => find(k) === root && k !== t.node && !k.startsWith("p:"));
    if (!names.has(root) && linked) names.set(root, "$1N" + (++auto));
    pins[t.key] = linked || names.has(root) ? names.get(root) : "";
  }
  return pins;
}

function makeEda(world, log, opts) {
  const doc = () => world.docs[world.active];
  const onPage = id => (world.pageOf[id] ?? "page1") === world.active;
  const pageItems = s => s.pages.map(id => ({uuid:id, name:world.docs[id]?.title ?? id, parentSchematicUuid:s.uuid}));
  const schematicItem = s => ({uuid:s.uuid, name:s.name, parentProjectUuid:s.parentProjectUuid,
    parentBoardName:s.parentBoardName, page:pageItems(s)});
  const textFields = {content:"Content", x:"X", y:"Y", rotation:"Rotation", textColor:"TextColor", fontName:"FontName",
    fontSize:"FontSize", bold:"Bold", italic:"Italic", underLine:"UnderLine", alignMode:"AlignMode"};
  const componentFields = {manufacturer:"Manufacturer", manufacturerId:"ManufacturerId", supplier:"Supplier",
    supplierId:"SupplierId", name:"Name", designator:"Designator", uniqueId:"UniqueId", x:"X", y:"Y",
    rotation:"Rotation", mirror:"Mirror", addIntoBom:"AddIntoBom", addIntoPcb:"AddIntoPcb"};
  const empty = {getAll:() => []};
  const eda = {
    sys_Environment:{getEditorCurrentVersion:() => world.editor},
    sys_Log:{warn() {}},
    sys_Dialog:{
      showConfirmationMessage(text, title, yes, no, cb) {
        log.approvals++;
        log.prompts.push(text);
        cb(typeof opts.confirm === "function" ? opts.confirm(world) : world.confirm !== false);
      },
      showInformationMessage() {}
    },
    dmt_Project:{getCurrentProjectInfo:() => ({uuid:world.project, friendlyName:world.projectName, name:world.projectName})},
    dmt_SelectControl:{getCurrentDocumentInfo:() => doc() &&
      ({uuid:world.active, documentType:doc().type, tabId:doc().tab, parentProjectUuid:doc().project})},
    dmt_EditorControl:{
      openDocument(uuid) {
        const d = world.docs[uuid];
        if (!d) return undefined;
        d.open = true;
        world.active = uuid;
        return d.tab;
      },
      activateDocument(tab) {
        const hit = Object.entries(world.docs).find(([, d]) => d.tab === tab);
        if (!hit) return false;
        world.active = hit[0];
        return true;
      },
      waitForDocumentReady:() => world.ready !== false,
      getSplitScreenTree:() => ({id:"split-root", tabs:Object.values(world.docs).filter(d => d.open !== false)
        .map(d => ({title:d.title, tabId:d.tab, documentType:d.type, draggable:true, isAbleDelete:true}))})
    },
    dmt_Board:{getAllBoardsInfo:() => world.boards.map(b => ({name:b.name, parentProjectUuid:b.parentProjectUuid,
      schematic:schematicItem(world.schematics.find(s => s.uuid === b.schematic) || {uuid:b.schematic, pages:[]}),
      pcb:clone(world.pcbs.find(p => p.uuid === b.pcb) || {uuid:b.pcb})}))},
    dmt_Pcb:{getAllPcbsInfo:() => clone(world.pcbs)},
    dmt_Schematic:{
      getAllSchematicsInfo:() => world.schematics.map(schematicItem),
      getAllSchematicPagesInfo:() => world.schematics.flatMap(pageItems)
    },
    sch_Netlist:{getNetlist() {
      const pins = connectivity(world), components = {};
      for (const c of Object.values(world.components)) {
        if (c.ComponentType !== "part") continue;
        const map = {};
        for (const p of world.pinRows[c.PrimitiveId] || [])
          map[p.PinNumber] = {number:p.PinNumber, net:pins[pinKey(c.Designator, p.PinNumber)] ?? ""};
        components[c.PrimitiveId] = {props:{Designator:c.Designator}, pinInfoMap:map};
      }
      return JSON.stringify({projectId:world.project, components});
    }},
    sch_Drc:{check:() => []},
    sch_Primitive:{getPrimitivesBBox([id]) {
      const o = world.components[id] || world.texts[id] || world.attributes[id] || {};
      const x = o.X ?? 0, y = o.Y ?? 0;
      return {minX:x - 5, minY:y - 5, maxX:x + 5, maxY:y + 5};
    }},
    sch_PrimitiveComponent:{
      getAll:() => Object.values(world.components).filter(c => onPage(c.PrimitiveId)).map(clone),
      get:id => clone(world.components[id]),
      getAllPinsByPrimitiveId:id => clone(world.pinRows[id] ?? []),
      modify(id, prop) {
        const c = world.components[id];
        if (!c) return undefined;
        for (const [k, v] of Object.entries(prop)) {
          if (k === "footprint") {
            const uuid = world.reassign[v.uuid] ?? v.uuid;
            c.Footprint = {...c.Footprint, uuid, libraryUuid:v.libraryUuid};
          } else if (componentFields[k]) c[componentFields[k]] = v;
        }
        return clone(c);
      }
    },
    sch_PrimitivePin:{modify(id, prop) {
      for (const rows of Object.values(world.pinRows)) {
        const row = rows.find(r => r.PrimitiveId === id);
        if (!row) continue;
        if (prop.noConnected !== undefined) row.NoConnected = prop.noConnected;
        return clone(row);
      }
      return undefined;
    }},
    sch_PrimitiveWire:{
      getAll:() => Object.values(world.wires).filter(w => onPage(w.PrimitiveId)).map(clone),
      get:id => clone(world.wires[id]),
      create(line, net) {
        const id = "wire" + (++world.seq);
        world.wires[id] = {PrimitiveId:id, Net:net ?? "", Line:packLine(line), PrimitiveLock:false, GroupId:""};
        world.pageOf[id] = world.active;
        return clone(world.wires[id]);
      },
      modify(id, prop) {
        const w = world.wires[id];
        if (!w) return undefined;
        if (prop.line !== undefined) w.Line = packLine(prop.line);
        if (prop.net !== undefined) w.Net = prop.net;
        return clone(w);
      },
      delete(ids) {
        for (const id of [].concat(ids)) delete world.wires[id];
        return true;
      }
    },
    sch_PrimitiveText:{
      getAll:() => Object.values(world.texts).filter(t => onPage(t.PrimitiveId)).map(clone),
      get:id => clone(world.texts[id]),
      modify(id, prop) {
        const t = world.texts[id];
        if (!t) return undefined;
        for (const [k, v] of Object.entries(prop)) if (textFields[k]) t[textFields[k]] = v;
        return clone(t);
      }
    },
    sch_PrimitiveAttribute:{getAll:() => Object.values(world.attributes).filter(a => onPage(a.PrimitiveId)).map(clone)},
    lib_Footprint:{
      getGeometry:(uuid, lib) => clone(world.footprints[lib + "/" + uuid]),
      get:(uuid, lib) => world.footprints[lib + "/" + uuid] ? {uuid, libraryUuid:lib} : undefined,
      getDocumentSource:() => undefined
    },
    lib_Device:{get:() => undefined},
    pcb_Net:{
      getNetlist() {
        const v = world.netlists[world.active];
        if (v && v.hang) return new Promise(() => {});
        if (v && v.throw) throw new Error(v.throw);
        return clone(v);
      },
      getAllNetsName:() => []
    },
    pcb_PrimitiveComponent:{getAll:() => [], getAllPinsByPrimitiveId:() => []}
  };
  for (const name of ["Bus","Arc","Circle","Polygon","Rectangle","Object","GenericPort"]) eda["sch_Primitive" + name] = empty;
  for (const name of ["Line","Arc","Via","Pour","Poured","Pad"]) eda["pcb_Primitive" + name] = empty;
  return eda;
}

// Log every call; opts.fail["ns.fn"] = message (throws) or function (may throw, mutate or return a value).
function instrument(eda, log, fail) {
  const out = {};
  for (const [name, obj] of Object.entries(eda)) {
    out[name] = new Proxy(obj, {get(target, key) {
      const fn = target[key];
      if (typeof fn !== "function" || typeof key !== "string") return fn;
      return function (...args) {
        const where = name + "." + key;
        log.calls.push(where);
        if (!name.startsWith("sys_") && WRITE.test(key)) log.writes.push({path:where, args:clone(args)});
        if (name.startsWith("pcb_")) log.pcbCalls.push(where);
        const hook = fail[where];
        if (typeof hook === "string") throw new Error(hook);
        if (typeof hook === "function") {
          const value = hook(...args);
          if (value !== undefined) return value;
        }
        return fn.apply(target, args);
      };
    }});
  }
  return out;
}

async function boot(opts = {}) {
  const world = normalise(Object.assign(fixture(), clone(opts.world || {})));
  const log = {calls:[], writes:[], pcbCalls:[], approvals:0, prompts:[]};
  let receive, opened, hello, response, sock;
  const base = makeEda(world, log, opts);
  base.sys_WebSocket = opts.url ? {
    register(id, uri, onMessage, onOpen) {
      sock = new WebSocket(opts.url);
      sock.onopen = onOpen;
      sock.onmessage = onMessage;
    },
    close() {}, send(id, text) { sock.send(text); }
  } : {
    register(id, uri, handler, open) { receive = handler; opened = open(); },
    close() {},
    send(id, text) {
      const msg = JSON.parse(text);
      if (msg.kind === "hello") hello = msg;
      if (msg.kind === "res") response = msg;
    }
  };
  const eda = instrument(base, log, opts.fail || {});
  const ctx = vm.createContext({eda, setTimeout, clearTimeout, setInterval:() => 1});
  vm.runInContext(fs.readFileSync(SOURCE, "utf8"), ctx);
  const api = ctx.edaEsbuildExportName;
  api.activate();
  const env = {world, log, eda, api, connectivity:() => connectivity(world)};
  if (opts.url) return env;
  await opened;
  env.hello = () => hello;
  env.call = async msg => {
    response = undefined;
    await receive({data:JSON.stringify({kind:"req", id:1, deadline:Date.now() + (opts.deadlineMs ?? 10000), ...msg})});
    return response;
  };
  return env;
}

// Build a sheet-edit plan exactly as the Python preview does: baseline = sheet_state without context.
function planFrom(state, {edit = "text-replace", steps, expect, request = {}, review = {}}) {
  const {context, ...baseline} = clone(state);
  return {kind:"sheet-edit", format:1, edit, expected:context, request, baseline, steps:clone(steps),
    expect:expect || {pins:{}, groups:[], unchanged:"all-other"}, review,
    recovery:{file:"synthetic.zip", sha256:"a".repeat(64)}};
}

module.exports = {boot, fixture, connectivity, planFrom, pinKey, packLine, policy, SOURCE};
