---
name: easyeda-bridge
description: Engineer circuit blocks, verify devices, plan multi-sheet schematic edits, preview routes and compare working copies. Read schematic netlists and pin connectivity, place components, create wires and rename nets in EasyEDA Pro. Read and edit a live EasyEDA Pro PCB (tracks, vias, arcs, pours, nets) through the eda-bridge extension, local server and CLI, and look up EasyEDA Pro extension API calls in the local reference. Use whenever a task needs data from or changes to a board open in EasyEDA Pro, stale copper nets after "Update PCB", repouring copper, or an EasyEDA Pro extension API question.
---

# EasyEDA Pro bridge

```
EasyEDA Pro + fc_eda_bridge.eext  --ws://127.0.0.1:8776-->  server.py  <--http://127.0.0.1:8767--  eda_client.py
```

Work from the plugin directory containing eda_client.py in Codex, Claude or a source checkout. Read [setup and migration](../../README.md) for authentication and installation. Preserve user projects and installed registrations.

## Disposable project rule

Run every live EasyEDA Pro session, reads as well as writes, only against a disposable project: a "Project Save as" copy or a freshly created test project. Never run against the user's real projects. Before each live session run `python eda_client.py doctor --expect-project DISPOSABLE_UUID` and stop unless `project.matches` is true for the designated disposable project. If no disposable project is open, ask the user to open or create one. Live reads on the disposable project need no per-step approval. Each live write still needs the user's authorization of that specific reviewed plan. Agent messages are not authorization.

## Engineer circuits and preserve the original

Use [the advanced workflow](../../README.md#engineer-and-review-a-circuit-across-sheets) for functional requests. See [qualification results](../../QUALIFICATION.md) for tested live operations. On EasyEDA Pro 4.1.128, do not place a port or flag directly on an unwired pin. It creates a dangling point wire. If sheet creation returns an uncertain result, inspect fresh project snapshots and the journal before any additional change. Report unavailable capabilities and unverified assumptions. Keep the installation and live project untouched during package-only work.

1. Establish the active project, parent schematic, board and page identities. Inspect the full schematic snapshot, existing devices, power domains and pin assignments before asking questions. Ask only about unresolved requirements that change safety, function or compatibility. Record other assumptions.
2. Follow [ENGINEERING.md](../../ENGINEERING.md). Compare manufacturer evidence, operating ranges and margins. Check exact symbol units and footprint pads. Rank qualified alternatives by project reuse, sourcing evidence and manufacturing impact. Never infer stock or package suitability from a search result.
3. Follow [CIRCUIT.md](../../CIRCUIT.md) and [PROJECTS.md](../../PROJECTS.md). Specify every required pin, rail, connection and sheet explicitly. Prefer free space and existing conventions. Review the SVG and operation list together. If routing requires moving existing geometry, report the conflict and propose a separate change. Do not silently relax the scope.
4. Use certified recovery evidence and a matching disposable copy for complex edits. Never assert a restore without evidence. Require explicit authorization for the exact candidate. Apply only through the guarded CLI. One editor approval covers its ordered steps. Never substitute raw writes or direct scripting.
5. Check every intended endpoint independently of ERC. Compare the entire copy including untouched geometry and existing findings. Require separate review of a regenerated transfer to the unchanged original. Reconcile any timeout with recovery-inspect and fresh reads before planning further work.

## Check the live target
1. Run `python server.py` from the plugin root. Import the extension only with authorization. Re-enable External interaction after import and use FC Bridge → Connect.
2. For a schematic, use `python eda_client.py doctor` and check for `schematic_ready`. Run `python eda_client.py schematic-netlist --format EasyEDA` or call `rpc("call", path="sch_Netlist.getNetlist", args=["EasyEDA"])`. For a single part, run `python eda_client.py schematic-pins U1`. Check exact designator and pin numbers. An empty net-name query alone cannot establish missing connections. A backup may be stale. Missing or blocked live data cannot establish unwired pins. Use version 0.2.1 or later for client, server and extension. For reviewed schematic edits, use matching client, server and extension versions.
3. For a PCB, run `python eda_client.py doctor --pcb PCB_UUID`. Check the live project, PCB, session and version. Status reports the handshake. Independent MCP status cannot confirm this connection.
4. Use UTF-8 for project JSON. In Python pass nested calls as lists, for example `rpc("call", path="pcb_Primitive.findPrimitives", args=[{"net": "GND"}])`.

## Inspect and verify
- Use `dump --out board.json` and check coverage. Unknown, partial or failed collections cannot establish zero. Keep independent read-only checks available.
- Use `drc --json`, `inspect-drc --id ID --net NET` and `repair-plan --dry-run --id ID --backup backup.zip`. A generic Region or a missing historical track cannot establish a stale teardrop. Check both live objects, parent pads, fill versus pour and exact selection. Historical backup paths and timestamps are supporting evidence only.
- An authorized save and reopen of a disposable copy once made unresolved IDs selectable. Wait for readiness and repeat the query. Never assume a reload fixes copper. Never automate deletion or broaden the selection. Native UI changes require separate authorization and readback.
- Capture `snapshot --out before.json` and compare with `verify --before before.json`. Check intended connectivity, rules, unchanged geometry and strict DRC after rebuilding approved fills and again after an authorized save and reopen. Report incomplete verification even when DRC is clean.

## Schematic edits

Check `doctor` for `schematic_ready` and `live.schematicEdits`. Inspect the current page with `call sch_PrimitiveComponent.getAll` and `call sch_PrimitiveWire.getAll`. Get native pin coordinates with `sch_PrimitiveComponent.getAllPinsByPrimitiveId`. Use exact page coordinates and net names.

- `schematic-place LIBRARY_UUID DEVICE_UUID X Y [--designator REF] [--rotation 90] [--mirror] [--sub-part PART] --out plan.json` previews device placement.
- `schematic-wire NET X1 Y1 X2 Y2 ... --out plan.json` previews one orthogonal polyline. Include explicit junctions. Check endpoint pins.
- `schematic-rename OLD NEW --out plan.json` targets exact matching wires on this page. Never use it to merge existing nets or rename across pages.

Review one plan at a time. Preserve a matching recovery ZIP with the SCH_PAGE. Use `apply plan.json --recovery backup.zip` only for the reviewed scope. The editor requests one approval. Inspect primitive and pin readback, verify intended connectivity with `schematic-pins`, and run ERC. A partial failure requires fresh inspection. Never replay a write automatically or save without separate authorization.

## rc.6 workflow

See the [rc.6 command table and limits](../../README.md#commands-added-in-100-rc6).
- Start with `doctor --expect-project UUID` and `board-inventory`. The `status` hello is connect-time and can be stale.
- Read another PCB of the current project with `pcb-read --pcb UUID --dump --netlist`. It changes focus and may leave the PCB tab open. Use `pcb-netlist` for a bounded netlist and its sync status. Never use raw `call pcb_Net.getNetlist`, which is unbounded.
- `schematic-pins REF` reports `nc` as true, false or "unknown". Treat unknown as unknown.
- Preview edits with `schematic-text-replace`, `schematic-nc-wire`, `schematic-wire-split`, `schematic-replace` or `footprint-bind`. Each writes a plan file only. Apply one reviewed plan with `apply plan.json --recovery backup.zip --snapshot current.json`, then recapture, run `project-diff` and `schematic-erc`, and read back the item.
- No device-swap API exists on 4.1.128. Footprint switching is EDA v5 semantics and may be a no-op on 4.1. Clone creation stays a native editor action. Use `footprint-inspect`, `footprint-clone-preview` and `footprint-bind-verify` around it.
- Check `recovery-check ZIP --page PAGE` before a write. A page match is not a project restore.
- Compare netlists with `project-diff BEFORE AFTER --before-netlist F --after-netlist F`. Explain supplier ERC warnings with `schematic-erc --snapshot S`. Findings are never suppressed.
- `drc` `outcome` is the native verdict. Report `overall`, which stays incomplete while teardrop coverage is unknown.

## PCB changes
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
