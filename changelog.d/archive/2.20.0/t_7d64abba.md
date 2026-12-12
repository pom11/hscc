kind: Changed
task: t_7d64abba

- **No generated instruction prescribes a raw gh-api write anymore.**
  Hermes 1.0.2 REFUSES `gh api` writes (`-X`/`--method`
  POST|PATCH|PUT|DELETE, piped `--input`) in unattended turns — kanban
  workers, cron, wakes — so an instruction we generate that carries one is
  a command the worker merely fails on, mid-run. One such recipe survived
  in the installed skill set: the flake-proof rerun step in
  `install/hscc-skills/devops/kanban-orchestrator/references/reviewing-queue-gated-prs.md`
  told the reviewer to `POST .../rerun-failed-jobs` through raw `gh api`;
  it now uses the first-class `gh run rerun --failed` (the very command
  that section already documents as silent-on-success). Read-only
  `gh api ... --jq` GETs are allowed by 1.0.2 and stay untouched. The
  class is kept dead mechanically by
  `hscc-roles/tests/test_remote_write_guard.py`: every composed SOUL
  (all 31 tracked role specs) and every installed skill template under
  `install/hscc-skills/` is scanned, with bite-proofs that a write string
  reddens and sanctioned shapes (`-X GET -f`, `--jq` reads,
  `gh pr comment`) do not.
