# Agentic Plugins

A Claude Code & Claude Desktop plugin marketplace repository hosting autonomous multi-agent engineering plugins.

## Available Plugins

| Plugin | Version | Path | Description |
| :--- | :--- | :--- | :--- |
| **`teamwork`** | `1.0.0` | [`./teamwork`](./teamwork) | Autonomous multi-agent engineering team: Sentinel lifecycle, task interview, spec mining & review, parallel scoped implementers, Gate 1 acceptance testing, Gate 2 sharded reviewer & challenger audits, and mandatory Victory Audit. |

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
