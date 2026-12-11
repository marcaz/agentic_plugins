#!/usr/bin/env node
// PreToolUse guard for the easyeda-cli plugin (Bash and PowerShell tools).
//  - ask  : commands that create real JLCPCB order data, force-kill editor sessions,
//           or delete projects/documents/files through the editor.
//  - deny : easyeda-pro called directly from PowerShell (PowerShell does not capture its stdout,
//           so the JSON envelope would be lost and `ok` could not be checked).
// Prints a hook decision JSON on stdout, or nothing to allow the call unchanged.
import fs from 'node:fs';

export function decide(input) {
  const tool = input && input.tool_name;
  const cmd = String((input && input.tool_input && input.tool_input.command) || '');
  if (!cmd || (tool !== 'Bash' && tool !== 'PowerShell')) return null;

  const touchesEda = /easyeda-pro|lceda-pro|eda\.mjs/i.test(cmd);
  if (!touchesEda) return null;

  if (/order-url|OrderUrl|place\w*Order/i.test(cmd)) {
    return { decision: 'ask', reason: 'easyeda-cli: this generates REAL JLCPCB order data (order URL). Allow only if you confirmed this order in chat.' };
  }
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
