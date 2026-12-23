"use strict";
// EB-010 wire split through the guarded sheet-edit executor in the simulated editor. Synthetic data only.
// The topology mirrors the documented case with neutral labels: one grouped wire joins U1.2, C1.2, U1.3,
// R1.1 and R2.2; after the split {U1.2, C1.2} and {U1.3, R1.1, R2.2} cross without a junction.
const test = require("node:test");
const assert = require("node:assert/strict");
const fake = require("./fake_editor.js");

const key = fake.pinKey;

function part(id, ref, x, pins) {
  const base = fake.fixture().components.u1;
  const comp = {...base, PrimitiveId:id, Designator:ref, UniqueId:"uid-"+id, X:x,
    Component:{uuid:"dev-"+id, libraryUuid:"lib", name:"Device "+ref}, Symbol:{uuid:"sym-"+id, libraryUuid:"lib"},
    Footprint:{uuid:"fp-"+id, libraryUuid:"lib"}, Name:"Device "+ref, ManufacturerId:"EX-"+ref, SupplierId:"S-"+ref};
  const rows = Object.entries(pins).map(([n,[px,py]]) =>
    ({PrimitiveId:id+"p"+n, PinNumber:n, PinName:"P"+n, X:px, Y:py, NoConnected:false}));
  return [comp, rows];
}

function world() {
  const parts = [part("u1","U1",0,{1:[10,0],2:[10,10],3:[10,20]}), part("c1","C1",40,{1:[40,60],2:[50,30]}),
    part("r1","R1",90,{1:[80,20],2:[100,20]}), part("r2","R2",90,{1:[100,60],2:[80,40]})];
  return {
    components:Object.fromEntries(parts.map(([c]) => [c.PrimitiveId, c])),
    pinRows:Object.fromEntries(parts.map(([c,rows]) => [c.PrimitiveId, rows])),
    wires:{
      wg:{PrimitiveId:"wg", Net:"", Line:[[10,10,50,10,50,30],[10,20,50,20],[50,20,80,20,80,40]], PrimitiveLock:false, GroupId:""},
      w2:{PrimitiveId:"w2", Net:"", Line:[100,20,100,60], PrimitiveLock:false, GroupId:""},
      w3:{PrimitiveId:"w3", Net:"SIG", Line:[10,0,0,0], PrimitiveLock:false, GroupId:""}
    }
  };
}

const groups = [[key("U1","2"),key("C1","2")],[key("U1","3"),key("R1","1"),key("R2","2")]];
const expect = {pins:{[key("U1","3")]:{notSameAs:key("U1","2")}}, groups, unchanged:"all-other"};
const splitSteps = s => [
  {op:"wire.modify", id:"wg", before:s.wires.wg, set:{line:[[10,10,50,10],[50,10,50,30]]}},
  {op:"wire.create", line:[10,20,80,20,80,40], net:null, allowContacts:[[10,20],[80,20],[80,40]]}
];

async function sheet(opts = {}) {
  const env = await fake.boot({world:world(), ...opts});
  const reply = await env.call({op:"sheet_state"});
  assert.equal(reply.ok, true, reply.error);
  return [env, reply.result];
}

test("split retains segments, creates branch, groups verified", async () => {
  const [env, s] = await sheet();
  const before = env.connectivity();
  assert.equal(new Set(groups.flat().map(k => before[k])).size, 1);
  const unrelated = JSON.stringify([env.world.wires.w2, env.world.wires.w3, env.world.components]);
  const reply = await env.call({op:"apply_plan", params:fake.planFrom(s, {edit:"wire-split", steps:splitSteps(s), expect})});
  assert.equal(reply.ok, true, reply.error);
  const {rows, verification} = reply.result;
  assert.deepEqual(rows.map(r => [r.op, r.status]), [["wire.modify","completed"],["wire.create","completed"]]);
  assert.deepEqual(rows[1].crossings, [[50,20]]);
  assert.equal(verification.state, "verified", JSON.stringify(verification));
  assert.equal(env.log.approvals, 1);
  assert.deepEqual(env.log.writes.map(w => w.path), ["sch_PrimitiveWire.modify","sch_PrimitiveWire.create"]);
  const after = env.connectivity();
  assert.equal(after[key("U1","2")], after[key("C1","2")]);
  assert.equal(after[key("U1","3")], after[key("R1","1")]);
  assert.equal(after[key("U1","3")], after[key("R2","2")]);
  assert.notEqual(after[key("U1","2")], after[key("U1","3")]);   // the crossing at (50,20) does not join
  assert.equal(JSON.stringify([env.world.wires.w2, env.world.wires.w3, env.world.components]), unrelated);
  assert.deepEqual(env.log.pcbCalls, []);
});

test("create failure after modify -> partial", async () => {
  const [env, s] = await sheet({fail:{"sch_PrimitiveWire.create":"native create failed"}});
  const reply = await env.call({op:"apply_plan", params:fake.planFrom(s, {edit:"wire-split", steps:splitSteps(s), expect})});
  assert.equal(reply.ok, true, reply.error);
  const {rows, verification} = reply.result;
  assert.deepEqual(rows.map(r => r.status), ["completed","uncertain"]);
  assert.match(rows[1].error, /native create failed/);
  assert.notEqual(verification.state, "verified");
  assert.equal(env.log.approvals, 1);
  assert.equal(env.log.writes.filter(w => w.path === "sch_PrimitiveWire.create").length, 1); // never retried
  assert.ok(!env.log.calls.some(c => /save|sync|rollback/i.test(c)));
  // The trimmed wire stays; the branch pins are now separated from the retained group.
  const after = env.connectivity();
  assert.notEqual(after[key("U1","3")], after[key("U1","2")]);
});

test("split refuses a branch ending on the other group's wire before approval", async () => {
  const [env, s] = await sheet();
  const steps = splitSteps(s);
  steps[1] = {op:"wire.create", line:[10,20,30,20,30,30,50,30], net:null, allowContacts:[[10,20]]};
  const reply = await env.call({op:"apply_plan", params:fake.planFrom(s, {edit:"wire-split", steps, expect})});
  assert.equal(reply.ok, false);
  assert.match(reply.error, /unintended contact/);
  assert.equal(env.log.approvals, 0);
  assert.equal(env.log.writes.length, 0);
});
