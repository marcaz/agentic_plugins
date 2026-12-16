# Offline paired routing benchmark

Run this from the toolkit directory with KiCad 10 Python. Pilot uses its own interpreter and the independent fork with the offline bridge. No IPC calls are needed.

```powershell
$python = 'C:\Program Files\KiCad\10.0\bin\python.exe'
& $python -B -m unittest discover -s tests
& $python -B -m benchmarks.paired $fixture toolkit $newToolkitFolder
& $python -B -m benchmarks.paired $fixture pilot $newPilotFolder
```

Use a private JSON file and a self-contained, disposable fixture outside this repository. Prepare any removal of editable target copper once on a copy. Keep the intact reference separately. Check the original permits all removals and verify unrelated items, pad nets, locks, groups, rules and sidecars before timing. Compute the prepared project hash with `core.fingerprint`. Run against the same snapshot with each engine. Output directories must be new.

```json
{
  "path": "E:/private/fixture/board.kicad_pcb",
  "hash": "REPLACE_WITH_PREPARED_PROJECT_FINGERPRINT",
  "nets": ["BUS_H", "BUS_L", "DATA_OUT", "DATA_IN"],
  "limits": {
    "layers": [0, 2],
    "max_added_length_mm": 80,
    "max_added_vias": 6,
    "repair_radius_mm": 20,
    "max_expansions": 100000,
    "max_expansions_per_gap": 15000,
    "layer_penalties": {"0": 4}
  },
  "dimensions": {"width": 150000, "gap": 200000, "diameter": 600000, "drill": 300000, "pitch": 50000},
  "fork": "E:/tools/independent-pilot",
  "pilot_python": "E:/tools/independent-pilot/.venv/Scripts/python.exe",
  "pilot_settings": {
    "layers": ["F.Cu", "B.Cu"],
    "track_width": 0.15, "clearance": 0.15, "gap": 0.2,
    "via_size": 0.6, "via_drill": 0.3, "grid_step": 0.05, "max_iterations": 50000
  }
}
```

The first two names identify the exact pair. Other selected nets are independent. Dimensions in the toolkit are integer nm. Pilot accepts mm. Choose dimensions and scope from your own rules. A layer penalty adds cost per grid step on the specified KiCad layer. An axial step costs 10 before penalties. Keep all runs' settings and environment alongside the results.

Use `--baseline` for the independent single-net session or the existing dense planner. The dense baseline takes the first proposal per initial airwire and refreshes the copper obstacles after each addition. Both baseline paths are independent by definition. For the new mode, the toolkit looks for paired straight sections with 45-degree exits between common component endpoints. It uses bounded grid search for other connections. The Pilot bridge uses KRT terminal matching and chain ordering, then calls the coupled session for each leg. A failed chain is discarded before an independent attempt on a fresh session.

Run 0 warms up the system. Runs 1 through 5 are measured. Each result records status, routing seconds and elapsed seconds through independent review when available. Timings exclude initial fixture preparation and baseline DRC. No output or a failed check counts as failure. Off-board pad centers prevent a new search. The command returns nonzero unless every measured run passed as paired. Compare medians only for like outcomes and inspect every failure. A faster failed attempt is not a successful speedup.

Only use candidate folders for offline diagnosis. Check the result first. A degraded result has complete connectivity with independently routed portions. It is not a paired success. A paired result describes the routing mode and validation outcome. It does not certify impedance, coupling over the full bus, or a continuous reference plane. Review exact projected parallel length, pin-to-pin skew, branch geometry and plane coverage separately. No live application is supported.

Compare output folders for one engine and fixture in chronological order with `python -B -m benchmarks.paired_summary BASELINE ITERATION1 ITERATION2`. The output separates routing and total time, flags overlapping ranges and reports changes only for the same project hash and outcome across five runs. Degraded comparisons describe fallback cost only. Record search settings separately.
