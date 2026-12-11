import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { decide } from '../hooks/guard.mjs';

const GUARD = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'hooks', 'guard.mjs');
const bash = (command) => ({ tool_name: 'Bash', tool_input: { command } });
const ps = (command) => ({ tool_name: 'PowerShell', tool_input: { command } });

test('ask: order-url via eda.mjs', () => {
  assert.equal(decide(bash('node /p/scripts/eda.mjs run order-url --session S')).decision, 'ask');
  assert.equal(decide(ps('node C:\\p\\scripts\\eda.mjs run order-url')).decision, 'ask');
});
test('ask: getPcbOrderUrl', () => {
  assert.equal(decide(bash('easyeda-pro invoke --code "eda.pcb_Document.getPcbOrderUrl()"')).decision, 'ask');
});
test('ask: session abort', () => {
  assert.equal(decide(bash('easyeda-pro session abort --session x')).decision, 'ask');
});
test('ask: deleteProject and friends', () => {
  assert.equal(decide(bash('easyeda-pro invoke --code "eda.dmt_Project.deleteProject(1)"')).decision, 'ask');
  assert.equal(decide(bash('node eda.mjs run x --args deleteSchematic')).decision, 'ask');
  assert.equal(decide(bash('node eda.mjs run x --args deleteFileInFileSystem')).decision, 'ask');
});
test('deny: PowerShell calling easyeda-pro directly', () => {
  assert.equal(decide(ps('easyeda-pro doctor')).decision, 'deny');
  assert.equal(decide(ps('& "C:\\Program Files\\easyeda-pro\\easyeda-pro.exe" doctor')).decision, 'deny');
  assert.equal(decide(ps('lceda-pro doctor')).decision, 'deny');
});
test('allow: PowerShell via eda.mjs', () => {
  assert.equal(decide(ps('node C:/plugin/scripts/eda.mjs doctor')), null);
});
test('allow: Bash easyeda-pro doctor', () => {
  assert.equal(decide(bash('easyeda-pro doctor')), null);
});
test('allow: unrelated commands and non-shell tools', () => {
  assert.equal(decide(bash('ls -la')), null);
  assert.equal(decide(ps('Get-ChildItem')), null);
  assert.equal(decide(bash('git commit -m "delete project"')), null);
  assert.equal(decide({ tool_name: 'Read', tool_input: { command: 'easyeda-pro session abort' } }), null);
  assert.equal(decide({ tool_name: 'Edit', tool_input: { file_path: 'x' } }), null);
  assert.equal(decide({ tool_name: 'Bash', tool_input: {} }), null);
  assert.equal(decide({}), null);
  assert.equal(decide(null), null);
  assert.equal(decide(undefined), null);
});

function runGuard(stdin) {
  return spawnSync(process.execPath, [GUARD], { input: stdin, encoding: 'utf8' });
}
test('script: prints hook JSON for ask and deny', () => {
  let r = runGuard(JSON.stringify(bash('easyeda-pro session abort --session x')));
  assert.equal(r.status, 0);
  let o = JSON.parse(r.stdout);
  assert.equal(o.hookSpecificOutput.hookEventName, 'PreToolUse');
  assert.equal(o.hookSpecificOutput.permissionDecision, 'ask');
  assert.match(o.hookSpecificOutput.permissionDecisionReason, /abort/);
  r = runGuard(JSON.stringify(ps('easyeda-pro doctor')));
  o = JSON.parse(r.stdout);
  assert.equal(o.hookSpecificOutput.permissionDecision, 'deny');
});
test('script: prints nothing for allowed command or bad input', () => {
  assert.equal(runGuard(JSON.stringify(bash('easyeda-pro doctor'))).stdout, '');
  assert.equal(runGuard(JSON.stringify(bash('ls'))).stdout, '');
  const r = runGuard('not json');
  assert.equal(r.stdout, '');
  assert.equal(r.status, 0);
});
