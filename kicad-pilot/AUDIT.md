# KiCad Pilot repair assessment

Reviewed 2026-12-15 on Windows with KiCad 10.0.8. The bundled Pilot subtree starts at `c312d0f`. Local changes are tracked by the parent repository. See the [repair procedure](../kicad-layout/REPAIR.md) for executable examples.

## Architecture

Claude or Codex → stdio MCP → `mcp_server.py` → `tools.ALL_TOOLS` → KiCad IPC for live PCB data, schematic file edits for sheets, KiCad CLI for checks. The docked chat also uses a local server. The MCP wrapper snapshots selected mutations and appends revert data to a journal. Journal coverage varies by object type. Snapshotting stores poses, pad nets, straight tracks, basic via geometry and IDs of zones and shapes. It cannot reconstruct arbitrary prior project rules, drawings, arcs, pad stacks, text or zone geometry.

Pilot launches KiCadRoutingTools with the Pilot interpreter. The installed router is 0.24.5. The Linux layout kit targets 0.22.1 and uses pcbnew. Keep its packages out of the Pilot environment. The Windows repair evaluator uses KiCad's bundled Python plus the standard library, independently of both routers.

## Inventory

All 87 registered names are grouped by their suitability for repair. **Inspect** is a starting point for observation. **Estimate** needs engineering interpretation. **Scoped** has some local protections. **Review** can change design state or requires independent verification. **External** can write artifacts or use external sources. These are source-review ratings. Only the scenarios below were exercised.

| Module | Rating | Tools | Repair guidance |
|---|---|---|---|
| placement | Inspect | `get_board_summary`, `get_selected_footprints`, `find_footprints`, `get_net_connections` | Confirm active project, pads and board bounds. |
| placement | Scoped | `select_footprints`, `lock_footprints`, `move_footprints`, `move_with_connected_tracks`, `place_near_pin`, `align_and_distribute`, `snap_components_near` | Selection changes editor state. Confirm lock intent and recheck all attached copper after moves. |
| placement | Review | `place_offboard_parts`, `replicate_channel` | Replication can remove neighboring copper and stitching vias in multiple commits. |
| autoroute | Inspect | `get_unrouted_nets`, `diagnose_unrouted_net` | Verify exact endpoints in CLI JSON. Suggested escape sites are estimates. |
| autoroute | Scoped | `autoroute_nets`, `autoroute_diff_pairs` | Scope, snapshot and pre-injection DRC checks. Explicit shove permits changes beyond the request. Check the actual live diff. |
| autoroute | Review | `move_group_and_reroute` | A move and later reconnects are separate commits. Review power rails and remaining stubs. |
| routing_and_rules | Inspect | `get_net_classes`, `get_tracks_and_vias`, `measure_net_length`, `check_diff_pair_skew` | Confirm case-sensitive net identities and account for via transitions and coupling separately. |
| routing_and_rules | Scoped | `resize_net_tracks_and_vias`, `push_tracks_and_vias`, `delete_tracks_and_vias`, `apply_teardrops`, `round_tracks` | Lock checks added. Delete requires valid scope. Verify clearance, edges and adjacent connections. |
| routing_and_rules | Review | `set_net_class`, `route_net_segments`, `add_vias` | Manual creation needs clearance checks. Net class changes affect project rules beyond journal coverage. |
| spatial_solvers | Estimate | `check_routing_congestion` | Grid occupancy estimates depend on pitch and grid resolution. |
| spatial_solvers | Scoped | `simplify_traces` | Restrict to explicit nets. Skip locked copper, preserve short nonzero segments. |
| spatial_solvers | Review | `pack_cluster` | Recheck connected copper after packing. |
| design_rules | Inspect | `get_project_design_rules`, `verify_drc_and_erc` | Confirm which custom rules were resolved and check opens separately. |
| spatial_and_vision | Inspect | `inspect_spatial_map`, `inspect_region`, `run_live_drc` | Inspect the local neighborhood and compare against saved project rules. |
| spatial_and_vision | Estimate | `propose_sections` | Validate grouping against circuit intent. |
| spatial_and_vision | External | `render_board_view`, `render_3d_view` | Visual review depends on model availability. |
| placement_audit | Estimate | `check_local_routability`, `audit_placement` | Escape and proximity heuristics need final routing checks. |
| design_review | Estimate | `audit_decoupling`, `audit_pullups_and_buses`, `audit_power_rails`, `audit_bom_health`, `inspect_pin_sides` | Check part roles and current paths. Minimum and median width alone cannot establish current capacity. |
| pcb_advanced | Review | `flip_footprints`, `swap_tracks_layer_with_vias`, `set_values_visibility`, `move_reference_text`, `tidy_silkscreen`, `tune_trace_length`, `fanout_ic` | Check side, text, via topology and delay budgets independently. |
| pcb_advanced | External | `export_jlcpcb_fab` | Inspect outputs independently before manufacturing. |
| zones_and_3d | Inspect | `get_board_outline`, `inspect_3d_models`, `find_missing_3d_models` | Verify local library paths. |
| zones_and_3d | Review | `set_board_outline`, `add_board_cutout`, `add_keepout_zone`, `add_copper_pour`, `refill_zones`, `delete_zones`, `stitch_gnd_vias`, `set_3d_model` | Use a project copy. Verify pours, return paths, holes and mechanical alignment. |
| schematic | Inspect | `get_schematic_summary`, `inspect_schematic_part`, `find_schematic_pcb_mismatches`, `run_schematic_erc` | Sheet discovery scans sibling files. Check root selection and hierarchy. |
| schematic | Review | `update_schematic_symbol_property` | Disk write. Check editor state and reload. |
| schematic_edit | Review | `duplicate_schematic_circuit`, `move_schematic_circuit`, `delete_schematic_items`, `add_schematic_symbol`, `add_schematic_wire_and_label`, `rename_schematic_net_labels` | Template-based creation and text edits. Compare exported connectivity and ERC after edits. |
| codesign | Estimate | `analyze_pin_swaps` | Validate alternate functions against the selected device and firmware. |
| codesign | Review | `apply_pin_swaps` | Staged schematic and live pad changes require coordinated acceptance. |
| schematic_quality | Estimate | `check_schematic_legibility` | Bounding boxes approximate text. Inspect the render. |
| schematic_quality | External | `sync_firmware_pinout` | Review generated headers and documentation. |
| datasheets | External | `get_component_datasheet`, `get_mcu_pin_constraints`, `sync_project_datasheets` | Downloads and caches PDFs. Check the part suffix, package and extracted tables. |
| parametric_solver | Estimate | `solve_component_values` | Validate assumptions and tolerances. |
| parametric_solver | Review | `semantic_block_sync` | Persists block metadata and can update placement. |

## Evidence and remaining work

* KiCad mixer demo with all track errors enabled recorded 576 tracks, 29 vias, 1959.30717 mm copper length, zero opens, 115 DRC findings and 115 parity findings. Of the DRC findings, 24 were clearance errors. The test restores the baseline after an injected gap. A separate test improves the original by one segment and rejects an open-producing deletion.
* A four-layer board opened via IPC returned 142 footprints, 956 tracks and 253 vias. Both parsers agreed on counts. The audit took 7.48 s including CLI validation on a local snapshot. Live mutation and interactive undo still require a disposable board test.
* Pilot mock tests cover scoped rip-up, stale geometry, locked objects, missing replacements, filter refusal and boolean unlocking. Existing crash/discard regressions passed. The four schematic response fixes have only been statically checked.

| Priority | Remaining issue | Acceptance test |
|---|---|---|
| P0 | Journal can miss partial multi-commit failures and properties outside its snapshot | Inject a failure after each stage. Compare exact state before, after rejection and after reopening. |
| P0 | Live projection of router output can differ from the checked file | Compare the actual IPC result to the proposed geometry, rerun DRC and reject on divergence. Include arcs, custom layer names and DRC exclusions. |
| P1 | Complex topology, critical nets, differential pairs and plane transitions | Block unsupported edits, add length and coupling limits, check return-path continuity against known split-plane examples. |
| P1 | Automated placement and power optimization | Validate component moves, widths and via constraints on a reference design with known current loads. |
| P2 | Performance and client integration | Profile snapshot serialization, CLI checks and geometry separately. Compare the same accepted candidate across both clients before caching. Benchmark indexed obstacle searches in widen.py and paths.py on denser demos. |

## Upstream

Compared the vendored source with [main at 12e83f5](https://github.com/Ssbullock/kicad-pilot/tree/12e83f5850809ca24d1680df9af5e0f57921c42e). The pinned split commit was unavailable in the cloned main history. No reliable ahead count was available. No subtree update was applied.

* [MCP registration](https://github.com/Ssbullock/kicad-pilot/blob/12e83f5850809ca24d1680df9af5e0f57921c42e/mcp_server.py) defaults to consolidated tools. Test `KICAD_PILOT_LEGACY_TOOLS=1` and compare schemas before switching clients. README counts differ from the active registry.
* [Router lock](https://github.com/Ssbullock/kicad-pilot/blob/12e83f5850809ca24d1680df9af5e0f57921c42e/router.lock) switches to the Ssbullock fork at v0.27.1. Test its Rust module in a separate environment. Avoid mixing router wheels or changing the installed Pilot environment during evaluation.
* Rehearse the migration against the pristine local subtree and reapply local changes selectively. Review upstream checkpoints, routing tests, headless evaluations and split-plane analysis first. Compare both clients, repair fixtures and rollback results before updating the recorded pin.
