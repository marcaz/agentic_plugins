# Active Workers & Ownership (PEERS.md)

- **Teamwork State Folder**: `<STATE_DIR>/orchestrator_1`
- **Branch**: `<BRANCH_NAME>`
- **Last Updated (UTC)**: `<TIMESTAMP_UTC>`

| Role | Agent Type | Isolation | Owned Scope / Files | Status | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Baseline Tester | `teamwork-test-writer` | shared (read-only + `BASELINE.md`) | `BASELINE.md` | pending | Captures clean baseline |
| Spec Miner | `teamwork-spec-miner` | shared (read-only + `SPEC.md`) | `SPEC.md` | pending | Drafts technical spec |
| Spec Reviewer | `teamwork-spec-reviewer` | read-only | Audits `SPEC.md` | pending | Verifies spec vs `ORIGINAL_REQUEST.md` |
| Slice A Implementer | `teamwork-implementer` | disjoint / worktree | `<exact paths>` | pending | — |
| Gate 1 Acceptance Tester | `teamwork-test-writer` | shared | `<test paths>`, `GATE_RESULT.md` | pending | Full verification suite |
| Gate 2 Reviewer Shard 1 | `teamwork-reviewer` | read-only | `<module scope>` | pending | Static & spec compliance audit |
| Gate 2 Challenger Shard 1 | `teamwork-challenger` | read-only / tmp | `<probe scope>` | pending | Empirical adversarial probes |
