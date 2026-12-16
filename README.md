# Agentic Plugins

A Claude Code & Claude Desktop plugin marketplace repository hosting autonomous multi-agent engineering plugins.

## Available Plugins

| Plugin | Version | Path | Description |
| :--- | :--- | :--- | :--- |
| **`teamwork`** | `1.0.0` | [`./teamwork`](./teamwork) | Autonomous multi-agent engineering team: Sentinel lifecycle, task interview, spec mining & review, parallel scoped implementers, Gate 1 acceptance testing, Gate 2 sharded reviewer & challenger audits, and mandatory Victory Audit. |
| **`eda-bridge`** | `0.1.0` | [`./eda-bridge`](./eda-bridge) | Live link to the EasyEDA Pro editor: read and edit PCB tracks, vias, arcs and pours from the command line, offline backup reader, stale-copper-net detection, and a local EasyEDA Pro extension API reference. Needs the bundled EasyEDA extension imported once. |
| **`kicad-layout`** | `0.2.0` | [`./kicad-layout`](./kicad-layout) | Lay out and autoroute a KiCad 10 board section by section with KiCadRoutingTools, reusing a tested reference board, with a live layer monitor, replay and MP4 export. Bundles the `kicad_layout_kit` scripts. |
| **`easyeda-cli`** | `0.1.0` | [`./easyeda-cli`](./easyeda-cli) | Design PCBs in EasyEDA Pro through its built-in CLI: project, modular schematic, PCB layout, DRC to zero, manufacturing files with a build report, JLCPCB order URL (you review and pay). Registers the `easyeda-pro --mcp stdio` server too. Needs the EasyEDA Pro desktop client 4.1.128+ and Node 18+. |
| **`bomprice`** | `0.1.0` | [`./electronics_BOM_tool`](./electronics_BOM_tool/README.md) | Component prices, stock, lead times and lifecycle from DigiKey and Mouser (Nexar/Octopart on request) for part numbers or an Altium BOM, with price history. Asks for your API keys at install and keeps them in Claude Code's credential store. Needs `uv`. |
| **`kicad-pilot`** | `0.1.0` | [`./kicad-pilot-plugin`](./kicad-pilot-plugin/README.md) | Registers the kicad-pilot live KiCad MCP server and the kicad-toolkit repair MCP server from your local checkout. Run `kicad-pilot/install.ps1` first. |

### Bundled tools

| Tool | Path | Description |
| :--- | :--- | :--- |
| **`kicad-pilot`** | [`./kicad-pilot`](./kicad-pilot) | KiCad 9/10 MCP server (about 87 tools: inspect, audit, place, route, DRC/ERC, JLCPCB export) that edits the open board live over KiCad IPC. Third-party ([Ssbullock/kicad-pilot](https://github.com/Ssbullock/kicad-pilot)), vendored as a git subtree. Install and update steps: [`kicad-pilot/UPSTREAM.md`](./kicad-pilot/UPSTREAM.md). Registered in Claude by the `kicad-pilot` plugin. |

---

## Installation

> **Note:** Claude Code (CLI) and Claude Desktop (Code / Cowork tabs) share the same user plugin store (`~/.claude/plugins/`). Installing `teamwork@agentic-plugins` in either one makes it available in both.

### 1. Claude Code (CLI)

Inside any Claude Code session, add this repository as a marketplace and install `teamwork` globally (user scope):

```text
/plugin marketplace add marcaz/agentic_plugins
/plugin install teamwork@agentic-plugins
```

Or from your shell (CLI):
```bash
claude plugin marketplace add marcaz/agentic_plugins
claude plugin install teamwork@agentic-plugins
```

**Optional scopes & commands:**
- **Project-only install:** `/plugin install teamwork@agentic-plugins --scope project`
- **Pull latest updates:** `/plugin marketplace update agentic-plugins`
- **Hot-reload after local edits:** `/reload-plugins`
- **Local dev test without installing:**
  ```bash
  claude --plugin-dir ./teamwork
  ```

---

### 2. Claude Desktop (Code & Cowork Tabs)

#### Option A — Using the **Code** tab in Claude Desktop
1. Open **Claude Desktop** and switch to the **Code** tab.
2. Run:
   ```text
   /plugin marketplace add marcaz/agentic_plugins
   /plugin install teamwork@agentic-plugins
   ```
3. Run `/reload-plugins` (or restart the session) to activate `/teamwork:teamwork` and `/teamwork:teamwork-status`.

#### Option B — Using the **Customize / Plugins** UI (Cowork & Desktop)
1. Open **Claude Desktop** → **Customize** (or **Plugins** / **Browse plugins**).
2. Click **Add marketplace** (or **Add from GitHub**) and enter:
   - Repository: `marcaz/agentic_plugins`
   - Or direct manifest URL: `https://raw.githubusercontent.com/marcaz/agentic_plugins/main/.claude-plugin/marketplace.json`
3. Find **teamwork** under the **agentic-plugins** marketplace and click **Install**.

*(If you already installed it via Claude Code CLI on the same machine, Claude Desktop automatically picks it up from `~/.claude/plugins/`.)*

---

## Quick Usage

For an existing routed board on Windows, start with the [KiCad repair toolkit](kicad-toolkit/README.md).
The [Pilot assessment](kicad-pilot/AUDIT.md) covers the bundled MCP tools and upstream compatibility.

Start a full multi-agent Teamwork run (includes Phase 0 requirements interview):
```text
/teamwork:teamwork <describe your task or reference a spec/playbook>
```

Skip the Phase 0 interview when you already have a complete prompt:
```text
/teamwork:teamwork [skip-interview] <your complete task prompt>
```

Check live run status at any time:
```text
/teamwork:teamwork-status
```

See [`teamwork/README.md`](./teamwork/README.md) for full architecture details, agent roles, and state file conventions.

### eda-bridge

```text
/plugin install eda-bridge@agentic-plugins
```

Then import `eda-bridge/fc_eda_bridge.eext` into EasyEDA Pro once (Advanced → Extension Manager → Import), turn on **External interaction** for it, and ask Claude to work on the open board; the `easyeda-bridge` skill starts the local server and uses the CLI. See [`eda-bridge/README.md`](./eda-bridge/README.md).

### bomprice

```text
/plugin install bomprice@agentic-plugins
```

Claude Code asks for your DigiKey, Mouser and optional Nexar keys when you install it. See [`electronics_BOM_tool/README.md`](./electronics_BOM_tool/README.md).

### kicad-pilot

Run `kicad-pilot\install.ps1` in your clone first, then:

```text
/plugin install kicad-pilot@agentic-plugins
```

Enter your clone's folder when asked. See [`kicad-pilot-plugin/README.md`](./kicad-pilot-plugin/README.md).

### kicad-layout

```text
/plugin install kicad-layout@agentic-plugins
```

Then ask Claude to lay out or autoroute a KiCad board. Needs KiCad 10 and KiCadRoutingTools `v0.22.1`; `kicad-layout/kit/setup_cloud.sh` sets both up on Ubuntu. See [`kicad-layout/README.md`](./kicad-layout/README.md).

### easyeda-cli

```text
/plugin install easyeda-cli@agentic-plugins
```

Then start EasyEDA Pro (logged in) and ask Claude for a new board, or run `/easyeda-cli:new-board <description>`. Needs Node 18+ on PATH. See [`easyeda-cli/README.md`](./easyeda-cli/README.md).

### kicad-pilot (MCP server)

```powershell
.\kicad-pilot\install.ps1
claude mcp add kicad-pilot --scope user -- E:/VTProjects/agentic_plugins/kicad-pilot/.venv/Scripts/python.exe E:/VTProjects/agentic_plugins/kicad-pilot/mcp_server.py
```

Enable the KiCad API in KiCad (Preferences → Plugins). See [`kicad-pilot/UPSTREAM.md`](./kicad-pilot/UPSTREAM.md).
