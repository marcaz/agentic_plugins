# Teamwork Plugin for Claude Code & Claude Desktop

An autonomous multi-agent engineering team plugin extracted and adapted from Antigravity's `/teamwork` multi-agent architecture.

Instead of a single agent juggling requirements, design, coding, testing, and self-review in one context window, **Teamwork** splits large or high-rigor projects across a disciplined pipeline of specialized subagents with durable state files, strict file-ownership isolation, dual verification gates, and a mandatory independent Victory Audit.

---

## Architecture

```text
User (/teamwork:teamwork <request>)
  └── Sentinel (skills/teamwork/SKILL.md)
        ├── Phase 0: teamwork-interviewer ──► prompt_draft.md ──► User Approval
        ├── Phase 1: ORIGINAL_REQUEST.md + sentinel/BRIEFING.md
        ├── Phase 2: teamwork-orchestrator
        │     ├── 1. Baseline       ──► teamwork-test-writer     ──► BASELINE.md
        │     ├── 2. Spec & Audit   ──► teamwork-spec-miner      ──► SPEC.md
        │     │                     └── teamwork-spec-reviewer   ──► APPROVED / CHANGES_REQUIRED
        │     ├── 3. Parallel Build ──► teamwork-implementer × N ──► PEERS.md (disjoint files)
        │     ├── 4. Gate 1         ──► teamwork-test-writer     ──► GATE_RESULT.md
        │     ├── 5. Gate 2 (Audit) ──► teamwork-reviewer × N    ──► GATE2_REVIEW_SHARD_*.md
        │     │                     └── teamwork-challenger × N  ──► GATE2_CHALLENGE_SHARD_*.md
        │     └── 6. Fix Loop       ──► implementer(s) + full Gate 1 re-run
        └── Phase 3: Mandatory Victory Audit
              └── teamwork-victory-auditor ──► PASS (complete) / FAIL (remediate)
```

---

## Plugin Structure

```text
teamwork/
├── .claude-plugin/
│   └── plugin.json                        # Claude Code / Desktop plugin manifest
├── skills/
│   ├── teamwork/SKILL.md                  # /teamwork:teamwork [skip-interview] <request>
│   └── teamwork-status/SKILL.md           # /teamwork:teamwork-status
├── agents/
│   ├── teamwork-interviewer.md            # Batched Q&A + prompt_draft.md
│   ├── teamwork-orchestrator.md           # Pipeline coordinator (never writes product code)
│   ├── teamwork-spec-miner.md             # Codebase-grounded SPEC.md author
│   ├── teamwork-spec-reviewer.md          # Read-only SPEC.md auditor
│   ├── teamwork-implementer.md            # Strictly scoped vertical-slice author
│   ├── teamwork-test-writer.md            # BASELINE.md & Gate 1 GATE_RESULT.md
│   ├── teamwork-reviewer.md               # Gate 2 read-only static & spec auditor
│   ├── teamwork-challenger.md             # Gate 2 empirical adversarial prober
│   └── teamwork-victory-auditor.md        # Independent final PASS/FAIL gate
├── templates/
│   ├── BRIEFING.md
│   ├── PEERS.md
│   ├── GATE_RESULT.md
│   └── HANDOFF.md
└── README.md
```

---

## Installation

### Claude Code (CLI)
```text
/plugin marketplace add marcaz/agentic_plugins
/plugin install teamwork@agentic-plugins
```
Or via terminal CLI:
```bash
claude plugin marketplace add marcaz/agentic_plugins
claude plugin install teamwork@agentic-plugins
```

To test locally without installing:
```bash
claude --plugin-dir /path/to/agentic_plugins/teamwork
```

### Claude Desktop (Code & Cowork Tabs)
- **Code tab:** Run `/plugin marketplace add marcaz/agentic_plugins` followed by `/plugin install teamwork@agentic-plugins`.
- **Customize / Plugins UI:** Add marketplace `marcaz/agentic_plugins` (or `https://raw.githubusercontent.com/marcaz/agentic_plugins/main/.claude-plugin/marketplace.json`), then install **teamwork**.
- **Shared store:** Installing once via Claude Code CLI on your PC automatically makes the plugin available in Claude Desktop under `~/.claude/plugins/`.

---

## Usage

### Start a Teamwork Run
```text
/teamwork:teamwork Implement Steps 7 through 10 from docs/KICKOFF_PLAYBOOK.md
```

### Skip the Phase 0 Requirements Interview
```text
/teamwork:teamwork [skip-interview] Implement Steps 7 through 10 from docs/KICKOFF_PLAYBOOK.md
```

### Check Live Run Status
```text
/teamwork:teamwork-status
```

### Durable Run State
Each run stores its artifacts under `.claude/teamwork/<run-id>/` in your project directory (add `.claude/teamwork/` to `.gitignore` so run state stays out of git commits).

### Optional: Agent Teams Mode
Works out of the box with Claude Code's native `Agent` tool (including `isolation: worktree` for parallel implementers). If `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` is enabled, the Sentinel and Orchestrator can also coordinate teammates via `TeamCreate` / `SendMessage` using the same role briefs and state artifacts.
