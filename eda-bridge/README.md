# EasyEDA Pro bridge

The Python client and local server use only the standard library. The plugin and extension are both version 1.0.0-rc.6. Their wire protocol is version 2. The rc.6 additions to protocol 2 are additive: new catalogued operations and new output fields only. A separate EasyEDA MCP connection does not indicate FC Bridge availability.

**Release candidate.** Live wire creation, rename, placement and empty sheet transfer were verified on EasyEDA Pro 4.1.128. Direct port and flag placement on bare pins caused dangling-wire warnings and is blocked by the CLI on that build. See [qualification results](QUALIFICATION.md) before considering any edits.

## Connect from Codex, Claude or a terminal

Run the commands below from the eda-bridge source directory. In Codex, open the checkout or locate the installed plugin directory containing eda_client.py. In Claude Code, the plugin root is available as `CLAUDE_PLUGIN_ROOT`. The Claude marketplace commands are `/plugin marketplace add marcaz/agentic_plugins` and `/plugin install eda-bridge@agentic-plugins`. Direct use from the checkout needs no host registration.

1. Start `python server.py`. Use a single bridge server. The server binds to loopback on HTTP 8767 and WebSocket 8776. Change the HTTP port with FC_BRIDGE_HTTP_PORT in both processes.
2. In EasyEDA Pro, import **fc_eda_bridge.eext** under Advanced → Extension Manager. Enable **External interaction** after each import. Use **FC Bridge → Connect**.
3. Open a disposable PCB and wait for it to load. Run `python eda_client.py doctor --pcb PCB_UUID`. Check the live document, editor and extension versions. The optional PCB UUID checks the expected board. `status` only shows the last handshake and connection state.
4. Keep credentials, backups and JSON reports outside the source tree. Use UTF-8 for JSON files and Python lists for nested calls on Windows.

When several editor windows compete for a connection, set FC_BRIDGE_PROJECT to the exact project UUID before starting the server. This filters incoming handshakes by project, protocol and matching extension version. Continue to verify the active document before every plan.

The server accepts local JSON clients. It rejects HTTP requests with an Origin header. WebSocket connections without an Origin are allowed. On Windows the default policy also accepts https://pro.easyeda.com when the loopback connection belongs to the EasyEDA Pro executable under Program Files. A browser with that origin alone does not qualify. If the editor sends one, set FC_BRIDGE_WS_ORIGIN on the server to the exact trusted editor origin. There is no wildcard. Local processes can read board data. Only run this service on a trusted machine.

## Read an open schematic

Run `python eda_client.py doctor` with the schematic page active. Look for `schematic_ready`. The client, server and extension must all be updated to 0.2.1 or later. Restart the server after updating because it loads the catalog once at startup.

For a single part, run `python eda_client.py schematic-pins U1`. It checks the exported project ID and requires one exact designator. An empty native net-name list can occur even when the export contains wired pins. Each pin reports `nc` as `true`, `false` or `"unknown"`. A No Connect flag is identified by the pin primitive ID, and `nc` stays `"unknown"` where the editor does not report the flag state. Unknown is never treated as connected or unconnected.

Use `python eda_client.py schematic-netlist --format EasyEDA --out live.json` for a new UTF-8 file. Omit `--out` for JSON containing the page context and netlist text. The export can include multiple sheets. Match the exact component designator and pin numbers in the live data before drawing conclusions about wiring.

Raw reads include `sch_Netlist.getNetlist`, `sch_ManufactureData.getNetlistFile` (returned as text), and `sch_Net.getNet`, `getAllNets`, `getAllNetsName` and `getCurrentProjectAllNets` when available. The bridge discards reads if the project, tab, page or session changes. Raw schematic writes remain blocked.

## Engineer and review a circuit across sheets

Use matching 1.0.0-rc.6 packages. Review [engineering evidence](ENGINEERING.md), [placement and routing](CIRCUIT.md) and [project transfer](PROJECTS.md). The engineering agent chooses the circuit and records the sources, assumptions, calculations, devices and intended pin pairs. Python checks that evidence and builds explicit operations. It cannot certify hardware performance.

Start on the intended schematic. Use private paths for all arguments below. The examples use short relative names for readability. Each output must be a new file.

```powershell
python eda_client.py doctor
python eda_client.py schematic-scan
python eda_client.py schematic-snapshot --out source.json
python eda_client.py schematic-erc
python eda_client.py device-search "ORDER-CODE"
python eda_client.py device-check selection.json --live --out checked.json
python eda_client.py device-rank alternatives.json
python eda_client.py circuit-spec spec.json --snapshot source.json
python eda_client.py project-plan source.json spec.json --out proposal.json
python eda_client.py circuit-preview source.json proposal.json --out proposal.svg
```

Scanning lists the active project's sheets. A snapshot opens and activates sheets as needed, leaves tabs open, restores the initial tab while the bridge controls focus, and compares two passes. Avoid changing focus during a scan. Check coverage, errors and electrical findings. A missing field or unresolved marker can prevent a dependent operation. Existing flat endpoint pairs and repeated points are interpreted only during geometry checks. Raw snapshots stay intact. New paths must contain nonzero orthogonal segments. Keep intended pin membership separate from ERC. The project diff reports added, removed and persisting findings.

### Certify each destination before planning a write

Arrange a restore of that destination's recovery ZIP in a separate disposable project. The bridge never exports, imports, saves, closes or switches projects automatically. Run the first command with that restored project active. Using --restored-from attests that this exact ZIP supplied the restore. The CLI hashes the file, checks source page IDs and compares the two snapshots with remapped identities. It cannot authenticate the origin of a restore or prove recovery of data outside the captured schematic. If unsaved work is uncertain, stop at preview.

```powershell
python eda_client.py schematic-snapshot --restored-from destination.zip --out restored.json
python eda_client.py recovery-certify source.json restored.json destination.zip --out before.json
```

Regenerate and review the plan against the certified baseline. A single wire can use the local path with a verified recovery point. For example, replace PAGE, endpoints and net with the exact identities.

```powershell
python eda_client.py schematic-connect before.json PAGE U1.1 R1.1 TX --out wire.json
python eda_client.py circuit-preview before.json wire.json --out wire.svg
python eda_client.py project-apply before.json wire.json --recovery destination.zip --journal wire.jsonl
```

### Verify a working copy and transfer only the reviewed delta

Use a separately supplied matching working copy for a block, multiple operations, ports, flags or new sheets. Certify the original and the copy separately as original.json and copy-before.json. Author the spec using the copy's page IDs. Run these commands on the copy after review and authorization. Writes use the shared token described below and one editor confirmation per plan. A circuit-plan is for analysis. Only a project-plan or transfer-plan is executable through project-apply.

```powershell
python eda_client.py project-plan copy-before.json spec.json --out copy-plan.json
python eda_client.py circuit-preview copy-before.json copy-plan.json --out copy.svg
python eda_client.py project-apply copy-before.json copy-plan.json --original original.json --recovery copy.zip --journal copy.jsonl --out result.json
python eda_client.py schematic-snapshot --out copy-after.json
python eda_client.py project-diff copy-before.json copy-after.json
python eda_client.py project-verify copy-before.json copy-after.json copy-plan.json
```

Require verified readback. Return to the original, recapture and certify it as current.json against the same original recovery file. Changed session, stale baseline or ambiguous mapping requires fresh review. Inspect the resulting transfer and authorize it separately before applying.

```powershell
python eda_client.py transfer-plan original.json copy-before.json copy-after.json current.json copy-plan.json --out transfer.json
python eda_client.py circuit-preview current.json transfer.json --out transfer.svg
python eda_client.py project-apply current.json transfer.json --original original.json --copy-before copy-before.json --copy-after copy-after.json --copy-plan copy-plan.json --recovery original.zip --journal transfer.jsonl --out transfer-result.json
```

On interruption run `python eda_client.py recovery-inspect copy.jsonl` with the affected journal. Reconcile all attempted operations with fresh snapshots. Journal completion describes individual steps only. Verify the whole project separately. There is no automatic rollback or replay.

## Edit the active schematic page

Use matching versions of the client, server and extension. Restart the server after upgrading. Check `doctor` for `schematic_ready` and `live.schematicEdits`. Set the shared token as described under [Review and apply a plan](#review-and-apply-a-plan). Test on a disposable project first.

Each command below previews a separate change. The coordinates are illustrative EasyEDA schematic coordinates. Replace the library and device UUIDs with a matching pair from your device library. Generate each plan against the current page after any earlier edits.

```powershell
python eda_client.py schematic-place LIBRARY_UUID DEVICE_UUID 100 200 --designator R10 --rotation 90 --out place.json
python eda_client.py schematic-wire DATA 100 200 140 200 140 240 --out wire.json
python eda_client.py schematic-rename DATA DATA_OUT --out rename.json
```

- **Placement** uses a library device and optionally a designator, `--sub-part`, `--mirror` and rotation in 90-degree increments. The editor assigns the primitive ID. Check the origin, orientation and clear space before applying.
- **Wiring** uses a named, continuous horizontal or vertical polyline. Include exact pin and junction coordinates as vertices. Different-net wire endpoints, overlapping segments and implicit junctions are rejected. Interior crossings do not imply a connection. Pin contact and symbol overlap still need review. The editor may merge same-net wire groups.
- **Rename** updates all exact matching wire groups on the active page. A destination that is already in use, a known port or flag controlling the net, a locked target or exported pins outside this page block the operation. Project-wide renames and net merges require separate review.
- Use `call sch_PrimitiveComponent.getAll` and `call sch_PrimitiveWire.getAll` to inspect native geometry. Python callers can use `rpc("call", path="sch_PrimitiveComponent.getAllPinsByPrimitiveId", args=[primitive_id])` for pin coordinates.

Review the preview and preserve the matching project backup ZIP containing the open SCH_PAGE. The saved plan contains private page geometry and exported pin assignments. Store it outside the checkout. To apply one reviewed plan, run `python eda_client.py apply wire.json --recovery backup.zip` and confirm the exact operations in EasyEDA. A page switch, reconnect or changed baseline invalidates the plan.

Inspect returned primitive IDs and pin changes. Recheck intended endpoints with `schematic-pins` and run ERC in the editor. Geometry readback alone cannot establish that an intended pin was connected. An incomplete result may follow a partial edit. Stop, inspect the page and recover before making a fresh plan. The bridge never saves or rolls back automatically.

## Commands added in 1.0.0-rc.6

Prefix commands with `python eda_client.py`. Reads are read-only RPCs. Edit commands only write a reviewed plan file. Writes go through `apply plan.json --recovery backup.zip [--snapshot current.json]` with the shared token, a recovery check, live-context and stale-state checks and one editor confirmation per plan. Nothing saves, syncs, reopens, retries, replays or rolls back automatically. Commands with `--out` write a new file.

| Command | Purpose |
|---|---|
| `board-inventory [--out F]` | List the current project, boards, PCBs, schematics and open tabs. Each section reports its own state. |
| `pcb-read --pcb UUID [--dump] [--netlist] [--format EasyEDA] [--timeout 60] [--ready-timeout 30] [--out F]` | Open one PCB of the current project, read it and restore the prior tab. Choose `--dump` and/or `--netlist`. `--timeout` bounds the netlist (1 to 600 s), `--ready-timeout` the document readiness (up to 60 s). |
| `pcb-netlist [--pcb UUID] [--timeout 60] [--format EasyEDA] [--schematic-netlist F] [--dump F] [--out F]` | Bounded PCB netlist read. The state is `complete`, `empty`, `timeout`, `transport_timeout`, `invalid` or `error`. With a schematic netlist or dump it adds `sync`. The native netlist is compared first. The labelled component and pad fallback reports differences or `unknown`, never synchronized. |
| `schematic-pins REF` (changed) | Pin nets with a tri-state `nc` and `ncFlagId` per pin and a `coverage` note (`nets`, `nc`). Partial NC coverage names the unreadable pins. |
| `schematic-text-replace PAGE TEXT_ID (--expect S \| --expect-file F) (--new S \| --new-file F) [--out F]` | Preview replacing one Text primitive whose current content equals the expected text exactly. Text files are read as UTF-8 and not stripped. |
| `schematic-nc-wire REF PIN --flag-id ID --line X1 Y1 X2 Y2 ... [--net NET] [--out F]` | Preview removing one No Connect flag and wiring the pin. The line starts at the pin. |
| `schematic-wire-split WIRE_ID --spec split.json [--out F]` | Preview splitting one grouped wire and rerouting a branch. |
| `schematic-replace REF LIBRARY_UUID DEVICE_UUID [--symbol keep] [--footprint keep\|adopt] [--pin-map F] [--pcb-dump F] [--out F]` | Preview a device replacement as a guarded attribute and footprint plan. |
| `footprint-inspect (REF \| --footprint UUID) [--library project\|LIB_UUID] [--no-source] [--out F]` | Resolve the bound footprint in the project library first, then the supplier library. Reports pad geometry and layer coverage in mil. A failed project lookup is unresolved, never missing. |
| `footprint-clone-preview edits.json [--snapshot S] [--out F]` | Preview a project-local footprint clone. Read-only. |
| `footprint-bind spec.json [--out F]` | Preview a guarded footprint-only binding change. |
| `footprint-bind-verify BEFORE AFTER PLAN [--pcb-before D] [--pcb-after D] [--sources-before F] [--sources-after F]` | Verify a binding change offline from snapshots. |
| `recovery-check ZIP --page PAGE [--snapshot S] [--certified BEFORE.json]` | Compare a recovery ZIP with the affected page and report other pages. A page match is a local identity match, never a verified project restore. |

Existing commands changed in place:

- `doctor --expect-project UUID` stops unless the live editor context is that project. The project check uses the live context only. The `/status` hello is connect-time data, labelled with its source and age.
- `apply --snapshot current.json` adds a recovery freshness check against the current snapshot.
- `drc`, `inspect-drc`, `repair-plan` and `snapshot` add `copper` and `overall`. Raw `outcome` and exit codes are unchanged.
- `project-diff BEFORE AFTER [--before-netlist F --after-netlist F]` adds `componentChanges`, `netChanges`, `coverage` and `netlist`. See [PROJECTS.md](PROJECTS.md).
- `schematic-erc [--snapshot S] [--supplier-listings F] [--live-supplier]` adds `counts` and `supplierWarnings`. Every cause is labelled inferred. Findings are never removed or suppressed.

### rc.6 limits

- EasyEDA Pro 4.1.128 has no API to swap the device reference of a placed part. `schematic-replace` therefore plans attribute and footprint changes only.
- The footprint and symbol switch options of `sch_PrimitiveComponent.modify` are marked EDA v5. On 4.1 they apply only to the same device and may be no-ops. Readback detects a no-op.
- A No Connect flag is identified by the pin primitive ID. `nc` may be `"unknown"`, and unknown coverage keeps diffs and verification incomplete.
- Save or sync prompt detection during `pcb-read` is a heuristic based on readiness and focus. A stop reports `not_ready_or_prompt`.
- `pcb-read` changes editor focus while it runs and may leave the PCB tab open. It restores the prior tab when it can.
- Raw `call pcb_Net.getNetlist` is unbounded and can hang. Use `pcb-netlist` or `pcb-read --netlist`.
- `drc` `outcome: clean` is the native DRC verdict. `overall` is the verification verdict and stays `incomplete` while teardrop coverage is unknown. Manual teardrop inspection remains pending by design.
- The hello shown by `status` is connect-time. Reconnect the extension after switching projects and confirm with `doctor --expect-project`.
- Footprint clone creation stays a native editor action. The bridge previews the clone and guards only the binding change.
- Unconfirmed field mappings are reported as `unknown`, never as zero or equal: the footprint pad corner radius unit, `specialPad` per-layer shapes, the 3D model location, the spelling of a non-default `TrackPhysics` net rule and the mapping from recovery ZIP records to snapshot primitive IDs.

## Diagnose a PCB

Prefix commands with `python eda_client.py`.

| Command | Result |
|---|---|
| `dump --out board.json` | Raw dump and normalized model with per-section coverage. Only complete reads can establish zero. |
| `drc --json` | Strict verbose DRC leaves with original object pairs, category paths, units, positions and rule data. Exit 0 means clean, 1 means violations and 2 means incomplete. `outcome` is the native DRC verdict. `overall` is the copper verification verdict and stays `incomplete` while teardrop coverage is unknown. |
| `inspect-drc --id ID [--net NET] [--backup backup.zip]` | Live object and selection evidence for both sides. A net query follows cursors and lists Region candidates with a classification and its evidence. Also reports `copper` and `overall`. |
| `repair-plan --dry-run --id ID [--net NET] [--backup backup.zip]` | Read-only guidance on unresolved evidence, affected pours and parent pads. This report cannot execute a deletion. |
| `snapshot --out before.json` | Capture geometry, bounded netlist, current rule configuration and strict DRC. `netlistState` distinguishes complete, empty, timeout, transport timeout, invalid and error. Also reports `copper` and `overall`. An incomplete snapshot is still saved for diagnosis and exits 2. |
| `verify --before before.json [--plan plan.json]` | Compare a fresh snapshot with the same project and PCB. Report changed IDs, added, resolved and persistent DRC issues and small via drift. With a plan, check actual retags and dependent fills against the reviewed scope. Netlist changes still need review. |
| `api pcb_PrimitivePour` or `api pcb_PrimitivePour.get --id ID` | Inspect runtime methods. Only catalogued reads are available to `call` and `invoke`. |

For Python wrappers, import `eda_client` and use `build_parser()`, `get_model()` or `rpc("call", path="pcb_Primitive.findPrimitives", args=[{"net": "GND"}])`. See [the API index](api_docs/INDEX.md) for the local type reference. Test capabilities in the installed editor.

### Evidence limits

A missing legacy section is unknown. A failed read is an error. Truncated or damaged collections are partial. The current extension cannot establish complete teardrop coverage, so full verification remains incomplete even if strict DRC is clean. A generic Region alone cannot establish teardrop identity. Never apply a scale factor to DRC positions until checked against known geometry for that API and version.

Use `get_model(True, project, pcb_uuid)` to read a historical backup. Multi-board files require a unique PCB UUID. Paths, references and timestamps can help explain stale geometry. A missing historical track alone cannot justify an edit. The stale net report is advisory. Shorts and floating islands require investigation.

If an ID is unresolved, check the active document and selection again. With separate authorization, save and reopen a disposable copy, wait for readiness and query again. Reopening once made two previously hidden objects selectable. It does not establish a general fix. Never broaden selection, weaken rules, suppress a finding or insert a keepout to hide stale copper. Native deletion requires separate review and exact selection readback. Rebuild only affected pours and verify again after a separately authorized save and reopen.

## Review and apply a plan

Writes are disabled unless the client and server share a private FC_BRIDGE_TOKEN. For a local PowerShell session, set `$env:FC_BRIDGE_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"` before launching both processes from that environment. Keep the token out of command arguments and logs.

1. Preserve a recent recoverable EasyEDA project backup ZIP containing the target PCB or schematic page. Protect other unsaved work. The client checks the document UUID and hashes the ZIP. It cannot prove the backup contains the latest unsaved changes.
2. For PCB changes, generate a plan with `retag OLD NEW --out plan.json` or `repour --ids ID1 ID2 --out plan.json`. Retag covers matching lines, arcs, vias and pours. It rebuilds retagged pours. List any additional affected pours with `--rebuild ID1 ID2`. Repour accepts `--net` and `--layer`. Without filters it lists every pour for review. An explicit empty ID list is rejected.
3. For PCB edits, add `--selected` to require exact selection equality. Review the saved file, including the project, PCB, evidence, before states and every operation. Use new file names for each plan.
4. Run `apply plan.json --recovery backup.zip`. The editor asks once for the listed operations. Cancel if anything differs. Each operation checks live context, lock, expected state and any required selection. Saving, reopening, rule changes and deletion are outside this command.
5. On a partial failure, inspect completed, uncertain and unattempted steps. If the connection drops, the entire outstanding result may be unknown. Read back before planning recovery. Never retry a timed-out write automatically. Run strict DRC and compare snapshots. Verify pad connectivity and rules independently if data is incomplete.

### Migration and release checks

Older extensions can still supply supported reads. Older clients may still display false zeros and cannot issue unguarded writes through the updated server or extension. Replace old `--yes`, `--apply`, direct `set_net` and `apply_set_net` workflows with dry runs and reviewed plans.

Run `python -B -m unittest discover -s tests` and `node --test tests/extension.test.js`. Node is only needed for simulated editor tests. Run `python build_eext.py` after updating both extension version strings. Preserve the existing UUID. Verify archive contents and fresh import on a disposable board before release. Check tab switches, reconnects, changed selections, recovery, fill readback, net connectivity and strict DRC after reopening. Keep private captures out of source control.
