---
name: easyeda-bridge
description: Read live EasyEDA Pro schematic netlists and pin connectivity. Read and edit a live EasyEDA Pro PCB (tracks, vias, arcs, pours, nets) through the eda-bridge extension, local server and CLI, and look up EasyEDA Pro extension API calls in the local reference. Use whenever a task needs data from or changes to a board open in EasyEDA Pro, stale copper nets after "Update PCB", repouring copper, or an EasyEDA Pro extension API question.
---

# EasyEDA Pro bridge

```
EasyEDA Pro + fc_eda_bridge.eext  --ws://127.0.0.1:8776-->  server.py  <--http://127.0.0.1:8767--  eda_client.py
```

Work from the plugin directory containing eda_client.py in Codex, Claude or a source checkout. Read [setup and migration](../../README.md) for authentication and installation. Preserve user projects and installed registrations.

## Check the live target
1. Run `python server.py` from the plugin root. Import the extension only with authorization. Re-enable External interaction after import and use FC Bridge → Connect.
2. For a schematic, use `python eda_client.py doctor` and check for `schematic_ready`. Run `python eda_client.py schematic-netlist --format EasyEDA` or call `rpc("call", path="sch_Netlist.getNetlist", args=["EasyEDA"])`. For a single part, run `python eda_client.py schematic-pins U1`. Check exact designator and pin numbers. An empty net-name query alone cannot establish missing connections. A backup may be stale. Missing or blocked live data cannot establish unwired pins. Use version 0.2.1 or later for client, server and extension. Schematic writes are blocked.
3. For a PCB, run `python eda_client.py doctor --pcb PCB_UUID`. Check the live project, PCB, session and version. Status reports the handshake. Independent MCP status cannot confirm this connection.
4. Use UTF-8 for project JSON. In Python pass nested calls as lists, for example `rpc("call", path="pcb_Primitive.findPrimitives", args=[{"net": "GND"}])`.

## Inspect and verify
- Use `dump --out board.json` and check coverage. Unknown, partial or failed collections cannot establish zero. Keep independent read-only checks available.
- Use `drc --json`, `inspect-drc --id ID --net NET` and `repair-plan --dry-run --id ID --backup backup.zip`. A generic Region or a missing historical track cannot establish a stale teardrop. Check both live objects, parent pads, fill versus pour and exact selection. Historical backup paths and timestamps are supporting evidence only.
- An authorized save and reopen of a disposable copy once made unresolved IDs selectable. Wait for readiness and repeat the query. Never assume a reload fixes copper. Never automate deletion or broaden the selection. Native UI changes require separate authorization and readback.
- Capture `snapshot --out before.json` and compare with `verify --before before.json`. Check intended connectivity, rules, unchanged geometry and strict DRC after rebuilding approved fills and again after an authorized save and reopen. Report incomplete verification even when DRC is clean.

## Changes
Use `retag OLD NEW --out plan.json` or `repour --ids ID ... --out plan.json` for dry runs. Add `--selected` for selection-based edits. List extra dependent pours with retag's `--rebuild`. Check every before state and exact net name. Preserve a matching recovery ZIP. Use `apply plan.json --recovery backup.zip` only for the reviewed scope. One editor approval covers those operations. Stop after any unexpected result or disconnect. Read back before planning recovery. Never retry a timed-out write automatically. Raw writes and unknown methods are blocked.

## API reference
Before any new call, look it up in `api_docs/` (built from `@jlceda/pro-api-types` 0.4.30, Apache-2.0):
- `INDEX.md`: namespaces, settled answers. `ns/<Namespace>.md`: signatures and examples. `types/<IPCB_...>.md`: instance methods. `enums.md`: layer ids, rule types. `api.json`: machine-readable.
- Search: `grep -rn "<name>" "${CLAUDE_PLUGIN_ROOT}/api_docs/ns/"`. Comments are Chinese with English glosses in brackets.
- The live editor can be newer than the type package: confirm with `eda_client.py api <namespace>`.
- Rebuild after a package update: `python -I build_api_docs.py --dts <index.d.ts> --copy-raw`.

Check coordinate scales against known geometry per API and version before navigation. Common layer IDs include Top 1, Bottom 2, Inner1 15, Inner2 16, Multi 12; region rule NO_POURS = 7.

## Changing the extension
Edit `extension/`, bump `version` in `extension/extension.json`, run `python build_eext.py`, and have the user import the new `.eext` and turn External interaction on again. Preserve the existing UUID and match the JavaScript version to the manifest.
