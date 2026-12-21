# AUDIT — project new/remove/purge + orch profile rendering

Card: t_6bd1b1b1 (HSCC-AUDIT-2026-12 child). READ-ONLY audit — no fixes in this card.
Base: origin/main `59fc351808`. Family refs audited around: PRs #1009 (W2-1 ordering),
#1012 (CLOSED unmerged), #1014 (W2-4 checklist/grace), #1019 (purge e2e wakeability),
#1020 (ROADMAP commit), #1022 (typed partial success), #1027 (project-skill fan).

Findings format: `file:line` | business-logic statement (what SHOULD happen) |
concrete repro or failing test | severity | CONFIRMED/UNVERIFIED.
No finding claims critical without a REPRODUCED failure shown below.

## Method (what was read / run)

- Read: `hscc-project/` verb dispatch + create/remove/purge paths;
  `hscc-roles` orch profile rendering/writers; `hscc_daemon/orch_waker*`
  first-run grace + checklist consumption (PR 1014 surface).
- Run: offline pytest legs from this worktree under a sealed HOME +
  HSCC_STATE_DIR temp (per SAFETY DIRECTIVE 12:5x); every repro lives under
  this worktree's tests/ tree, subprocess spawn surfaces stubbed and asserted.

## Findings

(append as verified)
