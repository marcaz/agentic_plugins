// Runs plugin snippets in the editor through the `easyeda-pro` CLI and picks the session.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { resolveBin, commandFor, parseEnvelope, buildCode, checkInvokeValue, SNIPPET_DIR } from '../eda.mjs';
import { svgToPng } from '../view.mjs';
import { ToolError } from './tools.mjs';

// Asynchronous, so that the MCP server still answers pings while the editor works.
function runAsync(args, timeoutMs) {
  const bin = resolveBin(); if (!bin) return Promise.resolve({ kind: 'spawn', error: 'easyeda-pro executable not found. Install the EasyEDA Pro desktop client or set EASYEDA_PRO_BIN.' });
  return new Promise((done) => {
    let c; const { cmd, argv, opts } = commandFor(bin, args); try { c = spawn(cmd, argv, { windowsHide: true, ...opts }); } catch (e) { done({ kind: 'spawn', error: `${e.code || ''} ${e.message}` }); return; }
    const out = []; let late = false; const t = setTimeout(() => { late = true; c.kill(); }, timeoutMs + 30000); c.stdout.on('data', (d) => out.push(d)); c.stderr.resume(); c.on('error', (e) => { clearTimeout(t); done({ kind: 'spawn', error: `${e.code || ''} ${e.message}` }); }); c.on('close', (code) => { clearTimeout(t); done(late ? { kind: 'spawn', error: 'ETIMEDOUT no answer from the client' } : parseEnvelope(Buffer.concat(out).toString('utf8'), '', code)); });
  });
}
const LATE = 'the code may still be running in the editor and acts on the active tab: do not switch tabs, read the board again before repeating a write';
async function cli(args, { timeoutMs = 60000 } = {}) {
  const r = await runAsync(args, timeoutMs);
  if (r.kind === 'spawn') { if (/ETIMEDOUT/.test(r.error)) throw new ToolError('TIMEOUT', r.error, LATE); const missing = /not found|ENOENT/.test(r.error); throw new ToolError(missing ? 'NO_CLIENT' : 'CLIENT_START_FAILED', r.error, missing ? 'ask the user whether EasyEDA Pro is installed and running' : 'the easyeda-pro command could not be started: set EASYEDA_PRO_BIN to its .exe'); }
  if (r.kind === 'noenvelope') throw new ToolError('NO_ANSWER', 'the EasyEDA client gave no JSON answer', 'run doctor');
  if (r.env.ok !== true) { const e = r.env.error || {}; throw new ToolError(e.code || 'CLI_ERROR', e.message || 'the client reported an error', /TIMEOUT/.test(e.code || '') ? LATE : undefined); }
  return r.env.value;
}
export async function pickSession(wanted) {
  const list = await cli(['session', 'list'], { timeoutMs: 20000 }) || []; if (wanted) { if (list.some((s) => s.sessionId === wanted)) return wanted; throw new ToolError('NO_SESSION', 'session ' + wanted + ' is not open'); }
  if (list.length === 1) return list[0].sessionId;
  throw new ToolError('NO_SESSION', list.length ? 'several EasyEDA windows are open: ' + list.map((s) => `${s.sessionId} (${s.title || s.path || s.origin})`).join('; ') : 'no EasyEDA window is open', list.length ? 'ask the user which one, then pass session' : 'ask the user to open the project');
}
export function makeContext({ workdir, session } = {}) {
  const dir = path.join(path.resolve(workdir), '.easyeda-cli'); let sid = null;
  return {
    dir,
    async run(name, args, timeoutMs = 60000) {
      if (!sid) sid = await pickSession(session); const tmp = path.join(dir, 'tmp'); fs.mkdirSync(tmp, { recursive: true }); const f = path.join(tmp, `${name}-${process.pid}-${Date.now()}.js`);
      // Arguments go into the file: a proposal can be longer than a Windows command line allows (32 KB).
      fs.writeFileSync(f, `const __ARGS__ = ${JSON.stringify({ ...args, deadline: Date.now() + timeoutMs - 3000 })};\n` + buildCode(path.join(SNIPPET_DIR, name + '.js')).replace("const A = (typeof __CLI__ !== 'undefined' && __CLI__ && __CLI__.args) || {};", 'const A = __ARGS__;'));
      try { const v = await cli(['invoke', '--session', sid, '--code-file', f.replace(/\\/g, '/'), '--timeout', String(timeoutMs)], { timeoutMs }); const why = checkInvokeValue(v); if (why) { const { ok, error, ...extra } = v || {}; void ok; throw new ToolError((error && error.code) || 'FAILED', (error && error.message) || why, undefined, extra); } return v; } finally { fs.rmSync(f, { force: true }); }
    },
    png(svg, png, size) { const r = svgToPng(svg, png, size); return r.ok ? png : null; },
  };
}
export const defaultWorkdir = () => process.env.EASYEDA_CLI_WORKDIR || process.env.CLAUDE_PLUGIN_DATA || path.join(os.homedir(), '.easyeda-cli-work');
