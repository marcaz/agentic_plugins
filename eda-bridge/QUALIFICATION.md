# FC Bridge 1.0.0-rc.1 qualification

This candidate combines the project, routing, engineering, layout and transfer stages in one package. Production sign-off remains open.

| Environment | Result | Coverage |
| --- | --- | --- |
| Windows, Python 3.12.10, Node 24.19.0, simulated editor | Passed | Packaged extension over isolated HTTP and WebSocket ports, PCB regression, schematic placement, wire, rename, single wire recovery, multi-sheet block, port and flag readback |
| Mixed versions | Limited | Doctor reports separate versions. Project writes require matching server and extension with protocol 2. Earlier reads depend on the available catalog. |
| EasyEDA Pro, all live builds | Unverified | No import, connection, supplier request or real project change during qualification. The manifest engine range is a target. |

## Reproduce the offline tests

Run from the plugin directory with Python and Node with built-in WebSocket support.

```powershell
python -B build_eext.py
python -B -m unittest discover -s tests
node --test tests/extension.test.js
```

The source checkout also runs a historical backup regression. The distributable excludes that private fixture and its test module. The transport tests compare the extension archive against the manifest and JavaScript byte for byte. Test cases use synthetic device and project records. No stock, price or hardware performance is established.

## Live qualification still required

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
