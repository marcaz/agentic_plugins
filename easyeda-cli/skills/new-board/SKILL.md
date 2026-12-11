---
name: new-board
description: Take a new PCB from idea to JLCPCB order in EasyEDA Pro through its CLI - intake and board spec, project creation, modular schematic, PCB layout with a clean outline, DRC to zero, manufacturing files with a report, and an order URL the user pays for. Use when the user asks to design, draw, make or build a new board, circuit or PCB in EasyEDA (Pro), or to run the whole create-to-order flow. For one stage only use the schematic, pcb-layout or export-order skills.
argument-hint: "[short description of the board]"
---

# New board, end to end

Load the `easyeda-cli` skill first: its response contract and session rules apply to every step.
Wrapper: `W="node ${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs"`, always with `--workdir <board folder>`.

## Stage 0 - preflight

1. `$W doctor`. Not connected: ask the user to start EasyEDA Pro and log in. Never install it.
2. `$W sessions`. Note user sessions: they are never closed or edited.
3. Pick a board folder (ask if the user has none); everything (spec, evidence, exports) goes there.

## Stage 1 - intake and board spec

Ask only what the request leaves open, then write `board-spec.md` in the board folder:

| Section | Content |
|---|---|
| Purpose | one paragraph, in the user's words |
| Blocks | one row per functional block: name, function, key part |
| Parts | designator, function, value, LCSC number (from `lib-find`, JLCPCB basic parts preferred), footprint |
| Interfaces | connectors and their pinout, power input range |
| Board | layers (default 2), target size, mounting holes, keep-outs, enclosure limits |
| Rules | DRC rule set (default JLCPCB 2-layer), track widths for power |
| Manufacturing | quantity, assembly (SMT by JLCPCB or bare PCB) |

Resolve every part with `$W run lib-find --args '{"lcsc":[...]}'` or `queries`; record the
LCSC numbers that came back, not ones from memory. Check each active part's datasheet pinout and
required support parts (decoupling, pull-ups, feedback dividers) before the spec is final.

**Gate:** show the spec and wait for the user's approval. Nothing is created before it.

## Stage 2 - project

`$W open` (new CLI session), then
`$W run project-create --args '{"friendlyName":"<name from the spec>"}' --step project-create`.
Check `value.schematic` and `value.pcb` exist exactly once.

## Stage 3 - schematic

Follow the `schematic` skill. **Gate:** `sch-check` ok (0 errors, 0 overlaps, 0 isolated parts),
`sch-view` text per page for correctness plus one PNG per page shown to the user, user agrees before the PCB starts.

## Stage 4 - PCB

Follow the `pcb-layout` skill. **Gate:** `pcb-check` ok (state passed, 0 violations, 0 unrouted),
editor PCB screenshot (the sign-off picture) shown to the user. The board size comes from `place.mjs` and the shrink loop in `pcb-layout` (whole mm, smallest clean size, holes only if the user asks), not from an area estimate.

## Stage 5 - save, export, report

Follow the `export-order` skill: save, export into a new folder, `report.mjs`. **Gate:** report
says `Release gate: PASS`; give the user the folder and the report.

## Stage 6 - order (optional)

Only on an explicit yes in chat to the exact order (kind, board, quantity from the spec):
`order-url` as described in `export-order`. The user reviews and pays. Never place the order.

## Wrap-up

`$W close` for the CLI session (only if the user is done with it; the project stays in their
workspace). Report per stage: result, numbers from the evidence, anything left as a warning.

## When a stage fails

Fix the cause in that stage and re-run its check. If an edit goes back to an earlier stage
(schematic change after layout), re-run that stage's check, `pcb-import`, and every later check:
`report.mjs` fails the gate on any check older than the last edit.
