# eda-bridge

A live link between the EasyEDA Pro editor and command-line tools. It reads and edits tracks, vias, arcs and pours on the open PCB, which the third-party easyeda-pro MCP cannot do. Standard-library Python only.

```
EasyEDA Pro + fc_eda_bridge.eext  --ws://127.0.0.1:8776-->  server.py  <--http://127.0.0.1:8767--  eda_client.py
```

The plugin adds the `easyeda-bridge` skill, which tells Claude how to connect, which commands exist, and where to look up API calls.

## Install
```text
/plugin marketplace add marcaz/agentic_plugins
/plugin install eda-bridge@agentic-plugins
```

## Setup (once)
1. In EasyEDA Pro, go to Advanced → Extension Manager → Import and pick `fc_eda_bridge.eext`.
2. In the extension's entry under Installed, turn on **External interaction**.
3. Start the server and keep it running: `python server.py`. It writes a log to `server.log`.
4. The extension connects on start-up and retries every 3 s, so the server can be restarted at any time. To connect by hand, use the menu **FC Bridge → Connect**.

To rebuild after changing `extension/`, run `python build_eext.py`, then import the new `.eext`. The uuid in `extension.json` must be exactly 32 lowercase letters or digits. The HTTP port can be changed with `FC_BRIDGE_HTTP_PORT`.

## Use
| Command | What it does |
|---|---|
| `python eda_client.py status` | Shows whether the extension is connected and which document is active |
| `python eda_client.py retag OLD NEW [--apply]` | Moves all copper on net OLD to net NEW |
| `python eda_client.py call <ns.fn> '[args]' [--yes]` | Raw API call. Calls that modify, create or delete need `--yes` |
| `python eda_client.py repour [--net N] [--layer L] [--ids ...]` | Rebuilds copper pours. No filter: `rebuildAllCopperRegions`, the same as Shift+B (EasyEDA ≥ 4.1). With a filter: pour by pour (extension ≥ 0.1.5). |
| `python eda_client.py api <ns>` / `api <ns>.get --id ID` | Lists the functions of a namespace, or the methods of one primitive |
| `python eda_client.py dump [--out f]` | Saves the whole PCB (raw API data and the normalised model) |

## Using it from a project
Import `eda_client` and add project subcommands with `build_parser()`; see its docstring. `epru.py` reads EasyEDA's hourly project backups (offline, EasyEDA can be closed). `stale_nets.py` compares a board model with a schematic pin map and reports copper whose net no longer matches its pads:

| Island touches | Verdict | What a wrapper should do |
|---|---|---|
| Pads of one net | `fixable` | Move it to that net with `apply_set_net` |
| Pads of two or more nets | `short` | Report only; reroute by hand |
| No pads | `floating` | Report only |

Example wrapper: `rp_fc_fable/tools/eda.py` (adds `stale` and `fix-stale` against the project's netlist export). It finds this folder through `EDA_BRIDGE_DIR` or a sibling `agentic_plugins/eda-bridge`.

## API reference
`api_docs/` is a local EasyEDA Pro extension API reference built from `@jlceda/pro-api-types` 0.4.30 (Apache-2.0, see `api_docs/raw/LICENSE`) plus summaries of the extension guide pages. Start with `api_docs/INDEX.md`. Rebuild with `python -I build_api_docs.py --dts <index.d.ts> [--copy-raw]`; hand-written notes go in `api_docs/INDEX_notes.md`.

## Tests
`python -m unittest discover -s tests`

## Limits
- The EasyEDA API is marked beta. Every edit is read back, and the net before and after is printed.
- Teardrops have no API. After a net fix, rerun Tools → Teardrop in EasyEDA, then run DRC.
- The offline backup is hourly; compare its time with your netlist export.
- The menu's Status dialog may not reflect the live link. `eda_client.py status` is the reliable check.
