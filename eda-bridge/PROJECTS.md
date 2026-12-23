# Reviewing a multi-sheet change

Use the project commands in [README.md](README.md) with a disposable copy. The functions in `projects.py` take JSON objects and never call the editor. The CLI handles live capture, archive checks, engineering validation and editor approval.

## Plan

Start with a complete snapshot of the copy. A project request extends a circuit request with optional `newPages`, `ports`, `flags` and `reviewWarnings`. For example, these fields would connect a controller and interface once the circuit's placements and wires supply the two named junctions.

```json
{
  "newPages": [{"id":"@interface","name":"Interface","schematic":"parent-id"}],
  "ports": [
    {"page":"controller-id","direction":"OUT","net":"TX","x":10,"y":0},
    {"page":"@interface","direction":"IN","net":"TX","x":90,"y":0}
  ],
  "flags": [{"page":"@interface","flag":"Ground","net":"GND","x":90,"y":40}]
}
```

Use the exact parent schematic ID, board name and page IDs from the snapshot. A new page inherits its parent's board. Use its unique `@` alias throughout the request. The editor assigns a real ID on creation. A later snapshot binds that new ID by board, parent and name. Coordinates use the same integer units as the schematic snapshot.

* A connection references pins on one page. Two equal local net names on different pages stay separate. Ports and flags declare shared names within one parent schematic.
* Place a marker on a matching wire or pin. An empty pin at a marker point acquires the named net. A conflicting net or no-connect pin blocks the plan.
* Port directions are `IN`, `OUT` and `BI`. A shared port needs two or more pages, an output or bidirectional endpoint and at most one output. Flags are `Power`, `Ground`, `AnalogGround` and `ProtectGround`. An unknown existing marker reserves its point and prevents dependent changes. Unknown new marker types leave verification incomplete.
* `plan(snapshot, spec)` returns a serial list of operations, zero-based dependency indices, intended navigation, groups, shared nets and pin changes. `preview(snapshot, plan)` regenerates the plan and returns SVG. Review the sheet order, numbered pin endpoints and exact nets. Validate engineering evidence separately before considering a write.

## Verify and transfer

Use `diff(before, after)` to inspect added and removed objects, changed page properties, per-pin net and NC membership and electrical findings. `verify(before, after, plan)` also checks scope, identity, geometry and the ordered plan against its baseline. Existing electrical violations remain visible through the snapshots. New errors fail. New warnings require the exact reviewed finding rows in `reviewWarnings`. Treat incomplete coverage as a stop.

`diff` also returns `componentChanges` (modified components by page and designator), `netChanges` (`merges`, `splits`, `renumbered`, `renamed`, `attached`, `detached`, `moved`, classified by endpoint sets across pages and independent of ERC) and `coverage` with `text`, `attribute` and `nc` as `complete` or `partial`. Partial coverage makes the outcome `incomplete` and lists the affected pages in `issues`. Pins whose NC state is unknown carry `nc: "unknown"`.

The `project-diff` command adds `netlist` from `netdiff.compare`. Without `--before-netlist` and `--after-netlist` its `coverage` is `not_supplied` and the outcome is unchanged. With both EasyEDA netlist exports (format 2.0.0) it reports `components`, `netRules`, `sections`, `summary`, `changed` and `issues`. Its `coverage` is `complete` only when the net-rule structure is recognised. Otherwise `changed` is `unknown`, the diff `outcome` becomes `incomplete` and the schematic verdict moves to `schematicOutcome`. Supply both files or neither.

Capture and certify a matching recovery archive for the original and the working copy. Verify the copy, then capture the original again. `transfer(original, copy_before, copy_after, current_original, plan)` requires a separate project, unchanged original and accounted-for unsaved work. `match(source, target)` maps pages by board, parent name and page name, corroborates primitive matches using geometry, properties and pins, and compares electrical findings. Ambiguous matches block transfer. Source and destination IDs may differ.

Transfer regenerates the operations against the destination, binds the recovery digest and includes the copy's verification report. The approval hash identifies the candidate. A human must still review and authorize it. Post-transfer verification compares the destination against the verified copy, including all pages and electrical findings. Keep the four snapshots, reviewed copy plan and recovery ZIP until that check passes.

## Recover after interruption

Keep one writer and a fresh local journal file per run. The adapter creates it exclusively, records `started` before each operation and flushes each event to disk. An unfinished start counts as uncertain. `inspect_journal(path)` reports completed, failed, uncertain and unattempted indices and includes operation results. The hash chain checks internal consistency. Keep the file protected alongside the reviewed plan.

After a disconnect, stop. Capture a fresh snapshot and compare it with the original baseline and the recorded results. Check the actual IDs assigned to new pages and parts, all pin changes and the electrical report. Never replay a timed-out step. Review and authorize any recovery separately. A journal cannot undo an edit or establish atomic rollback.
