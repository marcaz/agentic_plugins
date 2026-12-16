# Upstream: GemCAD (CAD and Simulation)

This folder is a copy of Google DeepMind's **CAD and Simulation** plugin ("GemCAD") **v0.6.10**, taken from a local
Antigravity / Gemini install (`%USERPROFILE%\.gemini\config\plugins\cad`) on 2026-12-16.

**Licence.** GemCAD is proprietary. Google distributes it under the Google Antigravity Terms of Service through the
Antigravity Marketplace; see [TOOL_LICENSES.md](TOOL_LICENSES.md) and [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).
It is **not** covered by this repository's MIT licence. It is kept here for the owner's own use in a private
repository. Do not publish this folder or make the repository public with it inside.

## What we changed

| File | Change |
|---|---|
| `.claude-plugin/plugin.json` | New: Claude Code manifest. Registers the `gemcad` MCP server (see below). |
| `antigravity-plugin.json` | The original `plugin.json`, renamed so it can't be mistaken for the Claude manifest. Kept for diffs. |
| `mcp_config.json` | Unchanged and unused by Claude Code. Kept for diffs. |
| `skills/gemcad-session-rules/SKILL.md` | New: `rules/AGENTS.md` (always-on in Antigravity) as a skill that loads only when GemCAD tools are used, with the Antigravity-only lines reworded and a routing note for this repository's KiCad, Altium, EasyEDA and BOM plugins. `rules/AGENTS.md` itself is unchanged. |
| `skills/cad-ecad`, `skills/gemcad-opensource`, `skills/gemcad-cots` `SKILL.md` | One routing note added under the title. |
| `__pycache__`, `*.pyc` | Not copied (see `.gitignore`). |

### MCP server settings

```text
node ${CLAUDE_PLUGIN_ROOT}/bin/launch_mcp.mjs --external --data_dir=${CLAUDE_PLUGIN_DATA}
GEMCAD_DATA_DIR      = ${CLAUDE_PLUGIN_DATA}                          sessions, model DB, venv, caches
GEMCAD_CONFIG_PATH   = ${CLAUDE_PLUGIN_DATA}/gemcad.json              instead of ~/.gemini/config/gemcad.json
GEMCAD_PLUGINS_DIR   = ${CLAUDE_PLUGIN_DATA}/no-antigravity-plugins   an empty location, so recommended_skill_paths
                                                                      resolve to this plugin's skills/ and not to
                                                                      an Antigravity install in ~/.gemini
ANTIGRAVITY_BUNDLED_PYTHON = auto
```

`${CLAUDE_PLUGIN_DATA}` is `~/.claude/plugins/data/gemcad-agentic-plugins/` and survives plugin updates.

## Known limits

- **Runtimes:** you need Node on PATH and Python 3.10–3.13. The launcher finds Python itself. Open-source CAD packages
  go into a venv in the data folder, and only when you agree to install them.
- **Leftover `~/.gemini` reads:** a few code paths still mention `~/.gemini/config/mcp_config.json`. Error messages
  can talk about Antigravity or Gemini.
- **3D viewer:** it is an MCP App (`ui://gemcad/viewer_inline.html`), so it may render only in Claude Desktop. In a
  terminal session, open the exported file instead.
- **Timeouts:** Antigravity gives this server a 3600 s timeout. For long solves in Claude Code, raise
  `MCP_TOOL_TIMEOUT` (milliseconds).
- **Daemons:** commercial-suite adapters can start Windows daemons and SSH links. Check that they stop when you close
  Claude.

## Refresh from a newer Antigravity install

```powershell
robocopy "$env:USERPROFILE\.gemini\config\plugins\cad" gemcad /E /XD __pycache__ node_modules .venv venv .pytest_cache /XF *.pyc *.pyo *.log .env
```

Then:

1. Rename the new `plugin.json` to `antigravity-plugin.json`. Compare it and `mcp_config.json` with the previous
   versions for changes to the launch command or environment.
2. Regenerate `skills/gemcad-session-rules/SKILL.md` from the new `rules/AGENTS.md`, and add the routing notes again.
3. Set the new version in `.claude-plugin/plugin.json` and in the root `.claude-plugin/marketplace.json`.
4. Check that `git grep -nE 'C:[\\/]Users[\\/][a-z]+[\\/]'` finds only generic example paths, and that the MCP
   server starts: `claude plugin validate gemcad`, then `/mcp` after `/reload-plugins`.
