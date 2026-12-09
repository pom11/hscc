kind: Added
task: t_ffe4edc1

- **Worker PR flow: guard-scan the PR title and body BEFORE `gh pr create`.**
  The CI guard only checks a PR's title/body after the PR exists, and GitHub
  keeps every revision of a public PR's edit history forever — an offender
  caught late is already public and unretractable. Every worker role's SOUL
  now carries one shared block (`generator._PRE_CREATE_GUARD_SCAN`, appended
  to `_WORKER_OPS`, single-source like the anti-churn rules): write title and
  body to temp files outside the repo, scan each with
  `scripts/ai_name_guard.py --message-file` and `scripts/address_guard.py
  --message-file` (address_guard has no bare-string mode, so both scans
  take files), delete the files, all scans exit 0 — and scan the body
  again after any later
  `gh pr edit`. `hscc-roles/tests/test_pr_pre_create_guard.py` pins the
  block's presence in every tracked worker spec's composed SOUL, its
  phrasing, and that the prescribed flags still exist on both guards.
