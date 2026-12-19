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
