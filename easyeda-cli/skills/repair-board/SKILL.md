---
name: repair-board
description: Repair an existing EasyEDA Pro board - explain DRC errors by net name, find out why a net cannot be routed, reroute a few nets with legal vias and clearances, apply the change safely and verify that it survives a reload. Use when the user asks to fix DRC errors, shorts, undersized vias or ugly tracks, reroute named nets (CAN, USB, SPI, 3V3...) or clean up an autorouted board. For a new or empty board use new-board or pcb-layout instead.
---

# Repair an existing board

Requires the `easyeda-cli` skill for sessions and units. The board belongs to the user: change as little as possible, and only what they agreed to.

## Tools

The `easyeda` MCP server offers them (`board_brief`, `explain_drc`, ...). Without it, from Bash:
`node "${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs" tool board_brief --args '{}'`. Both run the same code. Units are mil.

| Tool | Use |
|---|---|
| `board_brief` | First look: rules, via sizes, offline faults, open nets, loose ends |
| `explain_drc` | Editor DRC in words: which net touches which, actual and required gap |
| `find_blockers` | Why a pad cannot be routed, and which single object is in the way |
| `propose_route` | Computes a repair offline and saves it as P1, P2...; changes nothing |
| `preview_proposal` | Before/after picture |
| `apply_proposal` | Applies one proposal, runs DRC, compares with before |
| `undo_proposal` | Draws the old copper again and checks that the board is identical |
| `save_and_verify` | Saves, reopens the tab, compares the copper |
| `clean_teardrops` | Counts or removes teardrops left behind by deleted tracks |

Never type track coordinates yourself: `propose_route` checks new copper against the board's default clearance, via, hole and edge rules.
If the project has several boards, pass `pcbName` on every call: the default is the board in the active tab.

## Steps

1. **Baseline.** `board_brief`, then `explain_drc`. Note the totals: errors that were there before are not yours, new ones are.
2. **Sort.** Shorts and wrong pins first, then open nets, undersized vias, clearances. If `checkThesePins` names a pad without a net,
   look the pin up in the datasheet: a "spare" pad can be a soft-start or feedback pin.
3. **Gate A, scope.** Tell the user in a few lines what is wrong. Ask which nets you may reroute, which parts may move and whether
   vias smaller than the default (but legal) are fine. This is also their yes to working in a window they opened.
4. **Propose**, smallest change first:
   - the named nets: `{"nets":["CAN_TX","CAN_RX"]}`
   - a neighbour with a bad via or track: add `"fixNets":["3V3"]` (only its faulty copper is redone). Try this before moving parts.
   - legal but smaller vias: `"via":"min"` or `"via":[19.7,12]`
   - make room: `"ripNets":["I2C1_SDA"]`
   - move one small part, if the user agreed: `"allowMove":["JP1"]`
   `NO_ROUTE` answers name the blocker and the next thing to try. Stop after two failed rounds on one cluster and say what blocks it.
5. **Gate B, approval.** Show `preview_proposal` and the numbers (deleted, created, moved, lengths, vias, warnings). Apply only after a yes to this
   proposal, with `userApproved: true`.
6. **Apply and compare.** `WORSE_THAN_BEFORE`: tell the user, then `undo_proposal`. `STALE_BOARD`: somebody edited the board, propose again.
   `DRC_UNKNOWN`: not a pass, run `explain_drc` again. `APPLY_UNKNOWN` (no answer in time): wait, keep the tab, then `undo_proposal` finds out whether the edit was made.
   `NEEDS_REVIEW`: the offline check is not exact there. `MODEL_INCOMPLETE`, `LOCKED`: stop and tell the user. One cluster at a time.
7. **Large changes** (more than about 10 objects): let the `board-reviewer` agent check the result with fresh eyes.
8. **Gate C, save.** After a yes: `save_and_verify`. DRC before a reload is not proof. If it reports lost or returned tracks, repair those nets and run it again.
9. **Report**: errors before and after, what moved, what is left, in plain words.

## Do not

- Do not use `pcb-route` with `existing:"remove"` or `pcb-track` `clear "*"` here: they delete the user's routing.
- Do not change design rules to make errors disappear.
- Do not run a second write while one is running or has timed out. A timed-out call keeps running and acts on whichever board is
  active: read the board again first, and do not switch tabs before that.
- Do not trust "0 errors" when `unrouted` is unknown or DRC is `incomplete`.

## Limits

Supply nets with a pour are never rerouted as a whole: only their faulty copper is replaced, stitching vias stay. Locked copper and blind vias are never touched.
The offline check does not model pours, planes or teardrops (warnings name pads that may lose their pour), treats copper inside footprints as boxes, and
uses the board default for nets with their own rules (it warns when that happens). Differential pairs and length matching are not supported. The editor DRC has the last word.
