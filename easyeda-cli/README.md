# easyeda-cli

A Claude Code / Claude Desktop plugin that designs PCBs in **EasyEDA Pro** through the CLI built
into the desktop client (`easyeda-pro`). It follows
[EasyEDA's CLI for AI guide](https://prodocs.easyeda.com/docs/cli-for-ai.md): it uses the built-in CLI
first, looks APIs up with `easyeda-pro doc api`, and checks the top-level `ok` of every response
and the `value` of every `invoke`.

Workflow: **create project → modular schematic → PCB layout → DRC clean → manufacturing files +
report → JLCPCB order URL** (you review and pay; the plugin never places an order).

## Prerequisites

| Need | Notes |
|---|---|
| EasyEDA Pro desktop client 4.1.128 or newer | Installed and running, logged in. Its installer puts `easyeda-pro` on PATH. The plugin never installs it. |
| Node.js 18+ | On PATH (`node --version`). The wrapper has no npm dependencies. |
| Bash tool | Claude Code's Bash (Git Bash on Windows). PowerShell loses the CLI's stdout, so the plugin's hook blocks direct `easyeda-pro` calls from PowerShell. |

Check the link: `easyeda-pro doctor` from Git Bash or another terminal that shows its output should report `connected: true`.

## Install

Claude Code CLI and the Code tab of Claude Desktop share the plugin store (`~/.claude/plugins/`),
so installing in one makes it available in both.

**Claude Code (CLI or Desktop Code tab):**

```text
/plugin marketplace add marcaz/agentic_plugins
/plugin install easyeda-cli@agentic-plugins
/reload-plugins
```

From a shell instead:

```bash
claude plugin marketplace add marcaz/agentic_plugins
claude plugin install easyeda-cli@agentic-plugins
```

**Local development without installing:**

```bash
claude --plugin-dir E:/VTProjects/agentic_plugins/easyeda-cli
```

**Claude Desktop (Customize → Plugins):** add the marketplace `marcaz/agentic_plugins`, then install
**easyeda-cli**. Whether plain Desktop chat loads plugin MCP servers depends on the app
(see Claude's plugin platform support page); the Code tab, the CLI and cloud sessions linked to this PC do. Full runs need the Code tab or the CLI.

## What you get

| Part | Name | Purpose |
|---|---|---|
| Skill | `/easyeda-cli:new-board` | Whole flow with stage gates: spec → project → schematic → PCB → export → order |
| Skill | `/easyeda-cli:schematic` | One page per block, wires inside blocks, labels between them, DRC gate |
| Skill | `/easyeda-cli:pcb-layout` | Dump, automatic placement and smallest clean whole-mm board, tidy route, pour, stitch, DRC loop, routing score, cheap views |
| Skill | `/easyeda-cli:repair-board` | Fix an existing board: explain DRC, find blockers, reroute a few nets, apply, verify after reload |
| Agent | `board-reviewer` | Independent read-only check of a changed board |
| Skill | `/easyeda-cli:export-order` | Gerber/BOM/CPL/STEP/iBOM export, `REPORT.md`, order URL after a chat yes |
| Skill | `easyeda-cli` (auto) | Core rules: wrapper, response contract, sessions, units, verified API quirks |
| Script | `scripts/eda.mjs` | Wrapper: doctor, sessions, open/close, run snippet, doc, validate. Evidence per call |
| Script | `scripts/report.mjs` | Build report with release gate, BOM (LCSC), DRC results, SHA-256 per file |
| Script | `scripts/place.mjs` | Automatic placement from a `pcb-dump`: connectors on edges, satellites by their pins, annealing, board size (`--board WxH`, `--auto-size`, `--holes`); writes `pcbOutlineArgs` / `pcbPlaceArgs` |
| Script | `scripts/view.mjs` | `eda.mjs view text\|ascii\|svg\|png`: local views of the newest `pcb-dump`, no editor call |
| Doc | `docs/dump-format.md` | Format of the `pcb-dump` geometry (mm, board frame) |
| Snippets | `scripts/snippets/*.js` | 32 invoke bodies (`node scripts/eda.mjs list`), among them `pcb-dump` (read-only board geometry) and `sch-view` (page pin → net text, optional PNG) |
| Hook | `hooks/guard.mjs` | Shell and MCP calls: asks before order URLs, closing sessions, deletions, rule or source overwrites, board writes; denies `easyeda-pro` from PowerShell |
| MCP | `easyeda` | `scripts/mcp.mjs`: high-level board tools with short answers (`board_brief`, `explain_drc`, `find_blockers`, `propose_route`, `preview_proposal`, `apply_proposal`, `undo_proposal`, `save_and_verify`, `clean_teardrops`) |
| MCP | `easyeda-pro` | `easyeda-pro --mcp stdio` (tools `help`, `discover`, `call`), the raw fallback |
| Library | `scripts/lib/*.mjs` | Offline board model, clearance checker, repair router, planner ([`docs/board-model.md`](docs/board-model.md)) |

## Usage

Ask in plain words, for example:

> Design a USB-C powered 3.3 V board with an AMS1117 and a status LED, 2 layers, for JLCPCB assembly. Work in C:/boards/usb-ldo.

or start the flow directly: `/easyeda-cli:new-board USB-C to 3.3 V LDO with LED`.

Claude writes `board-spec.md` and waits for your approval before creating anything. It shows
schematic and PCB screenshots at each gate and asks before generating an order URL.

Repairing a board that is open in EasyEDA:

> CAN_TX and CAN_RX have DRC errors and undersized vias. Fix them, do not move connectors.

Claude explains the errors, computes a proposal offline, shows a before/after picture and asks before it changes the board.

Manual use of the wrapper (Git Bash):

```bash
W="node E:/VTProjects/agentic_plugins/easyeda-cli/scripts/eda.mjs --workdir C:/boards/usb-ldo"
$W doctor
$W open                                   # new CLI editor session, remembered in .easyeda-cli/state.json
$W run project-create --args '{"friendlyName":"usb-ldo"}' --step project-create
$W run sch-check --step sch-check
$W run pcb-check --step pcb-check
$W close                                  # closes only CLI-opened sessions
node E:/VTProjects/agentic_plugins/easyeda-cli/scripts/report.mjs --workdir C:/boards/usb-ldo
```

Every response is stored in `<workdir>/.easyeda-cli/evidence/NNN-<step>.json`. Exit codes: 0 ok,
1 CLI `ok:false`, 2 failure inside `value`, 3 no JSON envelope / client not reachable, 4 usage.

## Safety

- Order URLs create real order data at JLCPCB. They are generated only after you say yes in chat,
  the hook asks again, and the snippet refuses without the confirmation token. `place*Order` APIs
  are never called; you review and pay on the website.
- User-opened editor windows are never closed or aborted. The plugin closes only sessions it
  opened (`--destroy`).
- Deleting projects, boards or files goes through a permission prompt.
- Exports go to a new folder every time (the client never overwrites files).

## Known limitations (EasyEDA Pro 4.1.128, online mode)

- Schematic page renames are unreliable online: pages may stay P1..Pn, so each page also gets a title text.
- The autorouter is the editor's ULTRA_FAST engine. Dense boards may need manual fan-out
  (`pcb-track`) or placement changes; the DRC loop stops and reports after five rounds without progress.
- Ground is poured, not routed: `pcb-route` with `skipNets`, then `pcb-pour` and `pcb-stitch`. The router ignores pours.
- `startAutoLayout` overlapped U1 on J1, and `rollbackCommandGroup` returned true without restoring part positions: place with `place.mjs`, and re-place from a dump to undo.
- `place.mjs` ignores silkscreen; run `pcb-silk` after routing to fix the designators. `--auto-size` stops early (try `--board` 1 mm smaller), bottom-side parts are untested, and `pcb-check` `padsOnPour` can list both ends of a GND ratline.
- On tight boards the routing score stays below 85 (18 × 14 mm: 78.0 with DRC clean; 35 × 25 mm: 92.9).
- `propose_route` repairs a few nets. It does not model pours or teardrops, has no differential pairs or length matching, and treats footprint copper as boxes. The editor DRC decides.
- Adding teardrops (no API) and panelisation are not automated. The editor DRC does not check silkscreen; `pcb-silk` does its own check.
- Verified quirks and workarounds: [`skills/easyeda-cli/references/api-notes.md`](skills/easyeda-cli/references/api-notes.md).

## Tests

```bash
cd easyeda-cli
node --test tests/*.test.mjs
```

The tests use a fake `easyeda-pro` (`tests/fake-easyeda-pro.mjs`) and never touch the real client.
The repair tools were run on a live 4-layer board with 140 parts (read, propose, apply, DRC, reload, undo to an identical board) by loading the snippets
into the client; `mcp.mjs` itself has been tested against a fake editor only.
Real boards for tests go to `tests/fixtures/private/`, which git ignores.
The live pipeline was verified on a 2-block demo board (USB-C → AMS1117 → LED, 35 × 25 mm; re-placed with `place.mjs` it shrank to 18 × 14 mm):
schematic DRC 0 errors, PCB DRC passed with 0 violations and 0 unrouted, 8 export files, report PASS.

## License

MIT
