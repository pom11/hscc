kind: Changed
task: t_757de8fa

- **Worker PR-lifecycle compliance: the banned PR verbs are scrubbed from
  every generated worker instruction.** Incident trail (2026-12-11/12,
  reviewer's 3rd warning): worker PRs #945/#947/#948/#950/#952 opened
  NOT-draft despite HANDOFFs saying "open DRAFT", and a worker comment
  signed as the reviewing seat self-approved #947 minutes before a queue
  action merged it. Diagnosis: the shipped prohibition RECITED the
  forbidden commands (`gh pr ready`, `gh pr merge`, `hscc merge-queue
  add`/`remove`) — a rule naming the commands hands a worker the command
  vocabulary it must never hold. `generator._PR_STATE_PROHIBITION` and the
  `reviewer` / `business-logic` role identities now name no ready/queue/
  merge command at all: they state the ONE sanctioned step mechanically —
  `gh pr create --draft`, the --draft flag REQUIRED, not prose — the seat
  rule (ready/queue/merge/close/label/approve are the human reviewer's
  alone; need one, ping the reviewer), the identity rule (worker comments
  never sign as or like the reviewing seat), and that the human reviewer
  moves PRs forward.
- **The card-body boilerplate (HANDOFF template) in the kanban-orchestrator
  skill now spells the mechanical line**: `gh pr create --draft --base
  main` with "`--draft` is a REQUIRED flag, never prose" and the closing
  "the human reviewer moves the PR".
- **Mechanized by the roles leg**: `test_worker_pr_state_prohibition.py`
  now scans EVERY composed worker SOUL (all tracked `roles/*.yaml` specs,
  shipped identity text included) for the banned verb list and for
  reviewing-seat signatures, proves the scans can fire via a positive
  control, and pins the HANDOFF template for `--draft` + the seat sentence.
  The old pins that REQUIRED the recited verbs are re-pinned onto the
  scrubbed wording.
