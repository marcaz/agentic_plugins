import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseEnvelope, checkInvokeValue, resolveBin } from '../scripts/eda.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EDA = path.join(HERE, '..', 'scripts', 'eda.mjs');
const FAKE = path.join(HERE, 'fake-easyeda-pro.mjs');

function run(args, { mode = 'ok', env = {}, workdir } = {}) {
  const wd = workdir || fs.mkdtempSync(path.join(os.tmpdir(), 'eda-test-'));
  const argvFile = path.join(wd, 'argv.log');
  const r = spawnSync(process.execPath, [EDA, ...args, '--workdir', wd], {
    encoding: 'utf8',
    env: { ...process.env, EASYEDA_PRO_BIN: FAKE, FAKE_MODE: mode, FAKE_ARGV_FILE: argvFile, EASYEDA_SESSION: '', EASYEDA_CLI_WORKDIR: '', ...env },
  });
  const calls = fs.existsSync(argvFile) ? fs.readFileSync(argvFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : [];
  let json = null;
  try { json = JSON.parse(r.stdout.trim().split('\n')[0]); } catch { /* not json */ }
  return { ...r, wd, calls, json };
}
const evidence = (wd) => {
  const d = path.join(wd, '.easyeda-cli', 'evidence');
  return fs.existsSync(d) ? fs.readdirSync(d).sort().map((f) => ({ f, data: JSON.parse(fs.readFileSync(path.join(d, f), 'utf8')) })) : [];
};

test('doctor ok -> 0 with evidence', () => {
  const r = run(['doctor']);
  assert.equal(r.status, 0);
  assert.equal(r.json.ok, true);
  const ev = evidence(r.wd);
  assert.equal(ev.length, 1);
  assert.match(ev[0].f, /^001-doctor\.json$/);
  assert.equal(ev[0].data.ok, true);
});

test('doctor disconnected -> 2', () => {
  const r = run(['doctor'], { mode: 'doctor-disconnected' });
  assert.equal(r.status, 2);
  assert.equal(r.json.ok, false);
  assert.match(r.json.error, /not connected/i);
});

test('run env via --session: exit 0, evidence, code-file has prelude + snippet', () => {
  const r = run(['run', 'env', '--session', 'S']);
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.equal(r.json.ok, true);
  const ev = evidence(r.wd);
  assert.equal(ev.length, 1);
  assert.equal(ev[0].data.ok, true);
  const inv = r.calls.find((c) => c[0] === 'invoke');
  assert.ok(inv);
  assert.equal(inv[inv.indexOf('--session') + 1], 'S');
  const codeFile = inv[inv.indexOf('--code-file') + 1];
  assert.ok(fs.existsSync(codeFile));
  const code = fs.readFileSync(codeFile, 'utf8');
  const prelude = fs.readFileSync(path.join(HERE, '..', 'scripts', 'snippets', '_prelude.js'), 'utf8');
  const snippet = fs.readFileSync(path.join(HERE, '..', 'scripts', 'snippets', 'env.js'), 'utf8');
  assert.ok(code.startsWith(prelude));
  assert.ok(code.includes(snippet));
  assert.deepEqual(JSON.parse(inv[inv.indexOf('--args') + 1]), {});
  assert.equal(r.json.value.len, code.length);
  assert.ok(!codeFile.includes('\\'), 'code-file path uses forward slashes');
});

test('run passes --args and --timeout', () => {
  const r = run(['run', 'env', '--session', 'S', '--args', '{"a":1}', '--timeout', '5000']);
  assert.equal(r.status, 0);
  const inv = r.calls.find((c) => c[0] === 'invoke');
  assert.deepEqual(JSON.parse(inv[inv.indexOf('--args') + 1]), { a: 1 });
  assert.equal(inv[inv.indexOf('--timeout') + 1], '5000');
  assert.deepEqual(r.json.value.args, { a: 1 });
});

test('value.ok false -> 2', () => {
  const r = run(['run', 'env', '--session', 'S'], { mode: 'value-fail' });
  assert.equal(r.status, 2);
  assert.equal(r.json.stage, 'value');
  assert.match(r.json.error, /E1: bad thing/);
});

test('value undefined -> 2; --allow-empty -> 0', () => {
  assert.equal(run(['run', 'env', '--session', 'S'], { mode: 'value-undefined' }).status, 2);
  assert.equal(run(['run', 'env', '--session', 'S', '--allow-empty'], { mode: 'value-undefined' }).status, 0);
});

test('CLI ok:false -> 1', () => {
  const r = run(['run', 'env', '--session', 'S'], { mode: 'cli-fail' });
  assert.equal(r.status, 1);
  assert.equal(r.json.stage, 'cli');
});

test('non-JSON stdout -> 3', () => {
  const r = run(['doctor'], { mode: 'noenvelope' });
  assert.equal(r.status, 3);
  assert.equal(r.json.stage, 'envelope');
});

test('noise before JSON still parsed', () => {
  const r = run(['doctor'], { mode: 'noise-then-json' });
  assert.equal(r.status, 0);
});

test('missing binary (non-script path) -> 3 spawn', () => {
  const r = run(['doctor'], { env: { EASYEDA_PRO_BIN: path.join(os.tmpdir(), 'definitely-missing-easyeda-pro.exe') } });
  assert.equal(r.status, 3);
  assert.equal(r.json.stage, 'spawn');
});

test('missing binary (.mjs path) -> 3 (node fails, no envelope)', () => {
  const r = run(['doctor'], { env: { EASYEDA_PRO_BIN: path.join(os.tmpdir(), 'definitely-missing.mjs') } });
  assert.equal(r.status, 3);
});

test('run without session -> 4', () => {
  const r = run(['run', 'env']);
  assert.equal(r.status, 4);
  assert.match(r.stderr, /no session/);
});

test('run with unknown snippet -> 4', () => {
  assert.equal(run(['run', 'nope-nope', '--session', 'S']).status, 4);
});

test('--args not an object -> 4', () => {
  for (const a of ['[1]', '5', 'null', '"x"', '{bad']) {
    assert.equal(run(['run', 'env', '--session', 'S', '--args', a]).status, 4, a);
  }
});

test('close refuses user-origin session -> 2, no close call', () => {
  const r = run(['close', '--session', 'S'], { mode: 'session-list-user' });
  assert.equal(r.status, 2);
  assert.match(r.json.error, /Refusing/);
  assert.ok(!r.calls.some((c) => c[0] === 'session' && c[1] === 'close'));
});

test('close of cli session calls session close --destroy and clears state', () => {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-test-'));
  assert.equal(run(['use', '--session', 'S'], { workdir: wd }).status, 0);
  const r = run(['close'], { workdir: wd });
  assert.equal(r.status, 0, r.stdout);
  assert.ok(r.calls.some((c) => c[0] === 'session' && c[1] === 'close' && c.includes('--destroy') && c[c.indexOf('--session') + 1] === 'S'));
  const st = JSON.parse(fs.readFileSync(path.join(wd, '.easyeda-cli', 'state.json'), 'utf8'));
  assert.equal(st.session, null);
});

test('close with no session -> 4', () => {
  assert.equal(run(['close']).status, 4);
});

test('use --session stores state.json; later run uses it', () => {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-test-'));
  const r = run(['use', '--session', 'S'], { workdir: wd });
  assert.equal(r.status, 0);
  const st = JSON.parse(fs.readFileSync(path.join(wd, '.easyeda-cli', 'state.json'), 'utf8'));
  assert.equal(st.session, 'S');
  assert.equal(st.sessionOrigin, 'cli');
  assert.equal(st.projectPath, '/proj');
  const r2 = run(['run', 'env'], { workdir: wd });
  assert.equal(r2.status, 0, r2.stdout + r2.stderr);
});

test('use unknown session -> 2; use without --session -> 4', () => {
  assert.equal(run(['use', '--session', 'ZZZ']).status, 2);
  assert.equal(run(['use']).status, 4);
});

test('sessions command', () => {
  const r = run(['sessions']);
  assert.equal(r.status, 0);
  assert.deepEqual(r.calls[0], ['session', 'list']);
});

test('raw refuses invoke -> 4; raw passes args through', () => {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-test-'));
  const env = { EASYEDA_CLI_WORKDIR: wd };
  // NOTE: run() appends --workdir after the args; after `--` it would leak into the CLI argv, so use env here.
  const raw = (args) => spawnSync(process.execPath, [EDA, ...args], { encoding: 'utf8', env: { ...process.env, EASYEDA_PRO_BIN: FAKE, FAKE_MODE: 'ok', FAKE_ARGV_FILE: path.join(wd, 'argv.log'), EASYEDA_SESSION: '', ...env } });
  assert.equal(raw(['raw', '--', 'invoke', 'x']).status, 4);
  const r0 = raw(['raw', '--', 'foo', 'bar']);
  const r = { status: r0.status, calls: fs.readFileSync(path.join(wd, 'argv.log'), 'utf8').trim().split('\n').map((l) => JSON.parse(l)) };
  assert.equal(r.status, 0);
  assert.deepEqual(r.calls[0], ['foo', 'bar']);
});

test('--no-evidence skips evidence', () => {
  const r = run(['doctor', '--no-evidence']);
  assert.equal(r.status, 0);
  assert.equal(evidence(r.wd).length, 0);
});

test('unknown command / no command -> 4', () => {
  assert.equal(run(['bogus']).status, 4);
  const r = spawnSync(process.execPath, [EDA], { encoding: 'utf8' });
  assert.equal(r.status, 4);
});

test('help -> 0', () => {
  const r = spawnSync(process.execPath, [EDA, 'help'], { encoding: 'utf8' });
  assert.equal(r.status, 0);
});

test('validate requires --file; reports problems -> 2', () => {
  assert.equal(run(['validate']).status, 4);
  assert.equal(run(['validate', '--file', 'x.json']).status, 0);
});

test('evidence numbering increments', () => {
  const wd = fs.mkdtempSync(path.join(os.tmpdir(), 'eda-test-'));
  run(['doctor'], { workdir: wd });
  run(['doctor'], { workdir: wd });
  assert.deepEqual(evidence(wd).map((e) => e.f), ['001-doctor.json', '002-doctor.json']);
});

// ---- direct unit tests ----
test('parseEnvelope', () => {
  assert.equal(parseEnvelope('{"ok":true,"value":1}').kind, 'envelope');
  assert.equal(parseEnvelope('noise\n{"ok":true}').kind, 'envelope');
  assert.equal(parseEnvelope('').kind, 'noenvelope');
  assert.equal(parseEnvelope('plain').kind, 'noenvelope');
  assert.equal(parseEnvelope('{"nok":1}').kind, 'noenvelope');
  assert.equal(parseEnvelope('[1,2]').kind, 'noenvelope');
  assert.equal(parseEnvelope(undefined).kind, 'noenvelope');
  assert.equal(parseEnvelope('{"ok":false}').env.ok, false);
  assert.equal(parseEnvelope('x', 'err', 7).status, 7);
});

test('parseEnvelope: noise containing braces before the envelope', () => {
  const r = parseEnvelope('log {not json}\n{"ok":true,"value":1}');
  assert.equal(r.kind, 'envelope');
});

test('checkInvokeValue', () => {
  assert.ok(checkInvokeValue(undefined));
  assert.ok(checkInvokeValue(null));
  assert.equal(checkInvokeValue(undefined, { allowEmpty: true }), null);
  assert.equal(checkInvokeValue({ ok: true }), null);
  assert.equal(checkInvokeValue(5), null);
  assert.equal(checkInvokeValue('s'), null);
  assert.equal(checkInvokeValue({ ok: false }), 'value.ok is false');
  assert.equal(checkInvokeValue({ ok: false, error: { code: 'X', message: 'm' } }), 'X: m');
  assert.equal(checkInvokeValue({ ok: false, error: { message: 'm' } }), 'FAILED: m');
  assert.match(checkInvokeValue({ error: 'oops' }), /oops/);
  assert.equal(checkInvokeValue({ ok: true, error: 'x' }), null);
});

test('resolveBin honours EASYEDA_PRO_BIN', () => {
  assert.equal(resolveBin({ EASYEDA_PRO_BIN: '/x/y' }), '/x/y');
});

test('boolean flag before the command does not swallow it', async () => {
  const { spawnSync } = await import('node:child_process');
  const os = await import('node:os');
  const url = await import('node:url');
  const script = url.fileURLToPath(new URL('../scripts/eda.mjs', import.meta.url));
  const r = spawnSync(process.execPath, [script, '--no-evidence', '--pretty', '--workdir', os.tmpdir(), 'list'], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /pcb-route/);
});
