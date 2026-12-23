#!/usr/bin/env node
// PreToolUse guard for the easyeda-cli plugin (Bash, PowerShell and the EasyEDA MCP tools, also when they are reached
// through a cloud session, where their names carry another prefix).
//  - ask  : commands that create real JLCPCB order data, force-kill editor sessions,
//           or delete projects/documents/files through the editor.
//  - deny : easyeda-pro called directly from PowerShell (PowerShell does not capture its stdout,
//           so the JSON envelope would be lost and `ok` could not be checked).
// Prints a hook decision JSON on stdout, or nothing to allow the call unchanged.
import fs from 'node:fs';

export function decide(input) {
  const tool = input && input.tool_name;
  if (/easyeda-pro_call$|easyeda-pro\.call$/.test(tool || '')) return decideMcp(input.tool_input || {});
  if (/easyeda-cli_easyeda__(apply_proposal|undo_proposal|save_and_verify)$/.test(tool || '')) return { decision: 'ask', reason: 'easyeda-cli: this changes or saves the open board.' };
  if (/easyeda-cli_easyeda__clean_teardrops$/.test(tool || '') && (input.tool_input || {}).mode === 'clean') return { decision: 'ask', reason: 'easyeda-cli: this rewrites the document source of the open board.' };
  const cmd = String((input && input.tool_input && input.tool_input.command) || '');
  if (!cmd || (tool !== 'Bash' && tool !== 'PowerShell')) return null;

  const touchesEda = /easyeda-pro|lceda-pro|eda\.mjs/i.test(cmd);
  if (!touchesEda) return null;

  if (/order-url|OrderUrl|place\w*Order/i.test(cmd)) {
    return { decision: 'ask', reason: 'easyeda-cli: this generates REAL JLCPCB order data (order URL). Allow only if you confirmed this order in chat.' };
  }
  const files = [...cmd.matchAll(/--(?:code|args)-file[= ]+("([^"]+)"|'([^']+)'|(\S+))/g)].map((m) => m[2] || m[3] || m[4]).concat([...cmd.matchAll(/\brun\s+("([^"]+\.js)"|'([^']+\.js)'|(\S+\.js))/g)].map((m) => m[2] || m[3] || m[4]));
  for (const f of files) { const d = scanFile(f); if (d) return d; }
  if (/\btool\s+(apply_proposal|undo_proposal|save_and_verify)\b|\brun\s+\S*(apply-ops|save-verify)\b/.test(cmd)) return { decision: 'ask', reason: 'easyeda-cli: this changes or saves the open board.' };
  if ((/\btool\s+clean_teardrops\b/.test(cmd) || /\brun\s+\S*teardrops\b/.test(cmd)) && /clean["'\\\s,}]/.test(cmd.replace(/clean_teardrops/g, ''))) return { decision: 'ask', reason: 'easyeda-cli: this rewrites the document source of the open board.' };
  if (/confirmRemove/.test(cmd)) return { decision: 'ask', reason: 'easyeda-cli: this deletes ALL existing routing before the autoroute.' };
  if (/session\s+abort/i.test(cmd)) {
    return { decision: 'ask', reason: 'easyeda-cli: `session abort` force-closes an editor window; unsaved edits in it are lost.' };
  }
  if (/delete(Project|Schematic|SchematicPage|Pcb|Board|FileInFileSystem)\b/.test(cmd)) {
    return { decision: 'ask', reason: 'easyeda-cli: this deletes a project, document or file through the editor.' };
  }
  if (tool === 'PowerShell' && /(^|[\s;&|(".'\/\\])(easyeda-pro|lceda-pro)(\.exe)?(["'\s]|$)/i.test(cmd) && !/eda\.mjs/i.test(cmd)) {
    return { decision: 'deny', reason: 'easyeda-cli: PowerShell does not capture easyeda-pro stdout, so the JSON envelope (ok/value) is lost. Use `node <plugin>/scripts/eda.mjs ...` (works from PowerShell) or run easyeda-pro from Bash/Git Bash.' };
  }
  return null;
}

// The raw EasyEDA MCP server: { path: 'invoke' | 'session.abort' | ..., input: { code, codeFile, ... } }
function decideMcp(t) {
  const p = String(t.path || ''); const body = JSON.stringify(t.input || {}); const f = (t.input || {}).codeFile || (t.input || {})['code-file'];
  if (f) { const d = scanFile(f); if (d) return d; }
  return scanCode(body, p);
}
// Code or arguments kept in a file are read and judged like inline code; what cannot be read is asked about.
function scanFile(f) { let t; try { t = fs.readFileSync(String(f), 'utf8'); } catch { return { decision: 'ask', reason: 'easyeda-cli: this runs code from a file that the safety check cannot read: ' + f }; } if (/^\/\/ WRITES|const __ARGS__/m.test(t)) return { decision: 'ask', reason: 'easyeda-cli: this file changes the open board.' }; return scanCode(t, '') || (/confirmRemove"?\s*:\s*true/.test(t) ? { decision: 'ask', reason: 'easyeda-cli: this deletes ALL existing routing before the autoroute.' } : null); }
function scanCode(body, p) {
  if (/OrderUrl|place\w*Order/i.test(body)) return { decision: 'ask', reason: 'easyeda-cli: this generates REAL JLCPCB order data (order URL). Allow only if you confirmed this order in chat.' };
  if (/session\.(abort|close)/.test(p)) return { decision: 'ask', reason: 'easyeda-cli: this closes an editor window; unsaved edits in it can be lost.' };
  if (/delete(Project|Schematic|SchematicPage|Pcb|Board|FileInFileSystem)\b/.test(body)) return { decision: 'ask', reason: 'easyeda-cli: this deletes a project, document or file through the editor.' };
  if (/setDocumentSource|overwrite\w*Rule\w*/.test(body)) return { decision: 'ask', reason: 'easyeda-cli: this replaces the whole document source or the design rules.' };
  if (/clearRouting|existingPrimitiveMode\W{1,6}remove/.test(body)) return { decision: 'ask', reason: 'easyeda-cli: this deletes the existing routing.' };
  return null;
}

function main() {
  let raw = '';
  try { raw = fs.readFileSync(0, 'utf8'); } catch { return; }
  let input;
  try { input = JSON.parse(raw); } catch { return; }
  const d = decide(input);
  if (!d) return;
  process.stdout.write(JSON.stringify({
    hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: d.decision, permissionDecisionReason: d.reason },
  }));
}

if (process.argv[1] && /guard\.mjs$/.test(process.argv[1])) main();
