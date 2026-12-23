---
name: pcb-layout
description: Lay out an EasyEDA Pro PCB through the CLI - import from the schematic, dump the board, place parts automatically with place.mjs (connectors flush at the edge, smallest clean board size), draw a rounded outline, autoroute with the tidy preset and width classes, pour and stitch ground, score the routing, and loop on DRC until zero violations and zero unrouted nets. Use when making or changing a board layout in EasyEDA Pro with easyeda-cli, sizing and placing the board or routing parts, or fixing PCB DRC errors (clearance, hole-to-hole, unrouted ratlines).
---

# PCB layout

For a finished board with errors, or for a few nets, use the `repair-board` skill: this one places and routes whole boards.

Requires the `easyeda-cli` skill. `W="node ${CLAUDE_PLUGIN_ROOT}/scripts/eda.mjs"`. Start only after
`sch-check` passed. Coordinates are mm from the outline's lower-left corner.

## 1. Import

`$W run pcb-import --args '{"layers":2}' --step pcb-import`. Read `value.components` (footprint sizes in mm).

## 2. Dump, place, outline (automatic placement)

The placer works offline from a geometry dump (`docs/dump-format.md`) and sizes the board itself.
`P="node ${CLAUDE_PLUGIN_ROOT}/scripts/place.mjs"`.

1. Dump: `$W run pcb-dump --step pcb-dump` (read-only, mm, board frame; `view` and `place.mjs` read it).
2. Place: `$P --dump <workdir>/.easyeda-cli/evidence/NNN-pcb-dump.json --edge J1:bottom [--board WxH | --auto-size] [--holes 0|2|4] --out place.json --ascii`
   `--edge REF:side` puts a connector flush on that edge (bottom/top/left/right/none). Exit 2 = placed with
   violations: read `warnings`. Other options: `$P --help`.
3. Re-placing on a board that has copper: clear it first (`pcb-track {ops:[{op:"clear",net:"*"}]}`,
   `pcb-stitch {clear:"all",maxPerPad:0,drcGate:false}`, `pcb-keepout {clear:true,all:true}`).
4. Outline, then parts. Write `pcbOutlineArgs` and `pcbPlaceArgs` of place.json to files and use `--args-file`:
   `$W run pcb-outline --args-file outline.json --step pcb-outline`, `$W run pcb-place --args-file place-args.json --step pcb-place`.
   `pcb-place` checks overlaps on pad boxes plus 0.2 mm clearance (`box:"pads"` default, `overlapGapsMm` lists tight gaps).
   Fix every reported `overlaps` / `outside` before routing.
5. Look: `$W view text --latest` after a fresh `pcb-dump` (see Looking at the board). PNG `--view place` only if
   there are overlaps or tight gaps.

Size rules: whole millimetres, no rounding to 5 mm, unless the spec fixes the size. Corner radius 1-2 mm (1.5 default).
Mounting holes only when the user asks: `--holes 0`, `2` (diagonal) or `4`. The placer insets holes 2.3 mm from each edge
for M2 (Ø2.2 = Ø/2 + 1.2 mm); that value is what is used.

**Shrink loop**: when route, pour, stitch, check are clean, run `$P ... --board WxH` with 1 mm less on the longer
side and redo the whole sequence. Stop at the first failure and keep the smallest clean board. `--auto-size` stops
early (19 × 14 where 18 × 14 fits; 22 × 18 where 21 × 18 fits with 4 holes): always try one step below it with `--board`.
Result on the smoke-test board: 35 × 25 mm hand-placed became 18 × 14 mm (71 % smaller), DRC passed, 0 unrouted;
the 4-hole variant 21 × 18 routed clean.

Placer checks (live, 4.1.128): rotation is counter-clockwise positive on top (pads within 2 µm of the prediction),
satellite resistors line up with their connector pins, J1 sits flush with the edge, 0.25 mm pad gaps pass JLCPCB DRC.
Limits: silkscreen is ignored (designators can end up upside down or off the board: fix by hand or tell the user),
bottom-side parts are untested.

## 3. Placement rules (for manual changes and review)

- Connectors on the board edge, mating side outward (USB-C body flush with the edge).
- Cluster parts by schematic block. Power path short: input connector → protection → regulator → load. Input and output
  capacitors within 1-2 mm of the regulator pins, decoupling caps beside the IC pins they serve.
- Keep 1 mm from the outline and clear of mounting holes. Rotate so pins face their partners.
- Do not use `startAutoLayout` (it overlapped U1 on J1) and do not rely on `rollbackCommandGroup` (it returns true but
  does not restore part positions): to undo, re-place from a dump.
- Hand placement: `pcb-place --args-file` with `boardMm:[w,h]`, round 0.5 mm positions.

## Looking at the board (cheapest first)

| Need | Command | Cost |
|---|---|---|
| Parts, overlaps, per-net length, unrouted | `$W view text --latest` | ~500 tokens |
| Picture of one net, a region, the DRC spots | `$W view png --net N`, `--view drc --region x0,y0,x1,y1`, `--px 700` | ~480 tokens |
| True silkscreen, pour, user checkpoint, final sign-off | `$W run screenshot --args '{"target":"pcb","file":"C:/…/pcb.png"}'` | ~2450 tokens, 1-8 s |

`view` reads the newest `pcb-dump` evidence (no editor call; files in `<workdir>/.easyeda-cli/views/`): run
`pcb-dump` again after every change. `--view` is place|top|bottom|all|ratlines|drc; `view ascii` and `view svg` also exist.
When: after `pcb-place` → `view text`; after routing → `pcb-score` + `view text`, `view png --net <worst>`; DRC failures →
`view png --view drc --region` around the violation; checkpoints and final sign-off → editor screenshot. The editor
screenshot can show a stale image; `pcb-dump` and `sch-view` are always current.

## 4. Route, pour, stitch, check, score

Ground is carried by the pours, not by tracks: the router skips GND, the pours connect it, one stitching
via beside each GND pad ties the two layers together. Sequence (tuned on 4.1.128, 2026-12-11):

1. **Fan-out stubs** where the router does badly (fine-pitch connectors, QFN): `pcb-track` stubs, see the
   USB-C recipes in api-notes (roomy and tight). Then route with `existing:"keep"` and `engine:{"fan":{"apron":0}}`.
2. **Route** without ground (`guardSkipped`, default 0.15 mm, puts temporary no-wire keep-outs on SMD pads of skipped nets so
   the router cannot run a track across a GND pad; it removes them after the job and fails with `GUARDS_LEFT` if any remain):
   `$W run pcb-route --args '{"preset":"tidy","skipNets":["GND"],"existing":"keep","classes":[{"name":"PWR","nets":["+3V3"],"width":20}]}' --timeout 300000 --step pcb-route`
   `tidy` adds a 16 mil class for the other power nets and an 8 mil class for signals (`powerWidth`,
   `signalWidth`). `existing` defaults to `keep`; `remove` deletes all copper and needs `confirmRemove:true` (only on a board you are laying out yourself).
   The board's own rules (default via, clearances) are sent automatically; `via:"min"` allows the smallest legal via. Check `unroutedRatlines`: only GND may be left.
   Keep `value.engineConfig`: passing it back as `engine` reproduces the run.
3. **Pour** (use the board size from the outline step): `$W run pcb-pour --args '{"net":"GND","layers":[1,2],"widthMm":<W>,"heightMm":<H>}' --step pcb-pour`.
4. **Stitch**: `$W run pcb-stitch --timeout 120000 --step pcb-stitch`. Read `created` and `skipped`. A rerun adds
   nothing; `clear:true` first after parts moved.
5. **Silkscreen**: `$W run pcb-silk --args '{}' --step pcb-silk` puts every designator upright, inside the board and off pads,
   vias and other labels (0.8 mm, shrinks to 0.6 mm, hides only when nothing fits). `SILK_ISSUES` lists what is left.
   The editor DRC does not check silkscreen. Rerun after any part moves.
5b. **Check**: `$W run pcb-check --step pcb-check`. `padsOnPour.unconnected` lists GND pads the pour did not reach
   (a track cut them off; for a GND ratline both ends may be listed, one can be a false report). Fix by moving that track or part, or join the pad with `pcb-track track`. Do not
   re-run `pcb-route` without `skipNets` for this: the router ignores pours and draws the whole GND net as tracks.
6. **Score**: `$W run pcb-score --args '{"detail":true}' --step pcb-score`, then `view text` and `view png --net <worst>`.

Retry rule: if `score` is below 85, any net in `worstNets` has `ratio` above 1.6, or `totals.pourTrackMm` is not
0, change one thing and run steps 1-6 again (`pcb-track {op:"clear",net:"*"}` first). Placement comes first (put
partners in line and close: on the smoke-test board that halved the track length), then the stubs, then
`engine` values (`cost.via`, `corner.chamfer`). Keep the best of three runs; stop there and report it.
**Tight boards**: the score stays below 85 there (GND joint tracks count as pour-net track, short detours weigh
heavily). Use "DRC clean and no net ratio above 1.6, then stop". Smoke test: 35 × 25 board 92.9, 18 × 14 board 78.0
with DRC clean. Reference scores on the 35 × 25 board: default routing with GND tracks 79, untuned tidy 86, tuned tidy 90.

### Routing rules (what a good result looks like)

- 45-degree bends only; no 90-degree corners, no acute angles (`corners90` and `acute` in the score must be 0).
- Width by current on 1 oz outer copper: about 10 mil per 0.3 A, 20 mil per 1 A. Signals 8 mil.
- Power tracks short and wide. Route the decoupling loop first: regulator pin, capacitor, ground via, all within 1-2 mm.
- Enter a pad along its long axis, through the middle of the short side. Put the partner part in line with the pad
  so the track is straight.
- As few vias as possible on signals and power; every via must have a reason (crossing, layer change to a part).
- Ground: pour on both layers, one stitching via beside each ground pad, no ground tracks.
- No track between a ground pad and the rest of the pour (it makes an island; `padsOnPour` reports it).
- Teardrops are manual (Tools → Teardrop in the editor): there is no API for them. Ask the user to add them last.

## 5. DRC loop

Repeat until `pcb-check` is ok. For each violation read `ruleName`, the position and `obj1/obj2`.

| Violation | Fix |
|---|---|
| Unrouted ratlines | move parts to open a channel, or route that net by hand (`pcb-track track`) |
| GND pads not on the pour (`padsOnPour`) | move the track or part that cuts the pad off, or join it with `pcb-track track` |
| Netlist Error "Import Changes" | the schematic changed or lost its wires: run `sch-check`, fix it, then `pcb-import` |
| Track near NPTH / connector hole | clear copper, stub pads away from the hole, re-route with `keep` |
| Hole-to-hole (via next to a slot or pad hole) | delete that via (`pcb-track delete` with the obj id), re-route |
| Clearance to outline | move the part or track 0.3 mm+ inward |
| Track-track clearance in a dense area | spread parts, or use a narrower class there |

Re-run route → pour → stitch → check after each fix. Stop after five rounds that do not reduce the
count, and report the remaining violations with positions instead of forcing it. Never delete
DRC rules or widen tolerances to make the check pass.

## 6. Finish

Screenshot the board (`screenshot` with `target:"pcb"`, the sign-off picture), look at it (stray tracks, silkscreen over
pads, parts at odd angles), then `$W run save --step save`.
