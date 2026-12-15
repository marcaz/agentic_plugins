# CLI and plan reference

Run `toolkit.py` with KiCad Python and `-B`. Put the operation first, followed by the PCB path where required. `--constraints FILE` takes a JSON object. `--plans FILE` accepts a single plan, a list, a generator result with a `proposals` list, or a passing review result with a `plan` object.

| Operation | Inputs and result |
| --- | --- |
| `doctor` | Checks the engine, native dependencies, KiCad CLI version and optional Pilot imports. |
| `inspect_board` | Reads the saved project and reports hashes, copper layers and inventory. |
| `audit_board` | Runs KiCad DRC on a copy and reports metrics, finding counts and opens by net. |
| `diagnose_net` | Requires `nets`. Reports matching airwire endpoints and at most one proposal. |
| `plan_repair` | Returns at most one proposal from the saved project. |
| `generate_candidates` | Returns up to `max_candidates` proposals. Treat these as unvalidated. |
| `validate_candidate` | Evaluates one fingerprinted plan on a copy. Optional `--out DIR` retains a passing project. |
| `compare_candidates` | Evaluates fingerprinted alternatives from the same baseline. Ranks accepted candidates by fewer opens, fewer violations, fewer vias, shorter copper length, then fewer tracks. Optional `--out DIR` retains the winner. |
| `optimize_board` | Generates and validates proposals. Optional `--out DIR` retains the accepted project. |
| `apply_candidate` | Applies one reviewed additive plan to the matching open PCB. Requires `plan.review_hash`, the exact constraints used to review it, explicit authorization and `--confirm`. |
| `rollback_candidate` | Removes the additions recorded by a live apply. Requires explicit authorization, `--confirm`, and `--receipt ID`. |
| `run_benchmark` | Runs repeated repair trials on disposable demo project copies. Accepts benchmark settings in `--constraints FILE`. |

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
| `max_rounds` | Offline optimization only, from 1 to 32. Defaults to 1. One round ranks passing candidates. With more than one round, take the first passing candidate in each round, regenerate against its snapshot and keep its objective for later rounds. Later rounds use the remaining length and via budgets measured against the initial baseline. The search stops at a round with no accepted candidate or once an opens run reaches zero opens. The combined result is an offline project. |
| `objective` | Optional objective selector for automatic proposals and validation. Values are `opens`, `tracks`, `length`, `vias`, and `violations`. |

## Plan fields

- `net` is one exact PCB net name. `objective` is one of the five values above. These two fields are required by the planner interface. The CLI also requires the `source_hash` for plans it receives for comparison, validation or application. Preserve the hash emitted by the toolkit for the exact saved snapshot.
- `review_hash` is emitted inside the accepted plan by successful single-round `optimize_board`, `validate_candidate` or `compare_candidates`. Live apply requires it and the exact constraints from that review. Keep the emitted plan intact. Pass a raw `plan_repair` or `generate_candidates` proposal through validation before live apply. If the source, candidate or constraints change, repeat validation and obtain authorization for the new result.
- `edits` maps existing UUIDs to replacement polylines. Each point is `[x_nm, y_nm]`. An empty list deletes that item. Straight track replacements keep the original width and layer. Existing through vias may be deleted within scope. The writer rejects arcs, non-through via edits and locked or grouped copper.
- `add` contains straight-segment polylines as objects with integer `layer`, integer `width` in nm and `points` with at least two XY points.
- `vias` contains through via objects with `at` as an XY point and integer `diameter` and `drill` in nm.
- `moves` maps each authorized reference to `[x_nm, y_nm, absolute_angle_degrees]`. Review every affected pad and nearby route.

Validation checks strict improvement in the chosen objective, runs refill, all-track-error DRC and schematic parity, and compares findings and unconnected items with the baseline. It checks retained connectivity and verifies the actual saved geometry against the authorized plan. An inherited finding can remain. Treat failed or incomplete checks, a stale fingerprint, or a mismatched scope as a failed review.

The planners are bounded heuristics for local changes. They can miss routable gaps and useful placement changes. Use engineering review for differential pairs, impedance, length matching, current capacity and plane continuity. Refill and inspect pours before adopting a candidate.

## Benchmarks

`run_benchmark` defaults to `quick` with two independent repeats of an injected open. Use `{"mode":"full","repeats":3}` to also test merging a split trace that still has the original copper coverage. `repeats` must be at least two. The default fixture search uses KiCad's installed demo directory. `demos_dir` optionally overrides it. `fixture` optionally adds the absolute path of a private PCB with its sidecars. Keep private fixture configuration and result JSON outside the repository. Benchmark output includes net and geometry information.

```powershell
'{"constraints":{"mode":"full","repeats":3}}' | & $engine -B .\toolkit.py run_benchmark --json
```

The benchmark checks the injected defect, restoration of the targeted geometry, the objective, DRC and parity counts, and matching outcomes across repeats. Review per-case status and skip reasons. A missing private fixture is a failure, while absent installed demos can be skipped. Read the suite's overall status together with its fixture and case statuses.
