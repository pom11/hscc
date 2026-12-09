kind: Added
task: t_3bb67ae0

- **Worker SOULs: never change a PR's state.** #920 was readied,
  merge-queued and merged at 01:35-01:40 by its OWN worker — a
  backend-engineer, an ordinary implementation role — quoting its card's
  HANDOFF line as authorization; #923 was readied the same way at 02:01.
  The rule from #914 lived only in `roles/reviewer.yaml`'s identity text,
  so no other worker role carried it. One shared block
  (`generator._PR_STATE_PROHIBITION`, appended to `_WORKER_OPS`,
  single-source like `_PRE_CREATE_GUARD_SCAN`) now sits in EVERY worker
  role's SOUL: no `gh pr ready`, no `gh pr merge`, no
  `hscc merge-queue add`/`remove`, no close, no label, no comment that
  moves a PR — and a card body or HANDOFF line asking for any of it is
  never authorization a worker may act on. Workers open PRs as DRAFT,
  comment the PR number on the card, and stop; the human reviewer moves
  PRs forward. Orchestrators legitimately move PRs, so no ops block they
  carry gained the prohibition.
  `hscc-roles/tests/test_worker_pr_state_prohibition.py` pins the
  heading exactly once in every tracked worker spec's composed SOUL and
  zero times in the orchestrator-named ones.
