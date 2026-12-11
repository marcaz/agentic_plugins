---
name: export-order
description: Export EasyEDA Pro manufacturing files through the CLI (Gerber, BOM, pick-and-place, STEP, interactive BOM, netlist, schematic SVG), write a build report with DRC results and SHA-256 hashes, and, only after an explicit yes in chat, generate the JLCPCB order URL for the user to review and pay. Use when the user asks for Gerbers, fab or assembly files, a BOM, a build report, or to order or quote a board made with easyeda-cli.
---

# Export and order

Requires the `easyeda-cli` skill. `W="node ${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs"`.

## 1. Preconditions

Both checks must be current: `sch-check` and `pcb-check` passed **after** the last design edit.
If in doubt, re-run them now. Then `$W run save --step save`.

## 2. Export

The file API never overwrites, so each export goes into a new folder (timestamp it):

```bash
$W run export-mfg --args '{"outDir":"<abs board folder>/fab/2026-12-11_1530","name":"<board>"}' --timeout 600000 --step export-mfg
```

`value.files` must include gerber, bom and pick_and_place. STEP and interactive BOM are on by
default (`step:false`, `ibom:false` skip them; the iBOM can be tens of MB).

## 3. Report

```bash
node "${CLAUDE_PLUGIN_ROOT}/scripts/report.mjs" --workdir <board folder>
```

Writes `REPORT.md` into the export folder: release gate, board size and holes, layers, BOM with
LCSC numbers, open warnings, file list with SHA-256. Exit 0 = gate PASS, 2 = FAIL (a check failed,
is missing or is older than a later edit). Do not hand over files with a failing gate; fix and
export again into a new folder.

Show the user the folder, the gate result and any warnings. Before ordering assembly, ask them to
check the BOM's LCSC parts for stock and the CPL rotations in JLCPCB's preview.

## 4. Order URL (only on an explicit yes)

`order-url` creates real order data at JLCPCB (the editor runs no DRC for it). Ask in chat and
name exactly what will be created, e.g. "Create a JLCPCB PCB order for board X (35 × 25 mm, 2
layers) and open it in your browser?". Only after the user says yes in their own message:

```bash
$W run order-url --args '{"kind":"pcb","confirm":"USER_CONFIRMED_IN_CHAT","open":true}' --step order-url
```

`kind`: `pcb` (bare boards), `smt` (assembly), `components` (parts only). A PreToolUse hook asks
for permission again on this command. The user picks options and pays on the website.

Never call `placePcbOrder`, `placeSmtComponentsOrder` or any `place*Order` API, never fill in
payment data, and never treat an earlier approval as a yes for a new order.
