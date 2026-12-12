kind: Changed
task: t_757de8fa

- **Worker PR-lifecycle compliance: worker-facing instructions no longer
  carry PR-state verbs at all.** Preventive hardening, no incident claim —
  the scrub IS the deliverable. A rule that RECITES the forbidden commands
  hands a worker the command vocabulary it must never hold, so
  `generator._PR_STATE_PROHIBITION` and the `reviewer` / `business-logic`
  role identities name no ready/queue/merge command anywhere. They state
  the ONE sanctioned step mechanically — `gh pr create --draft`, the
  --draft flag REQUIRED, not prose — the seat rule (ready/queue/merge/
  close/label/approve are the human reviewer's alone; need one, ping the
  reviewer), the identity rule (worker comments never sign as or like the
  reviewing seat), and that the human reviewer moves PRs forward.
- **Ban scope: the forbidden PR move is CHANGING A PR'S BASE BRANCH, never
  a rebase.** Rebasing your own card branch onto origin/main when a resolve
  card asks for it is ordinary card work and stays allowed — the block now
  says so out loud, and a pinned scan proves the forbidden enumeration
  catches base-branch changes and nothing rebase-shaped.
- **The card-body boilerplate (HANDOFF template) in the kanban-orchestrator
  skill now spells the mechanical line**: `gh pr create --draft --base
  main` with "`--draft` is a REQUIRED flag, never prose" and the closing
  "the human reviewer moves the PR".
- **Mechanized by the roles leg**: `test_worker_pr_state_prohibition.py`
  scans EVERY composed worker SOUL (all tracked `roles/*.yaml` specs,
  shipped identity text included) for the banned verb list and for
  reviewing-seat signatures, proves the scans can fire via a positive
  control, pins the HANDOFF template for `--draft` + the seat sentence,
  and pins the ban's rebase/base-branch scope.
  `test_generator.py` pins the reviewer identity as one folded paragraph.
  The old pins that REQUIRED the recited verbs are re-pinned onto the
  scrubbed wording.
