---
name: kicad-repair
description: Diagnose opens, compare local copper repair candidates, and verify changes to an existing KiCad 10 PCB on Windows. Use to fix opens or unrouted copper; not for general design review, EMC or schematic analysis.
---

# KiCad PCB repair

Use the `kicad-toolkit` directory in the Agentic Plugins checkout. The checkout is required when the marketplace plugin is installed separately. Read [setup and workflow](../../../kicad-toolkit/README.md) and the [CLI reference](../../../kicad-toolkit/docs/cli.md).

1. Start from the saved `.kicad_pcb` with its project, custom rules and schematic hierarchy. Run `toolkit.py doctor` with KiCad 10's `bin/python.exe -B`. Use `inspect_board`, `audit_board`, and `diagnose_net` to establish the board state and exact net names.
2. Put authorized exact nets, protected nets, movable references, allowed layer IDs and copper budgets in a separate constraints file. Use `analyze_blockers` for route obstructions and `analyze_electrical_constraints` for per-net copper, differential pairs and return-path warnings. Use `plan_reroute` with `strategy: "reroute"` for local v2 replacements and list additional authorized nets in `reroute_nets`. For v2 placement, explicitly list all nonempty footprint pad nets in `constraints.nets`. Keep coordinates and sizes in integer nm and preserve the emitted source hash.
3. Use `generate_candidates` and `compare_candidates`, `validate_candidate` for a single proposed plan, or `optimize_board` for offline search. Use `profile_optimization` for search counts and timings. `max_expansions` defaults to 100,000 total routing expansions. The rerouting scan has its own cap. Multi-round optimization uses cumulative length and via budgets.
4. Work on disposable copies and export a passing project to a new directory outside the source project. Treat stale snapshots, failed checks and incomplete DRC as failures. Check actual edited scope and original pad nets, locks, groups, rules and unaffected geometry. Review opens, connectivity after refill and schematic parity even if the router reports success. Report the accepted project's location, metric changes and remaining findings.
5. Require an accepted v1 plan with `review_hash` from successful single-round validation, comparison or optimization before live application. Validate raw proposals first. Reuse the exact review constraints, match the current editor snapshot and get explicit user authorization. Use the separate Pilot environment. Live apply is limited to added segments and optional through vias. Record the verified receipt and obtain explicit authorization before rollback. [Live workflow and rollback limits](../../../kicad-toolkit/docs/live-and-mcp.md)
