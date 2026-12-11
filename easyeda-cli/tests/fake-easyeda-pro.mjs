// Fake `easyeda-pro` CLI for tests. Behaviour driven by env FAKE_MODE.
// Appends each call's argv as one JSON line to the file named by FAKE_ARGV_FILE.
import fs from 'node:fs';

const argv = process.argv.slice(2);
if (process.env.FAKE_ARGV_FILE) fs.appendFileSync(process.env.FAKE_ARGV_FILE, JSON.stringify(argv) + '\n');
const mode = process.env.FAKE_MODE || 'ok';
const flag = (n) => { const i = argv.indexOf(n); return i >= 0 ? argv[i + 1] : undefined; };
const out = (o) => process.stdout.write(JSON.stringify(o) + '\n');

if (mode === 'noenvelope') { process.stdout.write('this is not json\n'); process.exit(0); }
if (mode === 'cli-fail') { out({ ok: false, error: { code: 'BOOM', message: 'cli failed' }, logs: ['l1'] }); process.exit(1); }
if (mode === 'noise-then-json') process.stdout.write('some banner noise\nmore noise\n');

const cmd = argv[0];
if (cmd === 'doctor') {
  out({ ok: true, value: { connected: mode !== 'doctor-disconnected', versionMatch: true } });
} else if (cmd === 'session' && argv[1] === 'list') {
  out({ ok: true, value: [{ sessionId: 'S', origin: mode === 'session-list-user' ? 'user' : 'cli', path: '/proj' }] });
} else if (cmd === 'session' && argv[1] === 'close') {
  out({ ok: true, value: { closed: flag('--session') } });
} else if (cmd === 'invoke') {
  if (mode === 'value-fail') out({ ok: true, value: { ok: false, error: { code: 'E1', message: 'bad thing' } }, durationMs: 1 });
  else if (mode === 'value-undefined') out({ ok: true, durationMs: 1 });
  else {
    const code = fs.readFileSync(flag('--code-file'), 'utf8');
    out({ ok: true, value: { ok: true, len: code.length, args: JSON.parse(flag('--args')) }, durationMs: 1 });
  }
} else {
  out({ ok: true, value: { echo: argv } });
}
