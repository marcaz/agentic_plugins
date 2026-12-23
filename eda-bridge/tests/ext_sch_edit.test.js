"use strict";
// EB-004 text replacement and EB-002 No Connect to wire through the extension sheet-edit executor.
// Plans mirror sch_edit.py output. Synthetic fixture only (tests/fake_editor.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const fake = require("./fake_editor.js");

async function sheet(opts) {
  const env = await fake.boot(opts);
  env.state = async () => {
    const reply = await env.call({op:"sheet_state"});
    assert.equal(reply.ok, true, reply.error);
    return reply.result;
  };
  env.apply = plan => env.call({op:"apply_plan", params:plan});
  return env;
}
const key = fake.pinKey;
const unchanged = {pins:{}, groups:[], unchanged:"all-other"};

test("text replace keeps style, Unicode and newlines", async () => {
  const env = await sheet();
  const s = await env.state();
  const before = s.texts.t1, content = "Neu Ω ✓ 中文\r\nzweite Zeile\n";
  const plan = fake.planFrom(s, {edit:"text-replace", steps:[{op:"text.modify", id:"t1", before, set:{content}}],
    expect:unchanged, request:{page:"page1", textId:"t1", expect:before.Content, new:content}});
  const reply = await env.apply(plan);
  assert.equal(reply.ok, true, reply.error);
  assert.deepEqual(reply.result.rows.map(r => r.status), ["completed"]);
  assert.equal(reply.result.verification.state, "verified", JSON.stringify(reply.result.verification));
  assert.deepEqual(env.world.texts.t1, {...before, Content:content});
  assert.deepEqual(env.log.writes, [{path:"sch_PrimitiveText.modify", args:["t1", {content}]}]);
  assert.equal(env.log.approvals, 1);
  // A stale prior text (edited after review) is refused before any write.
  const again = await env.apply(fake.planFrom(await env.state(), {edit:"text-replace", expect:unchanged,
    steps:[{op:"text.modify", id:"t1", before, set:{content:"other"}}]}));
  assert.equal(again.ok, false);
  assert.match(again.error, /stale target t1/);
  assert.equal(env.log.writes.length, 1);
});

// Mirrors sch_edit.build_nc_wire for U1 pin 2 (flagged) wired to the w1 vertex at (50,0).
const ncSteps = s => [
  {op:"pin.noConnect", id:"u1p2", component:"u1", ref:"U1", number:"2", before:s.pinRows.u1[1],
   set:{noConnected:false}},
  {op:"wire.create", line:[10,10,50,10,50,0], net:null, allowContacts:[[50,0]]}
];
const joinTarget = {pins:{[key("U1","2")]:{sameAs:key("R1","1")}}, groups:[], unchanged:"all-other"};
const ncPlan = s => fake.planFrom(s, {edit:"nc-wire", steps:ncSteps(s), expect:joinTarget,
  request:{designator:"U1", pin:"2", flagId:"u1p2", line:[10,10,50,10,50,0], net:null}});

test("nc-wire: flag removed, wire failed -> partial row statuses", async () => {
  // Native create throws: the wire state is uncertain, never retried.
  let env = await sheet({fail:{"sch_PrimitiveWire.create":"wire write failed"}});
  let reply = await env.apply(ncPlan(await env.state()));
  assert.equal(reply.ok, true, reply.error);
  assert.deepEqual(reply.result.rows.map(r => r.status), ["completed","uncertain"]);
  assert.match(reply.result.rows[1].error, /wire write failed/);
  assert.notEqual(reply.result.verification.state, "verified");
  assert.equal(env.world.pinRows.u1[1].NoConnected, false);
  assert.equal(env.log.approvals, 1);
  // A contact appearing after the flag removal stops the wire before any native create.
  env = await sheet({fail:{"sch_PrimitivePin.modify":() => {
    env.world.wires.w9 = {PrimitiveId:"w9", Net:"", Line:[30,10,30,30], PrimitiveLock:false, GroupId:""};
  }}});
  reply = await env.apply(ncPlan(await env.state()));
  assert.equal(reply.ok, true, reply.error);
  assert.deepEqual(reply.result.rows.map(r => r.status), ["completed","unattempted"]);
  assert.match(reply.result.rows[1].error, /unintended contact/);
  assert.deepEqual(env.log.writes.map(w => w.path), ["sch_PrimitivePin.modify"]);
  assert.equal(reply.result.verification.state === "verified", false);
  assert.ok(!env.log.calls.some(c => /save|sync|rollback/i.test(c)));
});

test("nc-wire: other NC flags unchanged", async () => {
  const world = fake.fixture();
  world.pinRows.u1[2].NoConnected = true;              // a second flagged pin on the same part
  world.pinRows.r1[1].NoConnected = true;              // and one on another part
  const env = await sheet({world:{pinRows:world.pinRows}});
  const s = await env.state();
  const reply = await env.apply(ncPlan(s));
  assert.equal(reply.ok, true, reply.error);
  assert.deepEqual(reply.result.rows.map(r => r.status), ["completed","completed"]);
  assert.equal(reply.result.verification.state, "verified", JSON.stringify(reply.result.verification));
  assert.equal(env.world.pinRows.u1[1].NoConnected, false);
  assert.equal(env.world.pinRows.u1[2].NoConnected, true);
  assert.equal(env.world.pinRows.r1[1].NoConnected, true);
  assert.equal(env.connectivity()[key("U1","2")], "SIG");
  assert.deepEqual(env.log.writes.map(w => [w.path, w.args[0]]),
    [["sch_PrimitivePin.modify","u1p2"], ["sch_PrimitiveWire.create",[10,10,50,10,50,0]]]);
  // An unplanned change to another flag during the edit fails verification.
  let other;
  other = await sheet({world:{pinRows:world.pinRows}, fail:{"sch_PrimitiveWire.create":() => {
    other.world.pinRows.u1[2].NoConnected = false;
  }}});
  const bad = await other.apply(ncPlan(await other.state()));
  assert.equal(bad.ok, true, bad.error);
  assert.equal(bad.result.verification.state, "failed");
});
