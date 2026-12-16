---
name: "kicad-autoroute-layout"
description: "Lay out and autoroute a KiCad 10 board section by section with KiCadRoutingTools, reusing a tested reference board, with a live layer monitor, replay and MP4 export. Only when the user asks to place or route a board, not for design review."
---

# KiCad autoroute layout with kicad_layout_kit

The kit ships with this plugin at `${CLAUDE_PLUGIN_ROOT}/kit` (older projects may also keep a copy next to the project, e.g. `FC_claude/kicad_layout_kit/`; prefer the plugin copy unless the user says otherwise). Stage it into the workspace (cloud container or next to the project) before running anything. Read its README.md first; it lists every tool and its arguments.

## 0. Scope and questions (before any work)
- Ask: which schematic sheet(s), rail currents, input voltage range, layer count limit, fab (e.g. PCBWay), whether parts may go on both sides, whether an existing tested board may be reused, whether the old PCB can be discarded.
- The schematic is the source of truth; fixes to it are allowed but must be listed for the user.
- The user must close KiCad before any file in their folder is overwritten (check for lock files).

## 1. Environment
- Cloud container: stage the kit, run `sudo ./setup_cloud.sh` (KiCad 10 PPA, pcbnew Python, KiCadRoutingTools v0.22.1 at ~/krt).
- Stage the user's project files (schematics, .kicad_pcb, .kicad_pro, footprint libs, reference board) into the workspace; never edit the originals in place.

## 2. Netlist + ERC
- `kicad-cli sch export netlist --format kicadsexpr -o net.net PROJECT.kicad_sch`, and run ERC. Watch for case-only label mismatches (e.g. Rx4 vs RX4) that split nets.
- Test points the user does not want: set `on_board no` in the schematic rather than deleting them; keep SWD/debug pads.

## 3. Reference reuse
- `match_reference.py net.net reference.kicad_pcb --out map.json --sheet <Sheet>`; require 0 splits / 0 merges.
- `place_from_reference.py target.kicad_pcb out.kicad_pcb net.net reference.kicad_pcb map.json --lib <Lib>`.

## 4. Stackup + pours
- `set_stackup.py` with a JSON spec (examples/odm046). Default to the reference board's layer count and style; a 6L reference-style stack (signals allowed on every layer, GND/power as pours) works where solid planes leave too few signal layers.
- Net classes in a master `.kicad_pro` (HV, switch nodes, power rails).

## 5. Guard the master .kicad_pro
- The plugin writes relaxed DRC floors and clearances back into its output project. Copy the master `.kicad_pro` back after EVERY plugin step.

## 6. Fanout + traced routing
- BGA: `bga_fanout.py --escape-method underpad` (via-in-pad, IPC-4761 VII) if the fab allows; `--escalation off --fab-tier standard`.
- Route through the recorder so replays exist: `python3 traced_route.py --journal pass.jsonl --krt ~/krt -- py_router/route.py IN OUT --nets "*" --layers ... --fab-tier standard --escalation board`. Run in the background with a log; never `pkill -f` a pattern that matches your own shell.
- Repair open nets with targeted passes (also traced).

## 7. Finish + verify
- `widen.py` (power tracks to target widths), `stitch.py` (GND vias), pours, `paths.py` wide-path rail check.
- KiCad DRC with zones refilled plus `--schematic-parity`. Report real errors separately from import/cosmetic warnings. DRC-clean != connected != current-capable: check all three.

## 8. Live monitor, replay, MP4
- After each step: `monitor.py BOARD --out MON --step ID --label ... --note ...`, then `build_page.py MON --config config.json --out page.html --copy-images`, publish the page as an artifact with `data.json`, `img/`, `replay/` and capabilities `{downloads: true}`.
- While a pass runs: a tick script runs `journal_pack.py` + `publish_live.sh` and republishes; schedule check-ins every few minutes with send_later.
- `wip.py` writes a zone-refilled `<project>_wip.kicad_pcb` into the user's folder so they can watch in KiCad (File > Revert).
- `export_mp4.py MON PASS OUT.mp4 --layer all --seconds 30` for a server-side video.

## 9. Deliver
- Write the final board, .kicad_pro and edited schematics to the user's folder (KiCad closed), update the plan artifact and the project decisions doc, and list open review items (Kelvin taps, footprint variants, inherited overlaps, DNP parts).