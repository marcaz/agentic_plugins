# kicad-pilot (plugin)

Registers two MCP servers that run from your local Agentic Plugins checkout:

| Server | What |
|---|---|
| `kicad-pilot` | The vendored [kicad-pilot](../kicad-pilot) server: about 87 tools that edit the open KiCad 10 board live over IPC. |
| `kicad-toolkit` | The [kicad-toolkit](../kicad-toolkit) repair server: diagnose opens, plan and compare reroute candidates, validate, and apply a reviewed candidate live only after you confirm it. |

This plugin contains only the server registrations. The servers need kicad-pilot's `.venv` and the
`vendor/` router, which `install.ps1` builds and git does not track, so they can't run from the plugin
cache. The plugin points at your checkout instead.

## Install

1. Clone this repository and run `kicad-pilot\install.ps1` (see [kicad-pilot/UPSTREAM.md](../kicad-pilot/UPSTREAM.md)).
2. Install the plugin:

   ```text
   /plugin install kicad-pilot@agentic-plugins
   ```

3. When asked, enter the checkout folder (for example `E:\VTProjects\agentic_plugins`) and, if KiCad is
   not in the default location, the path to KiCad 10's `bin\python.exe`.
4. Run `/reload-plugins` or restart, then run `/kicad-pilot:check-setup`. It checks the folder, the
   kicad-pilot `.venv`, that the KiCad Python imports `pcbnew` 10.x, and that both servers start. Each failed
   line says what to fix. `/mcp` should then show both servers as connected.

Every new session also runs a quick check (file paths only, under a second). It shows a message only when a
setting is missing or wrong. To run the full check outside Claude:

```powershell
powershell -ExecutionPolicy Bypass -File kicad-pilot-plugin\scripts\check_setup.ps1 -CheckoutDir E:\VTProjects\agentic_plugins -KicadPython "C:\Program Files\KiCad\10.0\bin\python.exe" -Full
```

If you earlier registered either server with `claude mcp add`, remove that entry so it isn't loaded twice:

```powershell
claude mcp remove kicad-pilot --scope user
```

To change the folder later: `claude plugin configure kicad-pilot@agentic-plugins`.
