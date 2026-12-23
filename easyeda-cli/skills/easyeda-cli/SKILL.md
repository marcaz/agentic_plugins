---
name: easyeda-cli
description: Core rules for driving the EasyEDA Pro desktop client from Claude through its built-in CLI (easyeda-pro) - sessions, invoke, API lookup with `easyeda-pro doc api`, the ok/value response contract, units and verified API quirks. Load this before any EasyEDA Pro work (schematic, PCB, DRC, export, order), and whenever a call to easyeda-pro, eda.mjs or the easyeda-pro MCP tools fails or returns something unexpected. The other easyeda-cli skills (new-board, schematic, pcb-layout, export-order) build on it.
---

# EasyEDA Pro through its CLI

Source of truth: https://prodocs.easyeda.com/docs/cli-for-ai.md and the installed client's own
`easyeda-pro doc api`. When this skill and the client disagree, the client wins: note the
difference for the user.

## The one way to call it

Every call goes through the bundled wrapper, run with Node from Bash:

```bash
node "${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs" <command> [options]
```

- Never call `easyeda-pro` from PowerShell: PowerShell loses the CLI's stdout (the hook denies it).
  From Git Bash a direct call works, but the wrapper is still preferred because it checks responses
  and keeps evidence.
- The wrapper always uses `invoke --code-file` (long inline code fails with ENAMETOOLONG and no JSON).
- `--workdir DIR` (default: cwd) holds `.easyeda-cli/state.json` (the session id) and
  `.easyeda-cli/evidence/NNN-<step>.json` (every response). Use the board's own folder.
- The MCP server `easyeda` offers the high-level board tools (`board_brief`, `explain_drc`, `propose_route`, ...) with short answers.
  Prefer it for looking at or repairing a board, and in sessions without a shell on the user's PC. Same tools from Bash:
  `node eda.mjs tool board_brief --args '{}'`. See the `repair-board` skill.
- The MCP server `easyeda-pro` (tools `easyeda-pro.help`, `.discover`, `.call`) is the raw CLI.
  Use it only when neither of the above can do it, and apply the same contract by hand.

| Command | What it does |
|---|---|
| `doctor` | Bridge check. Requires `connected` and `versionMatch`. Run first in every session. |
| `sessions` | List editor sessions with their origin (`cli` or `user`). |
| `open [--path P] [--headless]` | Open an editor session (a CLI session) and remember it. |
| `use --session S` | Work in an existing session, e.g. a user's window, for read-only steps. |
| `list` | Bundled snippets and what they do. |
| `run <snippet\|file.js> --args '{json}' --step NAME [--timeout MS]` | Prelude + snippet as an invoke. |
| `doc api --search X` / `--class-name C` / `--method-name M` | API lookup (Chinese text). |
| `tool <name> --args '{json}'` | High-level board tools, same as the `easyeda` MCP server. |
| `close` | Close a CLI session with `--destroy`. Refuses user sessions. |
| `view text\|ascii\|svg\|png [--latest\|--from F] [--view place\|top\|bottom\|all\|ratlines\|drc] [--net N] [--region x0,y0,x1,y1] [--px 700]` | Local views of the newest `pcb-dump` evidence, no editor call. Files in `<workdir>/.easyeda-cli/views/`. `view --help`. |

Related scripts: `scripts/place.mjs` (automatic placement from a `pcb-dump`, see `pcb-layout`), `scripts/report.mjs`.
Cheap looks: `run pcb-dump --step pcb-dump` then `view text` (~500 tokens); `run sch-view` for a schematic page (pin → net text).
Use the editor `screenshot` (~2450 tokens, can be stale) only for checkpoints and sign-off.

Exit codes: 0 ok, 1 CLI `ok:false`, 2 business failure inside `value`, 3 no JSON / spawn error, 4 usage.
Never treat a non-zero exit as a pass. Read the printed `error` and the evidence file.

## Response contract (non-negotiable)

1. Check the top-level `ok` of every response. `ok:false` carries `error.code` / `error.message`.
2. For `invoke`, `ok:true` only means the code ran. Inspect `value`: every snippet returns
   `{ok, ...}` and the wrapper fails the step on `value.ok === false`, `value.error`, or no value.
3. A step is done when its evidence shows `ok:true` AND the value says what you expected (count of
   placed parts, nets, violations...). Read the numbers; do not assume.

Details: [references/response-contract.md](references/response-contract.md).

## Sessions

- Start design work in a session you opened (`open`); it is the one you may close.
- Never close, abort or edit a session whose origin is `user` unless the user asks for that exact
  window. Read-only snippets (`env`, `sch-pins`, `sch-check`, `pcb-check`) are fine in user sessions.
- Close your CLI session at the end with `close` (uses `--destroy`).

## Look APIs up, never guess

Before writing a new invoke body or calling an API not used by a bundled snippet:
`node eda.mjs doc api --class-name PCB_Drc` then `--method-name checkDetailed`. Class names map to
instances as `eda.<lowerFirst(Class)>` (e.g. `PCB_ManufactureData` → `eda.pcb_ManufactureData`).
Prefer the bundled snippets; write custom code as a `.js` file in the workdir and run it with
`run ./file.js`, which still gets the prelude (`A`, `fail`, `guarded`, `openDoc`, `mm2mil`...).
A custom body must `return guarded(async () => { ... return { ok: true, ... }; })`.

## Units and frames

| Where | Unit | Origin / axes |
|---|---|---|
| Schematic | 10 mil (A4 ≈ 1170 × 825) | bottom-left, Y up |
| PCB API | mil | data origin, Y up |
| Snippet args `*Mm` | mm | board outline lower-left = `originMm` |

PCB layers: 1 Top, 2 Bottom, 11 Board outline, 12 Multi, 15+ inner. More: [references/units.md](references/units.md).

## Verified quirks (4.1.128)

Read [references/api-notes.md](references/api-notes.md) before working around anything odd. The big ones:
- Online mode: page renames sometimes fail and the page tree lags about 2 s. Always use the `pageMap` from `sch-pages`.
- Online mode: schematic wires, labels, text and frames written with `sch_Source*` calls are lost on reopen. `sch-connect` draws them on the canvas; never use the Source calls for these.
- `sch_SourcePrimitiveComponent.update` breaks the part's device binding. Move parts with `sch-update`.
- A new project's default board appears late; `project-create` waits for it (never make a second board).
- The order-URL APIs create real order data and run no DRC: only `order-url` with a chat yes.

- A call that timed out keeps running and acts on the ACTIVE document. Read the board again before repeating a write or switching tabs.
- Tracks that end on the middle of another track: draw the other track in two pieces first. The editor's own split is lost on reload.
- DRC before a save and reopen is not proof for hand-made edits: use `save_and_verify`.

## Pipeline skills

`new-board` (whole flow with checkpoints) → `schematic` → `pcb-layout` → `export-order`.
`repair-board`: DRC errors, single nets or bad vias on a board that already exists.
