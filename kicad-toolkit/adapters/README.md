# KiCad Toolkit MCP

Generate configuration for the current checkout using the Python environment that
will host MCP and the live IPC worker. Run these commands from `kicad-toolkit`.
They print configuration without changing either client.

```powershell
& ../kicad-pilot/.venv/Scripts/python.exe -B adapters/config.py codex
& ../kicad-pilot/.venv/Scripts/python.exe -B adapters/config.py claude
```

To select the independent Pilot fork, run the generator with that fork's
`.venv/Scripts/python.exe`. Set `KICAD_PYTHON` beforehand for a custom engine location.

Add the [Codex TOML](mcp-codex.toml) to `~/.codex/config.toml`, or use the
[Claude Code JSON](mcp-claude-code.json) in a project-level `.mcp.json`.
Adjust the absolute paths for a different checkout or KiCad installation.
The examples launch the stdio server with Pilot's existing Python environment.
The server runs `toolkit.py` with KiCad 10's Python using JSON over subprocess
stdin and stdout.

Start with `doctor` to check both runtimes. Pass the saved PCB path as
`source` and supply trusted scope and budgets in `constraints`. Use the
exact net names returned by KiCad. Candidate tools accept `plans` as a list,
with one fingerprinted plan for `validate_candidate` and `apply_candidate`.
The MCP response carries the CLI's JSON in both structured data and text.
Failed subprocess operations, including rejected candidates, set the MCP
error flag and preserve any structured diagnostics.

Review an accepted fingerprinted plan before live application. After the user
authorizes the specific live action, pass the JSON boolean `confirm: true`
to `apply_candidate` or to `rollback_candidate` with its receipt. Both tools
require explicit confirmation on each call.

Run the stdio integration tests from `kicad-toolkit` with Pilot's SDK.

```powershell
& ../kicad-pilot/.venv/Scripts/python.exe -B -m unittest discover -s mcp_tests -v
```
