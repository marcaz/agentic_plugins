---
name: teamwork-status
description: >-
  Check the live status of the latest Teamwork run by inspecting its Sentinel
  BRIEFING.md, PEERS.md, GATE_RESULT.md, and handoff.md state artifacts.
disable-model-invocation: true
---

# Teamwork Status Check

Inspect the most recent run directory under `.claude/teamwork/` in the current working directory (read-only — do not modify any files):

1. Locate the latest run folder in `.claude/teamwork/` (if none exists, tell the user no Teamwork runs were found in this repository).
2. Read, if present:
   - `sentinel/BRIEFING.md`
   - `sentinel/handoff.md`
   - The latest `orchestrator_*/PEERS.md`
   - The latest `orchestrator_*/BASELINE.md`
   - The latest `orchestrator_*/GATE_RESULT.md`
3. Check `git status -s` and current branch (`git branch --show-current`).
4. Report a concise **3–5 bullet summary** covering:
   - **Run ID, Branch & Phase** (e.g., `implementation`, `gate-2`, `completed`, `wrapped-up`)
   - **Active / Completed Workers** (from `PEERS.md`)
   - **Verification Status** (latest test/lint/build counts from `BASELINE.md` or `GATE_RESULT.md`)
   - **Open Findings / Caveats** (any unresolved Gate 2 or Victory Audit items, or `handoff.md` summary)
   - **Next Step**
