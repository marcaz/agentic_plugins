# BRIEFING — <TIMESTAMP_UTC>

## Mission
<One-sentence summary of the approved task>

## Identity
- **Archetype**: sentinel
- **Run ID**: <RUN_ID>
- **Working directory**: <WORKDIR>
- **State folder**: <STATE_DIR>/sentinel

## Key Constraints
- No technical decisions — relay, coordinate, and enforce verification only
- Completion verification (Victory Audit) is MANDATORY before reporting completion
- Integrity mode: <development | strict>
- <Additional user constraints verbatim from ORIGINAL_REQUEST.md>

## Active Orchestrator
- **Orchestrator iteration**: 1
- **Orchestrator state folder**: <STATE_DIR>/orchestrator_1
- **Status**: <not started | in progress | waiting | completed | wrapped up>

## User Context
- **Last user request**: <summary>
- **Pending clarifications**: <none | details>
- **Delivered results**: <none | summary>

## Project Status
- **Phase**: <interview | baseline | spec | implementation | gate-1 | gate-2 | fix-loop | victory-audit | completed | wrapped-up>

## Victory Audit Status
- **Auditor**: <N/A | teamwork-victory-auditor>
- **Triggered**: <no | yes>
- **Verdict**: <N/A | PASS | FAIL>
- **Retry count**: 0

## Artifact Index
- `<STATE_DIR>/ORIGINAL_REQUEST.md` — Verbatim approved task prompt
- `<STATE_DIR>/interviewer/prompt_draft.md` — Interview prompt draft
- `<STATE_DIR>/orchestrator_1/BASELINE.md` — Clean baseline verification
- `<STATE_DIR>/orchestrator_1/SPEC.md` — Technical specification
- `<STATE_DIR>/orchestrator_1/PEERS.md` — Active workers & file ownership
- `<STATE_DIR>/orchestrator_1/GATE_RESULT.md` — Gate 1 verification evidence
- `<STATE_DIR>/sentinel/handoff.md` — Terminal wrap-up / handoff report (if stopped early)
