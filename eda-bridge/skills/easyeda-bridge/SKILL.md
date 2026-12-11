---
name: easyeda-bridge
description: Read and edit a live EasyEDA Pro PCB (tracks, vias, arcs, pours, nets) through the eda-bridge extension, local server and CLI, and look up EasyEDA Pro extension API calls in the local reference. Use whenever a task needs data from or changes to a board open in EasyEDA Pro, stale copper nets after "Update PCB", repouring copper, or an EasyEDA Pro extension API question.
---

# EasyEDA Pro bridge

```
EasyEDA Pro + fc_eda_bridge.eext  --ws://127.0.0.1:8776-->  server.py  <--http://127.0.0.1:8767--  eda_client.py
```

All paths below are relative to the plugin root, `${CLAUDE_PLUGIN_ROOT}`. A project may have its own wrapper around `eda_client.py` (for example `tools/eda.py` with extra netlist checks); if the project's CLAUDE.md names one, use it instead.

## Connect
1. Start the server in the background and keep it running: `python "${CLAUDE_PLUGIN_ROOT}/server.py"`. It logs to `server.log` beside it.
2. `python "${CLAUDE_PLUGIN_ROOT}/eda_client.py" status` must show `"connected": true`.
3. Not connected: ask the user to check that the extension is imported (Advanced → Extension Manager → Import `fc_eda_bridge.eext`), that **External interaction** is on for it (it resets after each import), and to use the menu **FC Bridge → Connect**. Trust `status`, not the extension's Status dialog.

## Commands (`eda_client.py`)
| Command | What it does |
|---|---|
| `status` | Link state and the active document |
| `call <ns.fn> '[json args]' [--yes]` | Raw API call. Names ending in modify/create/delete need `--yes` |
| `api <ns>` / `api <ns>.get --id ID` | Functions of a namespace live in the editor, or methods of one primitive |
| `dump [--out f]` | Whole PCB: raw API data plus a normalised model |
| `retag OLD NEW [--apply]` | Moves all copper on net OLD to NEW. Dry run unless `--apply` |
| `repour [--net N] [--layer L] [--ids ...]` | Rebuilds pours. No filter = `rebuildAllCopperRegions`, same as Shift+B |

Python helpers for project scripts: `rpc`, `require_connected`, `live_model`, `get_model(offline, project)`, `apply_set_net`, `build_parser`. `epru.py` reads EasyEDA's hourly project backups (`~/Documents/EasyEDA-Pro/online-projects-backup`) so checks can run with EasyEDA closed. `stale_nets.py` finds copper whose net no longer matches its pads, given a board model and a schematic pin map; islands come out `fixable` (pads of one net), `short` (several nets, never auto-fixed) or `floating`.

## Edit safety
- Every change to the board needs the user's yes for that change: show the dry run first.
- Each edit is read back and its before/after printed. Ctrl+Z in EasyEDA undoes it.
- Teardrops have no API: after net fixes the user reruns Tools → Teardrop, then DRC.
- Repour after moving parts or vias, before DRC.

## API reference
Before any new call, look it up in `api_docs/` (built from `@jlceda/pro-api-types` 0.4.30, Apache-2.0):
- `INDEX.md`: namespaces, settled answers. `ns/<Namespace>.md`: signatures and examples. `types/<IPCB_...>.md`: instance methods. `enums.md`: layer ids, rule types. `api.json`: machine-readable.
- Search: `grep -rn "<name>" "${CLAUDE_PLUGIN_ROOT}/api_docs/ns/"`. Comments are Chinese with English glosses in brackets.
- The live editor can be newer than the type package: confirm with `eda_client.py api <namespace>`.
- Rebuild after a package update: `python -I build_api_docs.py --dts <index.d.ts> --copy-raw`.

Settled facts: PCB coordinates are mil in the data-origin frame; pour-fill coordinates come back in units of 10 mil; layers Top 1, Bottom 2, Inner1 15, Inner2 16, Multi 12; region rule NO_POURS = 7.

## Changing the extension
Edit `extension/`, bump `version` in `extension/extension.json`, run `python build_eext.py`, and have the user import the new `.eext` and turn External interaction on again. The uuid must stay exactly 32 lowercase letters or digits.
