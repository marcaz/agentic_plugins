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
4. Run `/reload-plugins` or restart, then check `/mcp`. Both servers should show as connected.

If you earlier registered either server with `claude mcp add`, remove that entry so it isn't loaded twice:

```powershell
claude mcp remove kicad-pilot --scope user
```

To change the folder later: `claude plugin configure kicad-pilot@agentic-plugins`.
