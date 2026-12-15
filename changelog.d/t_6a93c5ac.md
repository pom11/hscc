kind: Fixed
task: t_6a93c5ac

- **A capacity-killed `pytest-legs` leg read as a test failure.** Measured
  across the last 60 runs (2026-12-13→15): 5 `leg hscc_daemon` jobs ended
  `cancelled` at 15.0–16.2 min with ZERO steps and no runner name — the
  macOS pool reclaims a dead lease ~15 min after accepting the job —
  while all 31 passing daemon legs finished in 9.0–13.7 min, well inside
  the 30-min budget #923 introduced. The `legs` gate reported every one of
  them as "at least one selected leg is red or could not run", and the
  verdict cost two red-hand spawns (#1002, #1003 — the latter resolved
  no-defect). The aggregator now names a `cancelled`/`abandoned` matrix
  result `cancelled/timeout — a capacity kill, not a test failure`;
  `leg_verdict.sh` names a mid-leg kill too (exit 143 → `timeout`,
  137/130 → `cancelled`, distinct from the genuine-fail verdict). All
  branches stay fail-closed. `timeout-minutes` is deliberately UNCHANGED
  at 30 — these kills are not timeout expiries (an expiry fires at 30.0
  min with step progress; every kill here was at ~15 min with zero steps),
  and 30 min is already 2.2x the slowest measured pass.
---
kind: Verified
order: 1

- `.github/scripts/tests/test_leg_verdict.py`: 8 -> **11** cases — the
  t_6a93c5ac gate pins a synthetic timeout (143), cancelled (137) and
  genuine-fail input to three distinct verdicts, each fail-closed.
  `.github/scripts/tests/test_pytest_legs_workflow.py` gains the
  aggregator pin (naming branch present, genuine-red branch intact,
  three fail-closed `exit 1`s). CI-check trio
  (`test_leg_verdict.py`, `test_pytest_legs_workflow.py`,
  `test_sweep_verdict.py`): **44 passed**.
