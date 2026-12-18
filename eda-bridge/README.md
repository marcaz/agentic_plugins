# EasyEDA Pro bridge

The Python client and local server use only the standard library. The plugin and extension are both version 0.2.1. Their wire protocol is version 2. A separate EasyEDA MCP connection does not indicate FC Bridge availability.

## Connect from Codex, Claude or a terminal

Run the commands below from the eda-bridge source directory. In Codex, open the checkout or locate the installed plugin directory containing eda_client.py. In Claude Code, the plugin root is available as `CLAUDE_PLUGIN_ROOT`. The Claude marketplace commands are `/plugin marketplace add marcaz/agentic_plugins` and `/plugin install eda-bridge@agentic-plugins`. Direct use from the checkout needs no host registration.

1. Start `python server.py`. Use a single bridge server. The server binds to loopback on HTTP 8767 and WebSocket 8776. Change the HTTP port with FC_BRIDGE_HTTP_PORT in both processes.
2. In EasyEDA Pro, import **fc_eda_bridge.eext** under Advanced → Extension Manager. Enable **External interaction** after each import. Use **FC Bridge → Connect**.
3. Open a disposable PCB and wait for it to load. Run `python eda_client.py doctor --pcb PCB_UUID`. Check the live document, editor and extension versions. The optional PCB UUID checks the expected board. `status` only shows the last handshake and connection state.
4. Keep credentials, backups and JSON reports outside the source tree. Use UTF-8 for JSON files and Python lists for nested calls on Windows.

The server accepts local JSON clients. It rejects HTTP requests with an Origin header. WebSocket connections without an Origin are allowed. On Windows the default policy also accepts https://pro.easyeda.com when the loopback connection belongs to the EasyEDA Pro executable under Program Files. A browser with that origin alone does not qualify. If the editor sends one, set FC_BRIDGE_WS_ORIGIN on the server to the exact trusted editor origin. There is no wildcard. Local processes can read board data. Only run this service on a trusted machine.

## Read an open schematic

Run `python eda_client.py doctor` with the schematic page active. Look for `schematic_ready`. The client, server and extension must all be updated to 0.2.1 or later. Restart the server after updating because it loads the catalog once at startup.

For a single part, run `python eda_client.py schematic-pins U1`. It checks the exported project ID and requires one exact designator. An empty native net-name list can occur even when the export contains wired pins.

Use `python eda_client.py schematic-netlist --format EasyEDA --out live.json` for a new UTF-8 file. Omit `--out` for JSON containing the page context and netlist text. The export can include multiple sheets. Match the exact component designator and pin numbers in the live data before drawing conclusions about wiring.

Raw reads include `sch_Netlist.getNetlist`, `sch_ManufactureData.getNetlistFile` (returned as text), and `sch_Net.getNet`, `getAllNets`, `getAllNetsName` and `getCurrentProjectAllNets` when available. The bridge discards reads if the project, tab, page or session changes. Schematic edits remain blocked.

## Diagnose a PCB

Prefix commands with `python eda_client.py`.

| Command | Result |
|---|---|
| `dump --out board.json` | Raw dump and normalized model with per-section coverage. Only complete reads can establish zero. |
| `drc --json` | Strict verbose DRC leaves with original object pairs, category paths, units, positions and rule data. Exit 0 means clean, 1 means violations and 2 means incomplete. |
| `inspect-drc --id ID [--net NET] [--backup backup.zip]` | Live object and selection evidence for both sides. A net query follows cursors and lists Region candidates. |
| `repair-plan --dry-run --id ID [--net NET] [--backup backup.zip]` | Read-only guidance on unresolved evidence, affected pours and parent pads. This report cannot execute a deletion. |
| `snapshot --out before.json` | Capture geometry, netlist, current rule configuration and strict DRC. An incomplete snapshot is still saved for diagnosis and exits 2. |
| `verify --before before.json [--plan plan.json]` | Compare a fresh snapshot with the same project and PCB. Report changed IDs, added, resolved and persistent DRC issues and small via drift. With a plan, check actual retags and dependent fills against the reviewed scope. Netlist changes still need review. |
| `api pcb_PrimitivePour` or `api pcb_PrimitivePour.get --id ID` | Inspect runtime methods. Only catalogued reads are available to `call` and `invoke`. |

For Python wrappers, import `eda_client` and use `build_parser()`, `get_model()` or `rpc("call", path="pcb_Primitive.findPrimitives", args=[{"net": "GND"}])`. See [the API index](api_docs/INDEX.md) for the local type reference. Test capabilities in the installed editor.

### Evidence limits

A missing legacy section is unknown. A failed read is an error. Truncated or damaged collections are partial. The current extension cannot establish complete teardrop coverage, so full verification remains incomplete even if strict DRC is clean. A generic Region alone cannot establish teardrop identity. Never apply a scale factor to DRC positions until checked against known geometry for that API and version.

Use `get_model(True, project, pcb_uuid)` to read a historical backup. Multi-board files require a unique PCB UUID. Paths, references and timestamps can help explain stale geometry. A missing historical track alone cannot justify an edit. The stale net report is advisory. Shorts and floating islands require investigation.

If an ID is unresolved, check the active document and selection again. With separate authorization, save and reopen a disposable copy, wait for readiness and query again. Reopening once made two previously hidden objects selectable. It does not establish a general fix. Never broaden selection, weaken rules, suppress a finding or insert a keepout to hide stale copper. Native deletion requires separate review and exact selection readback. Rebuild only affected pours and verify again after a separately authorized save and reopen.

## Review and apply a plan

Writes are disabled unless the client and server share a private FC_BRIDGE_TOKEN. For a local PowerShell session, set `$env:FC_BRIDGE_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"` before launching both processes from that environment. Keep the token out of command arguments and logs.

1. Preserve a recent recoverable EasyEDA project backup ZIP containing the target PCB. Protect other unsaved work. The client checks the PCB UUID and hashes the ZIP. It cannot prove the backup contains the latest unsaved changes.
2. Generate a plan with `retag OLD NEW --out plan.json` or `repour --ids ID1 ID2 --out plan.json`. Retag covers matching lines, arcs, vias and pours. It rebuilds retagged pours. List any additional affected pours with `--rebuild ID1 ID2`. Repour accepts `--net` and `--layer`. Without filters it lists every pour for review. An explicit empty ID list is rejected.
3. Add `--selected` to require exact selection equality. Review the saved file, including the project, PCB, evidence, before states and every operation. Use new file names for each plan.
4. Run `apply plan.json --recovery backup.zip`. The editor asks once for the listed operations. Cancel if anything differs. Each operation checks live context, lock, expected state and any required selection. Saving, reopening, rule changes and deletion are outside this command.
5. On a partial failure, inspect completed, uncertain and unattempted steps. If the connection drops, the entire outstanding result may be unknown. Read back before planning recovery. Never retry a timed-out write automatically. Run strict DRC and compare snapshots. Verify pad connectivity and rules independently if data is incomplete.

### Migration and release checks

Older extensions can still supply supported reads. Older clients may still display false zeros and cannot issue unguarded writes through the updated server or extension. Replace old `--yes`, `--apply`, direct `set_net` and `apply_set_net` workflows with dry runs and reviewed plans.

Run `python -B -m unittest discover -s tests` and `node --test tests/extension.test.js`. Node is only needed for simulated editor tests. Run `python build_eext.py` after updating both extension version strings. Preserve the existing UUID. Verify archive contents and fresh import on a disposable board before release. Check tab switches, reconnects, changed selections, recovery, fill readback, net connectivity and strict DRC after reopening. Keep private captures out of source control.
