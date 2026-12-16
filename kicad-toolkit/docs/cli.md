# CLI and plan reference

Run `toolkit.py` with KiCad Python and `-B`. Put the operation first, followed by the PCB path where required. `--constraints FILE` takes a JSON object. `--plans FILE` accepts a single plan, a list, a generator result with a `proposals` list, or a passing review result with a `plan` object.

| Operation | Inputs and result |
| --- | --- |
| `doctor` | Checks the engine, native dependencies, KiCad CLI version and optional Pilot imports. |
| `inspect_board` | Reads the saved project and reports hashes, copper layers and inventory. |
| `audit_board` | Runs KiCad DRC on a copy and reports metrics, finding counts and opens by net. |
| `diagnose_net` | Requires `nets`. Reports matching airwire endpoints and at most one proposal. |
| `analyze_blockers` | Reports routing and rerouting obstacles from the saved project in `routing` and `blockers`. |
| `plan_reroute` | Requires `strategy: "reroute"`. Returns unvalidated, fingerprinted v2 proposals for local copper replacements. |
| `analyze_electrical_constraints` | Reports per-net copper totals, configured differential-pair checks and advisory return-path warnings in `electrical`. Uses stored zone fill. |
| `plan_repair` | Returns at most one proposal from the saved project. |
| `generate_candidates` | Returns up to `max_candidates` proposals. Treat these as unvalidated. |
| `validate_candidate` | Evaluates one fingerprinted plan on a copy. Optional `--out DIR` retains a passing project. |
| `compare_candidates` | Evaluates fingerprinted alternatives from the same baseline. Ranks accepted candidates by fewer opens, fewer violations, fewer vias, shorter copper length, then fewer tracks. Optional `--out DIR` retains the winner. |
| `optimize_board` | Generates and validates proposals. Optional `--out DIR` retains the accepted project. |
| `profile_optimization` | Runs optimization on disposable copies and returns search counts and phase timings in `profile`. Takes `source` and optional `constraints`. |
| `apply_candidate` | Applies one reviewed additive v1 plan to the matching open PCB. Requires `plan.review_hash`, the exact constraints used to review it, explicit authorization and `--confirm`. |
| `rollback_candidate` | Removes the additions recorded by a live apply. Requires explicit authorization, `--confirm`, and `--receipt ID`. |
| `run_benchmark` | Runs repeated repair trials on disposable projects. Accepts `quick`, `full` and `blocked` modes in `--constraints FILE`. |

`--out` must name a new directory outside the source project. Omitting it leaves only the JSON result. `--json` reads an argument object from stdin in place of the other arguments. Use the keys `source`, `constraints`, `plans` (list), `out`, `confirm`, and `receipt` as applicable. Preserve JSON on stdin and stdout when wrapping the CLI. Result statuses and exit codes distinguish acceptance from rejection. Exit 2 covers a rejected result, failed benchmark or unavailable runtime. Exit 1 covers caught input or runtime errors. Argument parsing errors print usage.

## Trusted constraints

Keep operator-approved constraints separate from candidate content. Candidate geometry uses integer nanometres. `max_added_length_mm` and the reported `length_mm` use millimetres. KiCad DRC report coordinates also use millimetres.

| Key | Meaning |
| --- | --- |
| `nets` | Exact case-sensitive allowed net names. Omit to allow any eligible net. An explicit list must be nonempty. |
| `protected_nets` | Exact net names excluded from copper edits. A footprint touching one of these nets is protected from moves. Defaults to empty. |
| `movable` | Exact footprint references eligible for movement. Defaults to empty. Locked or grouped footprints are protected. A move can affect geometry and connectivity for several nets on that footprint. |
| `layers` | Nonempty list of allowed KiCad copper layer IDs. Defaults to all enabled copper layers. Use the IDs from `inspect_board`. Through vias require both outer layers in scope. |
| `max_added_length_mm` | Nonnegative limit on net growth in total track length. Defaults to 25 mm. |
| `max_added_vias` | Nonnegative integer limit on net growth in via count. Defaults to 2. |
| `max_candidates` | Proposal limit per round, from 1 to 100. Defaults to 3. |
| `max_rounds` | Offline optimization only, from 1 to 32. Defaults to 1. One round ranks passing candidates. Multi-round optimization regenerates from passing snapshots and uses cumulative length and via budgets against the original baseline. The default one-branch `classic` and `dense` searches take the first passing candidate each round. The combined result is an offline project. |
| `objective` | Optional objective selector for automatic proposals and validation. Values are `opens`, `tracks`, `length`, `vias`, and `violations`. |
| `strategy` | Routing strategy. `classic` uses the original search, `dense` is the default, and `reroute` enables scoped local replacements. |
| `reroute_nets` | Exact additional net names authorized for replacement under `reroute`. Defaults to empty. |
| `repair_radius_mm` | Positive radius for local reroute scope. Defaults to 5 mm. |
| `per_net` | Object keyed by exact net name. Each entry supplies `max_added_length_mm`, `max_added_vias`, or both. Global budgets also apply. |
| `differential_pairs` | List of objects with `nets: [p, n]`, positive `width_mm` and `gap_mm`, nonnegative `max_skew_mm`, and nonnegative integer `max_via_delta`. Each exact net can appear in one pair. |
| `beam_width` | Retained search branches for multi-round optimization. Defaults to 1. |
| `max_seconds` | Cooperative search time budget in seconds. Defaults to 0 for unlimited time. A running DRC check can finish after the deadline. |
| `workers` | Independent DRC workers during offline optimization. Defaults to 1. |
| `max_expansions` | Total routing expansion budget across gaps and retries for one proposal iterator. Defaults to 100,000. The separate rerouting scan has its own cap. |
| `max_expansions_per_gap` | Per-gap allowance within that total. Defaults to 5,000. Choose 6 to 250,000. A larger allowance can find longer detours. |

## Plan fields

- `net` is the exact primary PCB net name. `objective` is one of the five values above. Both are required in v1 and v2. The CLI also requires `source_hash` for comparison, validation or application. Preserve the hash emitted for the exact saved snapshot.
- `review_hash` is emitted inside a reviewed v1 plan after successful single-round optimization or validation. Live apply requires it and the exact constraints from that review. Keep the emitted plan intact. Validate a raw proposal before asking for live authorization. If the source, candidate or constraints change, repeat validation and obtain authorization for the new result.
- `edits` maps existing UUIDs to replacement polylines. Each point is `[x_nm, y_nm]`. An empty list deletes that item. Straight track replacements keep the original width and layer. Existing through vias may be deleted within scope. The writer rejects arcs, non-through via edits and locked or grouped copper.
- `add` contains straight-segment polylines as objects with integer `layer`, integer `width` in nm and `points` with at least two XY points.
- `vias` contains through via objects with `at` as an XY point and integer `diameter` and `drill` in nm.
- `moves` maps each authorized reference to `[x_nm, y_nm, absolute_angle_degrees]`. Review every affected pad and nearby route.

V1 uses optional top-level `edits`, `add`, `vias` and `moves`. Offline v2 uses `version: 2` and a nonempty `changes` list. Each entry contains an exact `net` and optional `edits`, `add` and `vias` in the same formats as v1. List each net once and put the primary net first. Keep `moves` at the top level. For local copper replacements, authorize the primary net in `nets` when selecting a scope, and explicitly authorize each additional net in `reroute_nets`. For v2 placement, explicitly list every nonempty pad net of the moved footprint in `constraints.nets`, including nets with no copper edits. Authorize the footprint reference in `movable`.

Validation checks strict improvement in the chosen objective, runs refill, all-track-error DRC and schematic parity, and compares findings and unconnected items with the baseline. It checks retained connectivity and verifies the actual saved geometry against the authorized plan. An inherited finding can remain. Treat failed or incomplete checks, a stale fingerprint, or a mismatched scope as a failed review.

The planners are bounded heuristics for local changes. They can miss routable gaps and useful placement changes. Use engineering review for differential pairs, impedance, length matching, current capacity and plane continuity. Refill and inspect pours before adopting a candidate.

## Benchmarks

`run_benchmark` defaults to `quick` with two independent repeats of an injected open. Use `{"mode":"full","repeats":3}` to also test merging a split trace that still has the original copper coverage. `repeats` must be at least two. The default fixture search uses KiCad's installed demo directory. `demos_dir` optionally overrides it. `fixture` optionally adds the absolute path of a private PCB with its sidecars. Keep private fixture configuration and result JSON outside the repository. Benchmark output includes net and geometry information.

Use `{"mode":"blocked"}` for the fixed synthetic suite that compares `classic` and `dense` on obstructed airwires. This mode takes only the `mode` key and reports paired runs, verified outcomes and timing summaries.

```powershell
'{"constraints":{"mode":"full","repeats":3}}' | & $engine -B .\toolkit.py run_benchmark --json
```

The benchmark checks the injected defect, restoration of the targeted geometry, the objective, DRC and parity counts, and matching outcomes across repeats. Review per-case status and skip reasons. A missing private fixture is a failure, while absent installed demos can be skipped. Read the suite's overall status together with its fixture and case statuses.
