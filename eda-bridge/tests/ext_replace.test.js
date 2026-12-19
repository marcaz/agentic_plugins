"use strict";
// EB-001 device replacement through the guarded sheet-edit executor in the simulated editor. Synthetic data only.
const test = require("node:test");
const assert = require("node:assert/strict");
const fake = require("./fake_editor.js");

const IDENTITY = ["Designator","UniqueId","X","Y","Rotation","Mirror","AddIntoBom","AddIntoPcb","Symbol","SubPartName",
  "Component","PrimitiveLock","GroupId"];
const SET = {manufacturer:"Other Co", manufacturerId:"OC-200", supplier:"Example Supplier", supplierId:"S-NEW",
  name:"Device U1 B"};

async function replace(opts = {}, set = SET) {
  const env = await fake.boot(opts);
  const state = await env.call({op:"sheet_state"});
  assert.equal(state.ok, true, state.error);
  const s = state.result;
  const before = JSON.parse(JSON.stringify(env.world.components.u1));
  const pins = env.connectivity();
  const step = {op:"component.modify", id:"u1", before:s.components.u1, set};
  const reply = await env.call({op:"apply_plan", params:fake.planFrom(s, {edit:"device-replace", steps:[step]})});
  return {env, reply, before, pins};
}

test("replace modifies attributes only and preserves designator, unique ID, placement, BOM and PCB flags", async () => {
  const {env, reply, before, pins} = await replace();
  assert.equal(reply.ok, true, reply.error);
  const [row] = reply.result.rows;
  assert.equal(row.status, "completed", row.error);
  assert.equal(row.unverified, undefined);
  assert.equal(reply.result.verification.state, "verified", JSON.stringify(reply.result.verification));
  const u1 = env.world.components.u1;
  for (const field of IDENTITY) assert.deepEqual(u1[field], before[field], field);
  assert.deepEqual(u1.Footprint, before.Footprint);                    // footprint "keep"
  assert.deepEqual([u1.Manufacturer, u1.ManufacturerId, u1.Supplier, u1.SupplierId, u1.Name],
    ["Other Co", "OC-200", "Example Supplier", "S-NEW", "Device U1 B"]);
  assert.deepEqual(env.connectivity(), pins);                          // all connections unchanged
  assert.deepEqual(env.log.writes.map(w => w.path), ["sch_PrimitiveComponent.modify"]);
  assert.deepEqual(env.log.pcbCalls, []);
  assert.equal(env.log.approvals, 1);
});

test("replace: a native modify that moves the part or changes its designator is reported, not accepted", async () => {
  for (const field of ["Designator", "X", "AddIntoPcb"]) {
    let env;
    const opts = {fail:{"sch_PrimitiveComponent.modify":() => {
      const u1 = env.world.components.u1;
      u1[field] = field === "Designator" ? "U9" : field === "X" ? u1.X + 1 : !u1.AddIntoPcb;
    }}};
    env = await fake.boot(opts);
    const s = (await env.call({op:"sheet_state"})).result;
    const step = {op:"component.modify", id:"u1", before:s.components.u1, set:SET};
    const reply = await env.call({op:"apply_plan", params:fake.planFrom(s, {edit:"device-replace", steps:[step]})});
    assert.equal(reply.ok, true, reply.error);
    assert.equal(reply.result.rows[0].status, "uncertain", field);
    assert.match(reply.result.rows[0].error, new RegExp("preserved field changed: " + field));
    assert.notEqual(reply.result.verification.state, "verified");
    assert.equal(env.log.writes.length, 1);                            // never retried
  }
});
