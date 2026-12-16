# Live repair and Pilot

The offline toolkit runs in KiCad's Python. Pilot and the IPC worker run in the separate Pilot Python environment. Keep the two interpreters and their dependencies separate.

## Local Pilot setup

The independent sibling checkout `../kicad-pilot-local` on `custom/repair` at `e7e5dde` is the reference for the Windows repair port. See `AUDIT.md` in that checkout for its audited tools, router dependencies and test coverage. The checkout already has its own lifecycle. Use its local branch for Pilot changes and leave the bundled Pilot installation and existing client registrations in place.

From `kicad-toolkit`, choose the local fork's environment for the IPC worker. Create it from the fork root with `install.ps1 -McpOnly` if needed. That mode installs requirements in the fork's `.venv` and skips the KiCad docked plugin installation. KiCadRoutingTools is optional for Pilot's own router and separate from the toolkit planners.

```powershell
$pilotRoot = (Resolve-Path '..\..\kicad-pilot-local').Path
$env:KICAD_PILOT_PYTHON = Join-Path $pilotRoot '.venv\Scripts\python.exe'
$env:KICAD_PYTHON = $engine
& $engine -B .\toolkit.py doctor
```

By default the toolkit looks for the bundled Pilot environment in `../kicad-pilot/.venv`. The `doctor` result shows which executable it selected and whether that environment can import `mcp` and `kipy`. This check does not connect to KiCad. For an optional live read-only Pilot audit, with the intended PCB open, run:

```powershell
& $env:KICAD_PILOT_PYTHON -B (Join-Path $pilotRoot 'audit_board.py') --compact
```

Pilot's independent MCP server entry point is `mcp_server.py` in the Pilot checkout. Its audit reads live IPC state and uses saved rules. The toolkit's `audit_board` reads the saved project and includes schematic parity.

## Toolkit MCP adapter

From the toolkit directory, print the [configuration for this checkout](../adapters/README.md) with the selected Pilot environment.

```powershell
& $env:KICAD_PILOT_PYTHON -B .\adapters\config.py codex
& $env:KICAD_PILOT_PYTHON -B .\adapters\config.py claude
```

The stdio adapter exposes the toolkit CLI operations as MCP tools. Configure a separate client entry named `kicad-toolkit` using the [Codex template](../adapters/mcp-codex.toml) or the [Claude Code template](../adapters/mcp-claude-code.json). In the entry, set `command` to the chosen Pilot venv Python, `args` to `["-B", "<absolute path to kicad-toolkit>/adapters/mcp_server.py"]`, and `KICAD_PYTHON` to the KiCad 10 Python executable. Set `KICAD_PILOT_PYTHON` to the same Pilot venv executable in the entry's environment so the CLI delegates live IPC to the intended checkout.

Use the adapter's `doctor` tool after connecting. Pass the saved absolute PCB path as `source`, the trusted scope as `constraints`, and a list of fingerprinted plans as `plans`. For `apply_candidate`, pass the accepted `plan` object including `review_hash` as the sole list entry, with the exact constraints used for review. The live tools require the JSON boolean `confirm: true` only after the user explicitly authorizes that operation. Check both the MCP error flag and the result status. Benchmark and review operations can take multiple KiCad DRC runs.

For local integration tests, use the Pilot interpreter named in the test configurations. [Adapter examples and tests](../adapters/README.md)

## Apply and roll back

Live operations require KiCad **10.x starting at 10.0.7**, the KiCad API enabled in PCB Editor preferences, and the same project open at the absolute source path. Start with a saved snapshot and stop editing during the operation. Keep a project backup and first rehearse the workflow on a disposable project.

1. Generate a single additive candidate for the original saved PCB. Live apply supports added straight track segments and optional through vias on the selected net, with at least one added segment. Use the offline workflow for edited or deleted copper, footprint moves, and multi-round results.
2. Run `validate_candidate` with the approved constraints and a separate output directory. Review the accepted result and exported copy, including geometry, connectivity and parity. Save the accepted result JSON as `$review` and check for a top-level `plan` object containing `review_hash`. A successful single-round `optimize_board` or `compare_candidates` can also produce this result. Raw `plan_repair` and `generate_candidates` proposals require review through one of these operations first. Keep the exact source, plan including both hashes, and constraints paired for authorization.
3. After explicit approval to apply that exact candidate to that editor session, pass the same constraints and review file. Check for `status: applied` and `verified: true`, and retain the returned receipt before making any further editor changes.

```powershell
& $engine -B .\toolkit.py apply_candidate $board --constraints $limits --plans $review --confirm
```

The worker checks the source fingerprint and live snapshot, stages and checks the plan on copies, then uses a KiCad IPC commit. It rechecks the serialized live result against the plan and attempts to remove the new items if post-checking fails. A successful apply changes the open editor. Review it before saving. Keep the receipt and backup until the change is accepted.

After explicit rollback authorization, use the receipt UUID for the same PCB:

```powershell
& $engine -B .\toolkit.py rollback_candidate $board --receipt $receipt --confirm
```

Wait for `status: rolled_back` and `verified: true`. The worker records the receipt under the toolkit's local `artifacts/live/` directory. A receipt contains the source path, created item IDs and snapshot hashes. Keep it local. Receipt-based rollback requires the exact post-apply snapshot and an unchanged set of removable items. Concurrent edits or a changed serialization can block removal. If verification or rollback fails, inspect the editor before doing anything else. Use KiCad Undo or recover from the backup as appropriate, then verify the board again. A receipt is not a full project backup.
