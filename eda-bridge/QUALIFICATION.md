# FC Bridge 1.0.0-rc.6 qualification

This candidate combines the project, routing, engineering, layout and transfer stages in one package. Production sign-off remains open.

| Environment | Result | Coverage |
| --- | --- | --- |
| Windows, Python 3.12.10, Node 24.19.0, simulated editor (rc.6) | Passed | rc.6 commands below, packaged extension over isolated HTTP and WebSocket ports, PCB regression, schematic placement, wire, rename, single wire recovery, multi-sheet block, port and flag readback |
| Mixed versions | Limited | Doctor reports separate versions. Project writes require matching server and extension with protocol 2. Earlier reads depend on the available catalog. |
| EasyEDA Pro 4.1.128, Full Online (rc.5, historical) | Partial | Five disposable projects, live library reads and restored archives. Placement, wires, rename and empty sheet transfer passed. Direct marker writes failed verification. |
| EasyEDA Pro 4.1.128, rc.6 | Pending | No live reads or writes of rc.6 performed yet. |
| Other editor builds | Unverified | The manifest engine range is a target. |

## rc.6 offline results

Run on Windows with Python 3.12.10 and Node 24.19.0 from the plugin directory after `python -B build_eext.py`:

- `python -B -m unittest discover -s tests`: 227 tests ran, 224 passed, 3 skipped (opt-in private-fixture tests, enabled by `EDA_BRIDGE_PRIVATE_FIXTURES`).
- `node --test tests/extension.test.js`: 47 tests passed against the simulated editor, including the `tests/ext_*.test.js` files it loads.

Offline coverage uses synthetic fixtures for every rc.6 item: NC tri-state pin reads, text capture and replacement, NC-to-wire, wire split, device replacement planning, board inventory, scoped PCB reads with timeouts and prompt stops, bounded PCB netlist and labelled sync fallback, footprint resolution and layer coverage, clone preview and binding verification, copper `overall` with unknown teardrops, netlist-level project diff, recovery ZIP checks, stale handshake detection and supplier ERC explanations. The extension archive keeps UUID `fcedabridge000000000000000000001` and matches the manifest and JavaScript byte for byte.

## rc.6 live results

- Disposable project: `EDA_BRIDGE_DISPOSABLE_TEST_rc6`, UUID `93b43f956a1044b9a076f0bc886ea285`, created with File > Project Save as (a copy).
- Editor: EasyEDA Pro 4.1.128.
- Live qualification of rc.6 is **pending**. The rc.6 extension must be installed in the editor and the bridge server running. No live reads or writes of rc.6 have been performed yet.

## Remaining unverified in rc.6

- Every rc.6 command against a live editor, including identity confirmation with `doctor --expect-project` and the connect-time hello label.
- Live writes: text replacement, NC-to-wire, wire split, device replacement and footprint binding. Each needs a separately authorized plan on the disposable project.
- Whether `NoConnected` is reported for unflagged pins on 4.1.128. Until confirmed, such pins may read `nc: "unknown"`.
- Save or sync prompt detection in `pcb-read`, which is heuristic, and tab restoration after a scoped read.
- Bounded PCB netlist timing on a populated board.
- The footprint and symbol switch options of `sch_PrimitiveComponent.modify` on 4.1, which may be no-ops. There is no device-swap API.
- Field mappings reported as `unknown`: footprint pad corner radius unit, `specialPad` shapes, 3D model location, the spelling of a non-default `TrackPhysics` net rule and the recovery ZIP record to snapshot primitive mapping.
- Supplier listing `otherProperty` key names for live supplier explanations.
- Teardrop coverage. `overall` stays incomplete and manual teardrop inspection remains pending by design.

## Live findings on 4.1.128 (rc.5, historical)

- RC1 rejected a horizontal preview. RC5 accepted the same class of preview on both affected sheets without mutating either one. In a disposable project a valid preview also passed with a point-only wire present. New zero-length wires, diagonal wires and contact with a foreign point were rejected.
- RC5 read two complete sheets, checked numbered pins, produced SVG previews, placed two C25804 test devices, connected R3.2 to R4.1, then renamed their net. Independent export confirmed the other pins were unchanged. Circuit and project verification passed. ERC reported two resolved floating pins and no new finding for this wire. The other test pins were intentionally open.
- EasyEDA assigns local device IDs. The single-placement path corroborates the order code, supplier, library, unit and pin map. Full block placement with remapped library geometry remains unqualified. Keyword and LCSC search, symbol and footprint retrieval worked. Incomplete datasheet and land evidence blocked device qualification. Calculations and ranking were exercised with synthetic evidence against a disposable snapshot.
- Restored project comparisons passed. A new sheet appeared before its new name became visible to the extension. The first run stopped and the journal recorded uncertainty. Independent readback verified the intended result. The subsequent transfer to a separate disposable destination reconciled the final step through a stable full comparison. No write was replayed. A multi-step run interrupted before its last step still needs review.
- Direct port and ground flag tests each created the requested marker and changed the intended pin. Each also created a zero-length, unnamed wire with a new SHOWDANDLING warning. The second port was never attempted. The CLI now rejects these bare-pin operations before sending them on 4.1.128. The extension alone lacks this preflight. Existing wire junction markers, production transfers of populated blocks and end-to-end live part qualification remain unverified. Keep these operations off production designs.

## Reproduce the offline tests

Run from the plugin directory with Python and Node with built-in WebSocket support.

```powershell
python -B build_eext.py
python -B -m unittest discover -s tests
node --test tests/extension.test.js
```

The source checkout also runs a historical backup regression. The distributable excludes that private fixture and its test module. The transport tests compare the extension archive against the manifest and JavaScript byte for byte. Test cases use synthetic device and project records. No stock, price or hardware performance is established.

## Live regression and remaining qualification checklist

1. On authorized disposable projects, record the editor build and doctor output. Verify the unchanged extension UUID, import of a prerelease version, external interaction, ready state, identity and stable repeated snapshots. Confirm the restore origin separately. Check copy isolation and unsaved work before any mutation.
2. Place a passive, connect exact pins and rename an eligible net. Compare real export, geometry, native pin coordinates, grouping, symbol and footprint IDs, attributes and ERC with the expected change. Test a rejected outdated plan and an unexpected tab switch.
3. Exercise an existing controller and a new transceiver page. Check TX and RX separately, connector paths, supplies and grounds. Deliberately swap the expected signal memberships in an offline comparison and require rejection. Check port direction and flag type readback. Test missing methods and an interrupted second sheet.
4. Repeat with a pre-existing electrical error. Require no new errors, review added warnings explicitly and explain all changed pins. Compare a verified copy to a separate disposable destination before and after transfer. Reject a changed destination. With separate authorization, save and reopen the disposable result and repeat readback.
5. Record results per editor build. Keep failures and unavailable checks visible. Do not claim production compatibility until the full sequence passes.

## Known boundaries

- Device matching covers primary bindings. Stock and datasheet records are supplied evidence. No automatic purchasing, background export or import is included.
- Layout uses supplied transforms, pin geometry and optional sheet bounds. It places new symbols and routes orthogonal wires. Existing objects stay fixed. A required move, reroute, unsupported standalone label or ambiguous junction needs a separate design decision. Editor-wide beta layout and routing are disabled.
- The API may omit marker type, lock or group state. Unknown marker types block dependent verification. An editor may add attributes, merge wires or assign automatic nets differently. Unexpected differences stop the run and require readback. A stop after an editor call can leave a partial change.
- Snapshots and recovery checks cover observable schematic data. They cannot establish full project recoverability, prove that all files were saved or validate hardware. Recovery, plan regeneration and comparison run in the trusted local CLI. Keep the token and local evidence private.
