"use strict";
// EB-012 footprint-only binding through the guarded sheet-edit executor. Synthetic data only.
const test = require("node:test");
const assert = require("node:assert/strict");
const fake = require("./fake_editor.js");

const PADS = [0, 20].map((x, i) => ({padId:"pad"+(i+1), padNumber:String(i+1), shape:"RECT", type:"SMD", plated:true,
  x, y:0, rotation:0, width:10, height:20, layerIds:[1,7,5]}));
// Same normalisation as footprints.normal_pads in Python.
const normal = pads => pads.map(p => ({number:p.padNumber, x:p.x, y:p.y, width:p.width, height:p.height,
  rotation:p.rotation, layerIds:p.layerIds.slice().sort((a,b) => a-b)}));

async function bindEnv(opts = {}) {
  const world = {footprints:{"lib/fp-u1":{uuid:"fp-u1", pads:PADS}, "project/fp-new":{uuid:"fp-new", pads:PADS},
    "project/fp-new-r":{uuid:"fp-new-r", pads:PADS}}, reassign:{"fp-new":"fp-new-r"}, ...(opts.world || {})};
  const env = await fake.boot({...opts, world});
  const reply = await env.call({op:"sheet_state"});
  assert.equal(reply.ok, true, reply.error);
  env.state = reply.result;
  return env;
}

function bindPlan(state, extra = {}) {
  const step = {op:"component.modify", id:"u1", before:state.components.u1,
    set:{footprint:{uuid:"fp-new", libraryUuid:"project"}},
    acceptReassignedFootprint:{libraryUuid:"project", pads:normal(PADS)}, ...extra};
  return fake.planFrom(state, {edit:"footprint-bind", steps:[step],
    request:{bindings:[{ref:"U1", componentId:"u1"}]},
    review:{libraryWrites:[], pcbSync:"never", matching:"component ID"}});
}

test("footprint bind changes only Footprint and accepts reassigned project ID", async () => {
  const env = await bindEnv();
  const before = JSON.parse(JSON.stringify(env.world.components));
  const reply = await env.call({op:"apply_plan", params:bindPlan(env.state)});
  assert.equal(reply.ok, true, reply.error);
  const row = reply.result.rows[0];
  assert.equal(row.status, "completed", row.error);
  assert.deepEqual(row.reassigned, {from:"fp-new", to:"fp-new-r"});
  assert.equal(reply.result.verification.state, "verified", JSON.stringify(reply.result.verification));
  const after = env.world.components;
  assert.deepEqual(after.u1.Footprint, {uuid:"fp-new-r", libraryUuid:"project"});
  const {Footprint:_a, ...restAfter} = after.u1, {Footprint:_b, ...restBefore} = before.u1;
  assert.deepEqual(restAfter, restBefore);
  assert.deepEqual(after.r1, before.r1);
  assert.deepEqual(env.log.writes.map(w => w.path), ["sch_PrimitiveComponent.modify"]);
  assert.deepEqual(env.log.writes[0].args[1], {footprint:{uuid:"fp-new", libraryUuid:"project"}});
  assert.equal(env.log.approvals, 1);
  // Stale binding (the target already changed) and other set fields are refused before any write.
  const stale = await bindEnv();
  const plan = bindPlan(stale.state);
  stale.world.components.u1.Footprint = {uuid:"fp-other", libraryUuid:"project"};
  const refused = await stale.call({op:"apply_plan", params:plan});
  assert.equal(refused.ok, false);
  assert.match(refused.error, /stale/);
  const extra = await bindEnv();
  const widened = bindPlan(extra.state, {set:{footprint:{uuid:"fp-new", libraryUuid:"project"}, designator:"U9"}});
  const invalid = await extra.call({op:"apply_plan", params:widened});
  assert.equal(invalid.ok, false);
  assert.match(invalid.error, /invalid component fields/);
  for (const e of [stale, extra]) {
    assert.equal(e.log.writes.length, 0);
    assert.equal(e.log.approvals, 0);
  }
});

test("footprint bind never touches pcb_* APIs", async () => {
  const env = await bindEnv();
  const reply = await env.call({op:"apply_plan", params:bindPlan(env.state)});
  assert.equal(reply.ok, true, reply.error);
  assert.deepEqual(env.log.pcbCalls, []);
  assert.equal(env.log.writes.some(w => /^(pcb_|lib_)/.test(w.path)), false);
  assert.equal(env.log.calls.some(c => /^lib_Footprint\.(create|modify|delete|update)/.test(c)), false);
  // A library or PCB step is not an executor op and is refused without any call.
  for (const op of ["footprint.update", "pcb.sync", "library.write"]) {
    const other = await bindEnv();
    const plan = bindPlan(other.state);
    plan.steps = [{op, id:"u1", before:other.state.components.u1, set:{}}];
    const refused = await other.call({op:"apply_plan", params:plan});
    assert.equal(refused.ok, false);
    assert.match(refused.error, /refused step 0: unknown op/);
    assert.equal(other.log.writes.length, 0);
    assert.deepEqual(other.log.pcbCalls, []);
    assert.equal(other.log.approvals, 0);
  }
});
