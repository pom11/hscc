kind: Fixed
task: t_bb29fc71

* CI: the `pytest-legs` leg matrix runs `max-parallel: 1`, one concurrent leg
  job at a time. Since the hscc_daemon split each run requests two macos
  runners simultaneously, and t_42c0bb91 measured 5 of 8 daemon-half attempts
  cancelled at 901 s with 0 steps (macos runner-acquisition starvation, no
  runner ever acquired) against ~20% per-run pre-split. Serialising costs
  ~7 min of wall time in the worst case and takes the macos kill exposure back
  to one request per run; `fail-fast: false` is unchanged, so every selected
  leg still reports its own verdict.
---
kind: Verified
task: t_bb29fc71

* The workflow parses and the rendered `leg` job reads
  `strategy: {fail-fast: False, max-parallel: 1, matrix: {include: ...}}`
  (PyYAML render, job order still `select, leg, alone-sweep, legs`).
* New pin `test_the_leg_matrix_serialises_at_one_parallel_job` bites on all
  three mutations — key dropped, value changed to 2, key moved out of the leg
  job slice — with the unmutated copy green; the full pin file is
  26/26 in `.github/scripts/tests/test_pytest_legs_workflow.py`.
