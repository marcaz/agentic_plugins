# Repairing routed boards on Windows

For automatic repairs, reviewed live application and the shared Claude and Codex interface, use the [KiCad repair toolkit](../kicad-toolkit/README.md). The commands below document the older standalone workflow.

Run these commands from the repository root in PowerShell. Claude and Codex can use the same commands and JSON. The read-only audit sees live IPC state. File-based evaluation sees the **saved** project, so resolve any unsaved edits before comparing the two.

## Inspect

```powershell
& .\kicad-pilot\.venv\Scripts\python.exe -B .\kicad-pilot\audit_board.py
& .\kicad-pilot\.venv\Scripts\python.exe -B .\kicad-pilot\audit_board.py --compact --review
$python = 'C:\Program Files\KiCad\10.0\bin\python.exe'
$tool = '.\kicad-layout\kit\repair.py'
& $python -B $tool --benchmark
& $python -B .\kicad-layout\kit\test_repair.py
```

The first command requires an open PCB, enabled KiCad API and a saved project. It checks the live snapshot against the saved project rules and reports open endpoints, dangling items, locks, DRC counts and router parser coverage. It doesn't check schematic parity. Copied snapshots may lack project-local footprint libraries, so review library warnings in the original project.

Use `--compact` for counts by net and `--review` to run placement, congestion, power rail and decoupling estimates. The latter uses saved schematic data and samples at most five entries per top-level list. Ask the named MCP tool for the detailed findings before acting.

The benchmark needs only KiCad 10.0.8 with its Windows demo projects. It splits a signal track, removes 1 mm, requires a new open, reconnects the gap and merges the resulting straight run. It compares geometry and DRC identities with the original demo. An older mixer revision or different UUIDs may require a new fixture.

## Generate and compare alternatives

```powershell
$board = 'C:\Program Files\KiCad\10.0\share\kicad\demos\multichannel\multichannel_mixer.kicad_pcb'
$review = & $python -B $tool $board --net 'Net-(IC2A-OUT)' | ConvertFrom-Json
$options = @($review.proposals | Where-Object objective -eq tracks)
$plan = Join-Path $env:TEMP ("repair-" + [guid]::NewGuid() + ".json")
ConvertTo-Json -InputObject $options -Depth 10 | Set-Content -Encoding UTF8 $plan
& $python -B $tool $board --plan $plan
# To retain a passing candidate, repeat with --out and a new folder
& $python -B $tool $board --plan $plan --out .\mixer-review
```

Use the exact case-sensitive net name. Review the UUIDs first. Item coordinates and widths in the inspection response are **nanometres**. Plan polylines are **millimetres**. The plans emitted by the tool already perform that conversion. A single object or a list of alternative plans is supported.

* Each plan uses the board SHA-256, one exact net, an objective and an edits object keyed by existing UUID. Set an optional `protected_nets` list in every alternative. All other nets stay untouched.
* Each value is an ordered list of at least two XY points replacing a straight track at its original width and layer. An empty list removes the item. Existing through vias may only be removed. Arcs, grouped or locked objects and non-through vias cannot be edited. The writer supports standard tab-indented KiCad board files with quoted UUIDs.
* Automatic proposals cover exact collinear merges, axial gaps up to 2 mm between facing endpoints and dangling through vias. A dangling via may be intentional. Check test pads, stitching, critical nets, differential pairs and plane transitions before choosing edits.
* Alternatives must target the same net and objective. Each starts from the original project. Objectives are fewer `unconnected_items`, `violations`, `vias`, `tracks` or lower `length_mm`. The latter three cannot increase via count or total length beyond 1 nm rounding tolerance. Ties prefer fewer vias, shorter routes, then fewer tracks.
* Every trial runs KiCad DRC with zone refill, all track errors and schematic parity. A new finding or unchanged objective rejects the trial. Exit 2 indicates no passing candidate. Malformed input and failed checks stop evaluation. No candidate overwrites the original.

Use self-contained project folders with same-stem PCB, schematic and project files. Evaluation copies project rules, schematics, library tables and local symbols and footprints. External libraries, external sheets and manufacturing assets are not bundled. The review folder contains a working copy and the winning DRC JSON. Open the copy, refill zones and review it before adoption. Discarding the copy leaves the input intact. These checks cannot establish electrical intent, current capacity, impedance, length budgets or return-path quality.
