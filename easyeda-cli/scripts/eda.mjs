#!/usr/bin/env node
// easyeda-cli wrapper around the EasyEDA Pro built-in CLI (`easyeda-pro`).
// Zero dependencies. Enforces the response contract from
// https://prodocs.easyeda.com/docs/cli-for-ai.md :
//   - every response: top-level `ok` must be true
//   - `invoke`: ok:true only means the code ran -> inspect `value` too
//   - `format validate`: inspect value.ok / value.problems
// Every response is saved as evidence under <workdir>/.easyeda-cli/evidence/.
//
// Exit codes: 0 ok | 1 CLI ok:false | 2 business failure in value | 3 no JSON envelope / spawn error | 4 usage error

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { viewCli } from './view.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const SNIPPET_DIR = path.join(HERE, 'snippets');
const PRELUDE = path.join(SNIPPET_DIR, '_prelude.js');
const DEFAULT_PRINT = 12000;

// ---------- argument parsing ----------
// Flags that never take a value, so `--no-evidence doc api` keeps `doc` as the command.
const BOOL_FLAGS = new Set(['no-evidence', 'pretty', 'allow-empty', 'headless', 'lenient', 'help']);

function parseArgs(argv) {
  const pos = [];
  const opt = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const eq = a.indexOf('=');
      if (eq > 0) { opt[a.slice(2, eq)] = a.slice(eq + 1); continue; }
      const key = a.slice(2);
      const next = argv[i + 1];
      if (BOOL_FLAGS.has(key) || next === undefined || next.startsWith('--')) opt[key] = true;
      else { opt[key] = next; i++; }
    } else pos.push(a);
  }
  return { pos, opt };
}

// ---------- binary + workdir ----------
export function resolveBin(env = process.env) {
  if (env.EASYEDA_PRO_BIN) return env.EASYEDA_PRO_BIN;
  const exts = process.platform === 'win32' ? ['.exe', '.cmd', ''] : [''];
  for (const dir of (env.PATH || env.Path || '').split(path.delimiter)) {
    for (const ext of exts) {
      for (const name of ['easyeda-pro', 'lceda-pro']) {
        const p = path.join(dir, name + ext);
        try { if (dir && fs.statSync(p).isFile()) return p; } catch { /* next */ }
      }
    }
  }
  const fallbacks = process.platform === 'win32'
    ? ['C:/Program Files/easyeda-pro/easyeda-pro.exe', 'C:/Program Files/lceda-pro/lceda-pro.exe']
    : process.platform === 'darwin'
      ? ['/Applications/EasyEDA-Pro.app/Contents/MacOS/easyeda-pro']
      : ['/opt/easyeda-pro/easyeda-pro'];
  for (const p of fallbacks) { try { if (fs.statSync(p).isFile()) return p; } catch { /* next */ } }
  return null;
}

const fwd = (p) => p.replace(/\\/g, '/');

function workdirOf(opt) {
  return path.resolve(opt.workdir || process.env.EASYEDA_CLI_WORKDIR || process.cwd());
}
function stateDir(opt) { return path.join(workdirOf(opt), '.easyeda-cli'); }
function readState(opt) {
  try { return JSON.parse(fs.readFileSync(path.join(stateDir(opt), 'state.json'), 'utf8')); } catch { return {}; }
}
function writeState(opt, patch) {
  const dir = stateDir(opt);
  fs.mkdirSync(dir, { recursive: true });
  const s = { ...readState(opt), ...patch, updatedAt: new Date().toISOString() };
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify(s, null, 2));
  return s;
}

// ---------- running the CLI ----------
// Node refuses to start .cmd/.bat files without a shell (EINVAL since 18.20.2), so those go through cmd.exe with every argument quoted.
export function commandFor(bin, args) {
  if (/\.(m?js|cjs)$/i.test(bin)) return { cmd: process.execPath, argv: [bin, ...args], opts: {} };
  if (/\.(cmd|bat)$/i.test(bin)) { const q = (a) => `"${String(a).replace(/"/g, '\\"').replace(/%/g, '%%')}"`; return { cmd: process.env.ComSpec || 'cmd.exe', argv: ['/d', '/s', '/c', `"${[bin, ...args].map(q).join(' ')}"`], opts: { windowsVerbatimArguments: true } }; }
  return { cmd: bin, argv: args, opts: {} };
}
// True when this file was started directly, also through a symlink, a junction or another drive-letter case.
export function isMainFile(url) { if (!process.argv[1]) return false; const n = (p) => { let r = p; try { r = fs.realpathSync(p); } catch { /* keep */ } return process.platform === 'win32' ? r.toLowerCase() : r; }; return n(path.resolve(process.argv[1])) === n(fileURLToPath(url)); }

export function runCli(args, { env = process.env, timeoutMs } = {}) {
  const bin = resolveBin(env);
  if (!bin) return { kind: 'spawn', error: 'easyeda-pro executable not found. Install the EasyEDA Pro desktop client (https://easyeda.com/page/download) or set EASYEDA_PRO_BIN. Do not install it automatically: ask the user.' };
  const { cmd, argv, opts } = commandFor(bin, args);
  const r = spawnSync(cmd, argv, {
    ...opts, encoding: 'utf8', windowsHide: true, maxBuffer: 512 * 1024 * 1024,
    timeout: timeoutMs ? timeoutMs + 30000 : undefined, env,
  });
  if (r.error) return { kind: 'spawn', error: `${r.error.code || ''} ${r.error.message}`.trim(), stdout: r.stdout, stderr: r.stderr };
  return parseEnvelope(r.stdout, r.stderr, r.status);
}

export function parseEnvelope(stdout = '', stderr = '', status = 0) {
  const text = (stdout || '').trim();
  // The JSON envelope is the last JSON object on stdout; anything before it is noise.
  let env = null;
  try { env = JSON.parse(text); } catch {
    // Try each '{' from the first: the earliest start that parses to the end wins.
    for (let i = text.indexOf('{'); i >= 0; i = text.indexOf('{', i + 1)) {
      try { env = JSON.parse(text.slice(i)); break; } catch { /* try next */ }
    }
  }
  if (!env || typeof env !== 'object' || !('ok' in env)) {
    return { kind: 'noenvelope', stdout, stderr, status };
  }
  return { kind: 'envelope', env, stderr, status };
}

// Business-level check of an invoke value. Snippets return {ok:boolean, ...}.
export function checkInvokeValue(value, { allowEmpty = false } = {}) {
  if (value === undefined || value === null) {
    return allowEmpty ? null : 'invoke returned no value (undefined/null). Snippets must `return` a result object.';
  }
  if (typeof value === 'object') {
    if (value.ok === false) return value.error ? `${value.error.code || 'FAILED'}: ${value.error.message || JSON.stringify(value.error)}` : 'value.ok is false';
    if (value.error && value.ok !== true) return `value.error: ${typeof value.error === 'string' ? value.error : JSON.stringify(value.error)}`;
  }
  return null;
}

// ---------- evidence ----------
function saveEvidence(opt, step, record) {
  if (opt['no-evidence']) return null;
  const dir = path.join(stateDir(opt), 'evidence');
  fs.mkdirSync(dir, { recursive: true });
  const n = fs.readdirSync(dir).filter((f) => /^\d{3}-/.test(f)).length + 1;
  const safe = String(step || 'step').replace(/[^a-zA-Z0-9._-]+/g, '_').slice(0, 60);
  const file = path.join(dir, `${String(n).padStart(3, '0')}-${safe}.json`);
  fs.writeFileSync(file, JSON.stringify({ step, at: new Date().toISOString(), ...record }, null, 2));
  return file;
}

function emit(obj, opt) {
  const max = opt.print === undefined ? DEFAULT_PRINT : Number(opt.print);
  let s = JSON.stringify(obj, null, opt.pretty ? 2 : 0);
  if (max > 0 && s.length > max) {
    s = s.slice(0, max) + `\n... [truncated ${s.length - max} chars; full result in ${obj.evidence || 'evidence file'}]`;
  }
  process.stdout.write(s + '\n');
}

function finish(opt, step, record, code) {
  const file = saveEvidence(opt, step, record);
  emit({ ...record, evidence: file ? fwd(file) : undefined }, opt);
  return code;
}

// Interpret a raw CLI result, enforce top-level ok, return exit code.
function handleCli(res, opt, step, { invoke = false, validate = false, extra = {} } = {}) {
  if (res.kind === 'spawn') return finish(opt, step, { ok: false, stage: 'spawn', error: res.error, ...extra }, 3);
  if (res.kind === 'noenvelope') {
    return finish(opt, step, { ok: false, stage: 'envelope', error: 'No JSON envelope on stdout (e.g. ENAMETOOLONG, crash, or PowerShell capture). Raw output attached.', stdout: (res.stdout || '').slice(0, 4000), stderr: (res.stderr || '').slice(0, 4000), status: res.status, ...extra }, 3);
  }
  const env = res.env;
  if (env.ok !== true) return finish(opt, step, { ok: false, stage: 'cli', error: env.error, logs: env.logs, ...extra }, 1);
  if (invoke) {
    const why = checkInvokeValue(env.value, { allowEmpty: !!opt['allow-empty'] });
    if (why) return finish(opt, step, { ok: false, stage: 'value', error: why, value: env.value, logs: env.logs, durationMs: env.durationMs, ...extra }, 2);
  }
  if (validate && env.value && (env.value.ok === false || (env.value.problems && env.value.problems.length))) {
    return finish(opt, step, { ok: false, stage: 'value', error: 'format validate reported problems', value: env.value, ...extra }, 2);
  }
  return finish(opt, step, { ok: true, value: env.value, logs: env.logs && env.logs.length ? env.logs : undefined, durationMs: env.durationMs, ...extra }, 0);
}

// ---------- snippet handling ----------
function resolveSnippet(name) {
  const candidates = [name, `${name}.js`, path.join(SNIPPET_DIR, name), path.join(SNIPPET_DIR, `${name}.js`)];
  for (const c of candidates) { try { if (fs.statSync(c).isFile()) return path.resolve(c); } catch { /* next */ } }
  return null;
}

export function buildCode(snippetPath) {
  const prelude = fs.readFileSync(PRELUDE, 'utf8');
  const body = fs.readFileSync(snippetPath, 'utf8');
  return `${prelude}\n// ---- snippet: ${path.basename(snippetPath)} ----\n${body}\n`;
}

function snippetHeader(file) {
  const lines = fs.readFileSync(file, 'utf8').split(/\r?\n/);
  const out = [];
  for (const l of lines) { if (l.startsWith('//')) out.push(l.replace(/^\/\/\s?/, '')); else if (out.length) break; }
  return out;
}

function loadArgs(opt) {
  if (opt['args-file']) return JSON.parse(fs.readFileSync(opt['args-file'], 'utf8'));
  if (opt.args) return JSON.parse(opt.args);
  return {};
}

function sessionOf(opt) {
  return opt.session || process.env.EASYEDA_SESSION || readState(opt).session || null;
}

// ---------- commands ----------
const HELP = `easyeda-cli wrapper (node eda.mjs <command>)

  doctor                         Probe the client bridge (connected + versionMatch required)
  sessions                       List editor sessions (origin cli/user)
  open [--path P] [--headless]   Open a project (or bare editor); stores the session id in .easyeda-cli/state.json
  close [--session S]            Close a CLI-opened session with --destroy (refuses user sessions)
  use --session S                Make S the default session for this workdir (e.g. a user session, read-only work)
  list                           List bundled snippets with their descriptions
  run <snippet|file.js> [--args JSON | --args-file F] [--step NAME] [--timeout MS] [--allow-empty]
                                 Invoke prelude + snippet in the session; checks ok AND value
  doc api|format|external ...    Pass-through to \`easyeda-pro doc ...\` (checks ok)
  validate --file F [--lenient]  \`format validate\`, checks value.ok/problems
  tool <name> [--args JSON | --args-file F]
                                 High-level board tools, same as the MCP server: board_brief, explain_drc, find_blockers,
                                 propose_route, preview_proposal, apply_proposal, undo_proposal, save_and_verify, clean_teardrops
  raw [opts] -- <args...>        Any other easyeda-pro command, ok-checked (wrapper options go before --)
  view <text|ascii|svg|png> [--from F | --latest] [--view place|top|bottom|all|ratlines|drc] [--net N]
       [--region x0,y0,x1,y1] [--px 700] [--ascii] [--out FILE]
                                 Local views of the newest pcb-dump evidence (no editor call); \`view --help\`

Common: --workdir DIR (default cwd) --session ID --print N (0 = no limit) --pretty --no-evidence
Env: EASYEDA_PRO_BIN, EASYEDA_SESSION, EASYEDA_CLI_WORKDIR
Exit: 0 ok | 1 CLI ok:false | 2 business failure | 3 no envelope/spawn | 4 usage`;

export function main(argv) {
  const { pos, opt } = parseArgs(argv);
  const cmd = pos[0];
  // view has its own options (bare flags like --latest): hand it the raw arguments after the command.
  if (cmd === 'view') return viewCli(argv.slice(argv.indexOf('view') + 1), { workdir: workdirOf(opt) });
  if (!cmd || cmd === 'help' || opt.help) { process.stdout.write(HELP + '\n'); return cmd ? 0 : 4; }
  const timeout = opt.timeout ? Number(opt.timeout) : undefined;

  switch (cmd) {
    case 'doctor': {
      const res = runCli(['doctor']);
      if (res.kind === 'envelope' && res.env.ok && res.env.value) {
        const v = res.env.value;
        if (!v.connected) return finish(opt, 'doctor', { ok: false, stage: 'value', error: 'Bridge not connected: start the EasyEDA Pro client (or `open`), then retry. If it never connects, ask the user to start EasyEDA Pro manually.', value: v }, 2);
        if (v.versionMatch === false) return finish(opt, 'doctor', { ok: false, stage: 'value', error: 'versionMatch:false: restart the editor; upgrade the client if it persists.', value: v }, 2);
      }
      return handleCli(res, opt, 'doctor');
    }
    case 'sessions':
      return handleCli(runCli(['session', 'list']), opt, 'sessions');
    case 'open': {
      const a = ['open'];
      if (opt.path) a.push('--path', fwd(String(opt.path)));
      if (opt.headless) a.push('--headless', 'true');
      const res = runCli(a, { timeoutMs: 180000 });
      const code = handleCli(res, opt, 'open');
      if (code === 0) {
        const v = res.env.value;
        const sid = (v && (v.sessionId || v.id)) || (typeof v === 'string' ? v : null);
        if (sid) writeState(opt, { session: sid, sessionOrigin: 'cli', projectPath: opt.path || null });
      }
      return code;
    }
    case 'use': {
      if (!opt.session) { process.stderr.write('use needs --session\n'); return 4; }
      const list = runCli(['session', 'list']);
      const s = list.kind === 'envelope' && Array.isArray(list.env.value) ? list.env.value.find((x) => x.sessionId === opt.session) : null;
      if (!s) return finish(opt, 'use', { ok: false, error: `session ${opt.session} not found in session list` }, 2);
      writeState(opt, { session: s.sessionId, sessionOrigin: s.origin, projectPath: s.path });
      return finish(opt, 'use', { ok: true, value: s }, 0);
    }
    case 'close': {
      const sid = sessionOf(opt);
      if (!sid) { process.stderr.write('no session to close\n'); return 4; }
      const list = runCli(['session', 'list']);
      const s = list.kind === 'envelope' && Array.isArray(list.env.value) ? list.env.value.find((x) => x.sessionId === sid) : null;
      if (s && s.origin !== 'cli') {
        return finish(opt, 'close', { ok: false, error: `Refusing: session ${sid} was opened by the user (origin ${s.origin}). Never close user sessions without asking; unsaved edits would be lost.` }, 2);
      }
      const code = handleCli(runCli(['session', 'close', '--session', sid, '--destroy']), opt, 'close');
      if (code === 0) writeState(opt, { session: null, sessionOrigin: null });
      return code;
    }
    case 'list': {
      const files = fs.readdirSync(SNIPPET_DIR).filter((f) => f.endsWith('.js') && !f.startsWith('_')).sort();
      for (const f of files) {
        const h = snippetHeader(path.join(SNIPPET_DIR, f));
        process.stdout.write(`${f.replace(/\.js$/, '')}\n  ${h.join('\n  ')}\n`);
      }
      return 0;
    }
    case 'run': {
      const name = pos[1];
      if (!name) { process.stderr.write('run needs a snippet name or file\n'); return 4; }
      const file = resolveSnippet(name);
      if (!file) { process.stderr.write(`snippet not found: ${name} (see \`list\`)\n`); return 4; }
      const sid = sessionOf(opt);
      if (!sid) { process.stderr.write('no session: run `open` or `use --session <id>` first, or pass --session\n'); return 4; }
      let args;
      try { args = loadArgs(opt); } catch (e) { process.stderr.write(`bad --args JSON: ${e.message}\n`); return 4; }
      if (args === null || typeof args !== 'object' || Array.isArray(args)) { process.stderr.write('--args must be a JSON object\n'); return 4; }
      const step = opt.step || path.basename(file).replace(/\.js$/, '');
      const tmpDir = path.join(stateDir(opt), 'tmp');
      fs.mkdirSync(tmpDir, { recursive: true });
      const codeFile = path.join(tmpDir, `${step.replace(/[^a-zA-Z0-9._-]+/g, '_')}.js`);
      fs.writeFileSync(codeFile, buildCode(file));
      const a = ['invoke', '--session', sid, '--code-file', fwd(codeFile), '--args', JSON.stringify(args)];
      if (timeout) a.push('--timeout', String(timeout));
      return handleCli(runCli(a, { timeoutMs: timeout || 60000 }), opt, step, { invoke: true, extra: { snippet: path.basename(file), args } });
    }
    case 'tool': return toolCmd(pos[1], opt);
    case 'doc': {
      const rest = argv.slice(argv.indexOf('doc'));
      const res = runCli(rest.filter((x) => !['--pretty'].includes(x) && !x.startsWith('--print') && !x.startsWith('--workdir')));
      return handleCli(res, { ...opt, 'no-evidence': true }, 'doc');
    }
    case 'validate': {
      if (!opt.file) { process.stderr.write('validate needs --file\n'); return 4; }
      const a = ['format', 'validate', '--file', fwd(String(opt.file))];
      if (opt.lenient) a.push('--lenient');
      return handleCli(runCli(a), opt, 'validate', { validate: true });
    }
    case 'raw': {
      const i = argv.indexOf('--');
      const rest = i >= 0 ? argv.slice(i + 1) : pos.slice(1);
      if (rest[0] === 'invoke') { process.stderr.write('use `run` for invoke (it adds the prelude and value checks)\n'); return 4; }
      return handleCli(runCli(rest, { timeoutMs: timeout }), opt, opt.step || `raw-${rest[0] || ''}`);
    }
    default:
      process.stderr.write(`unknown command: ${cmd}\n\n${HELP}\n`);
      return 4;
  }
}

// Loaded on demand: lib/bridge.mjs imports this file.
async function toolCmd(name, opt) {
  const { TOOLS, callTool } = await import('./lib/tools.mjs'); const { makeContext } = await import('./lib/bridge.mjs');
  if (!name || !TOOLS[name]) { process.stderr.write(`tool needs a name: ${Object.keys(TOOLS).join(', ')}\n`); return 4; }
  let args; try { args = loadArgs(opt); } catch (e) { process.stderr.write(`bad --args JSON: ${e.message}\n`); return 4; }
  const r = await callTool(makeContext({ workdir: workdirOf(opt), session: sessionOf(opt) || undefined }), name, args); delete r.image;
  return finish(opt, 'tool-' + name, r, r.ok === false ? 2 : 0);
}

const isMain = isMainFile(import.meta.url);
if (isMain) Promise.resolve(main(process.argv.slice(2))).then((c) => { process.exitCode = c; });
