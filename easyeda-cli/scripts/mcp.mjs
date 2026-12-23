#!/usr/bin/env node
// MCP server of the easyeda-cli plugin (stdio, newline-delimited JSON-RPC 2.0, no dependencies).
// It offers the high-level tools of scripts/lib/tools.mjs, so sessions without a shell on this PC can use them too.
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';
import { TOOLS, callTool } from './lib/tools.mjs';
import { isMainFile } from './eda.mjs';
import { makeContext, defaultWorkdir } from './lib/bridge.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VERSION = (() => { try { return JSON.parse(fs.readFileSync(path.join(HERE, '..', '.claude-plugin', 'plugin.json'), 'utf8')).version; } catch { return '0'; } })();
const COMMON = { session: { type: 'string', description: 'editor session id; only needed when several EasyEDA windows are open' }, workdir: { type: 'string', description: 'folder on this PC for proposals and pictures; default: the plugin data folder' } };
const INSTRUCTIONS = 'EasyEDA Pro board tools. Order: board_brief, explain_drc, find_blockers when a pad is stuck, propose_route (offline), preview_proposal, ask the user, apply_proposal, save_and_verify. Never write track coordinates yourself: propose_route checks the clearances. The editor DRC has the last word. Units are mil.';

export const toolList = () => Object.entries(TOOLS).map(([name, t]) => ({ name, description: t.description, inputSchema: { type: 'object', properties: { ...t.input, ...COMMON }, ...(t.required ? { required: t.required } : {}), additionalProperties: false }, annotations: { readOnlyHint: !t.write, destructiveHint: t.write, idempotentHint: !t.write, openWorldHint: false } }));

export async function handle(msg, makeCtx = makeContext) {
  const { id, method, params = {} } = msg; const ok = (result) => ({ jsonrpc: '2.0', id, result });
  if (method === 'initialize') return ok({ protocolVersion: params.protocolVersion || '2025-06-18', capabilities: { tools: {} }, serverInfo: { name: 'easyeda', version: VERSION }, instructions: INSTRUCTIONS });
  if (method === 'ping') return ok({}); if (method === 'tools/list') return ok({ tools: toolList() });
  if (method === 'tools/call') {
    if (!TOOLS[params.name]) return { jsonrpc: '2.0', id, error: { code: -32602, message: 'unknown tool: ' + params.name } };
    const { session, workdir, ...args } = params.arguments || {}; const r = await callTool(makeCtx({ session, workdir: workdir || defaultWorkdir() }), params.name, args); const content = []; const img = r.image; delete r.image;
    content.push({ type: 'text', text: JSON.stringify(r) }); if (img) { try { const b = fs.readFileSync(img); if (b.length < 900000) content.push({ type: 'image', data: b.toString('base64'), mimeType: 'image/png' }); } catch { /* the text names the file */ } }
    return ok({ content, isError: r.ok === false });
  }
  if (id === undefined) return null; // notification
  return { jsonrpc: '2.0', id, error: { code: -32601, message: 'method not found: ' + method } };
}

function serve() {
  const send = (o) => process.stdout.write(JSON.stringify(o) + '\n'); let queue = Promise.resolve(); // one call at a time: one writer on the board
  readline.createInterface({ input: process.stdin }).on('line', (line) => {
    if (!line.trim()) return; let m; try { m = JSON.parse(line); } catch { send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'parse error' } }); return; }
    if (m.method !== 'tools/call') { handle(m).then((r) => { if (r) send(r); }); return; } // pings are answered while a tool runs
    queue = queue.then(() => handle(m)).then((r) => { if (r) send(r); }).catch((e) => { if (m.id !== undefined) send({ jsonrpc: '2.0', id: m.id, error: { code: -32603, message: String(e && e.message || e) } }); });
  }).on('close', () => queue.finally(() => process.exit(0)));
}
if (isMainFile(import.meta.url)) serve();
