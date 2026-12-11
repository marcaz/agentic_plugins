# kicad_layout_kit

Scripts for laying out a KiCad 10 board section by section with the KiCadRoutingTools autorouter,
reusing a proven reference board where one exists, and watching every copper layer live.
Built on the ODM046 flight controller (power section + STM32H743 MCU section, 8 layers, PCBWay).

Everything runs headless on Linux (KiCad 10 `kicad-cli` + `pcbnew` Python). `setup_cloud.sh`
installs it all on Ubuntu 24.04 in about two minutes.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `setup_cloud.sh` | setup | KiCad 10 from the official PPA, rsvg, Python deps, KiCadRoutingTools (tag `v0.22.1`) with its Rust router |
| `match_reference.py` | analysis | Maps schematic parts to a reference board's footprints by footprint + pin-to-net signature (designators may differ), resolves identical-part ambiguity, then verifies net *partitions*. 0 splits / 0 merges = electrically identical |
| `place_from_reference.py` | actor | Places matched parts at the reference poses with full schematic identity (ref, value, symbol path, sheet, fields, nets) |
| `set_stackup.py` | actor | Layer count, layer names/types, physical stackup; moves plane zones when the count changes |
| `pours.py` | actor | Planes, islands and fills from a JSON plan |
| `widen.py` | actor | Grows routed power tracks to the widest width that keeps net-class clearance (reads `.kicad_pro`), with Kelvin-sense exemptions |
| `stitch.py` | actor | Staggered stitching-via grid for a net, only where every pour of that net exists and clear of other copper |
| `paths.py` | check | Wide-path test per rail: source and load parts must connect through pours, vias and tracks >= min width only. Also writes the rail summary for the monitor |
| `monitor.py` | check | Snapshot of one step: per-layer PNG renders (zones refilled), per-layer copper stats, KiCad DRC (real errors vs import warnings), unconnected count |
| `build_page.py` | report | Builds the layer-monitor HTML page from all snapshots (+ optional rails/paths JSON and a per-project config) |
| `wip.py` | report | Zone-refilled copy of a board + project for opening in KiCad while work is in progress |
| `live_progress.py` / `publish_live.sh` | report | Live progress of a running `route.py` pass from its log (net k/N, phase 3 net k/M, reconciliation, plane finalize, oracle rounds), merged into the monitor's progress bar |
| `traced_route.py` | actor wrapper | Runs any router script with the plugin's copper trace switched on and **streams** every add/rip/restore event to a JSON-lines journal with wall-clock time and stage markers. The plugin itself is untouched |
| `journal_pack.py` | report | Packs a journal into the monitor's replay format (index + chunks, 0.01 mm ints); re-run while live for follow mode |
| `export_mp4.py` | report | Server-side MP4 of a replay (Pillow frames into ffmpeg/libx264), any layer, even or real-time clock |

### Replay and export

```bash
python3 traced_route.py --journal pass.jsonl --krt ~/krt -- py_router/route.py IN.kicad_pcb OUT.kicad_pcb [args]
python3 journal_pack.py pass.jsonl MON --id pass1 --label "Route pass 1" --board IN.kicad_pcb --backdrop-step <step before the pass>
python3 build_page.py MON --config config.json --out page/page.html   # publish page.html + data.json + replay/ + img/
python3 export_mp4.py MON pass1 pass1.mp4 --layer all --seconds 30 --width 1920
```

The page's replay player has play/pause, an even or real-time clock, speed, a scrubber with stage markers, "follow live",
layer selection (all layers or one, with the pre-pass board as backdrop) and **Export MP4**. That export encodes in the
browser with WebCodecs + mp4-muxer, or falls back to MediaRecorder, and saves through the artifact `downloads` capability
(declare `{downloads: true}` when publishing).

## Workflow

1. **Environment.** `sudo ./setup_cloud.sh` (or have KiCad 10 + the plugin locally).
2. **Netlist.** `kicad-cli sch export netlist --format kicadsexpr -o net.net PROJECT.kicad_sch`. Run ERC too; look for `similar_labels` (case-only label differences create separate nets).
3. **Reference reuse (optional).** `match_reference.py net.net reference.kicad_pcb --out map.json --sheet <SheetName>`. Require 0 splits/merges before trusting it. Then `place_from_reference.py target.kicad_pcb out.kicad_pcb net.net reference.kicad_pcb map.json --lib <ProjectLib>`.
4. **Stackup + planes.** `set_stackup.py … --spec stackup.json`, `pours.py … --plan pours.json`. Keep plane layers out of the router's `--layers`.
5. **Keep a master `.kicad_pro`.** Plugin steps write DRC floors back into the output project and can *relax* net-class clearances (seen: HV 0.15 -> 0.1, hole clearance 0.2 -> 0.1). Copy the master back after every plugin step.
6. **Fanout.** `py_router/bga_fanout.py … --escape-method underpad` (via-in-pad) when the fab process allows it; `--escalation off --fab-tier standard` to stop silent sub-floor copper.
7. **Route.** `py_router/route.py IN OUT --nets "*" --layers <signal layers only> --fab-tier standard --escalation board --power-nets … --power-nets-widths …`. If failures cluster at a BGA: `--no-bga-zone REF --grid-step 0.05`. If they spread across the board: add signal layers.
8. **Finish.** `widen.py`, `stitch.py`, `paths.py`, then KiCad DRC with zones refilled and `--schematic-parity`.
9. **Watch.** After every step: `monitor.py BOARD --out mon --step ID --label … --note …`, then `build_page.py mon --config monitor_config.json --out page.html` and publish the page with its `img/` folder; `wip.py` for a KiCad-viewable copy.

## Lessons from ODM046

- A 6-layer board with two solid GND planes and a power layer leaves three signal layers; an STM32H743 BGA plus ~300 parts on 52×37 mm did not fit (44 nets open). 8 layers (5 signal) did.
- Altium-imported footprints: no courtyards, outlines made of nm-long fragments (redraw them), many silkscreen/text/padstack warnings that are not layout errors.
- Autorouter bottlenecks on power nets appear at pad necks; always run the wide-path check, not just DRC.
- DRC-clean is not connected, and connected is not current-capable: check all three.

`examples/odm046/` holds the real configs used on that board.
