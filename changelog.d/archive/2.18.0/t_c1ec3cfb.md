kind: Security
task: t_c1ec3cfb

- **The merge queue never merges a DRAFT — and the merge step now proves
  it with its own read.** Every readiness gate has always honoured
  `isDraft`, but the readiness read that authorises a merge can be minutes
  old by merge time (the whole CI-pending wait runs between it and the
  `gh pr merge` call), and a PR converted back to draft inside that window
  used to land anyway. `_merge_draft_guard` now makes its own
  `pr_view_settled` read immediately before the merge: a draft answer
  refuses the merge, releases the entry to the wait list with the
  `draft` waiting reason, and logs why; an unreadable answer HOLDS the
  in-flight claim instead of merging on faith (fail-closed — the only
  safe default for a merge authority). The module docstring states the
  invariant that was verified by audit: `gh pr ready` — the command that
  UN-drafts a PR — is not and must never be a verb the queue runs.
