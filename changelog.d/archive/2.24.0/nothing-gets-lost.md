kind: Added

* `hscc project gaps [name]` shows what was built and not finished, read from
  git and GitHub instead of the board: merged code in no release, a tag
  without a release page, old open PRs, settings no document names, a README
  behind the code or naming files that are not there, tests no workflow runs.
  A gap kept on purpose goes in the repo's `.hscc-gaps` file with its reason.
* Every generated profile, worker and orchestrator, now carries the same
  "Finished means a person can use it" list: reachable, settable, honest when
  it fails, safe to run twice, in the README in the same PR, tested where it
  counts, announced. Orchestrators ask for it on the card, check it before a
  merge and run `gaps` weekly and before a release. Existing profiles get it
  from `hscc bootstrap`.
* The reviewer, qa, architect, product-manager, release-engineer and writer
  roles say their own part of it.
* New playbooks have an "Easy to miss here" section.
* `hscc project lint-cards` reports a card without a `README:` line (advisory).
* Orchestrators decide themselves between a sub-atomic kanban card and a
  subagent. The old rule allowed subagents only for read-only lookups; the new
  text says what each is good at and that branch, PR and an independent check
  hold for both.
