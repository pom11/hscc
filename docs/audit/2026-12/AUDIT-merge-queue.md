# AUDIT — merge-queue grading / rebase / re-queue lifecycle (HSCC-AUDIT-2026-12 child, t_a104d8ee)

Date: 2026-12-21 · Auditor: backend-engineer · Mode: READ-ONLY (no fixes in this card)

## Scope

Three surfaces, per the operator ask:

1. **The 24 h drop rule** — `WAITING_MAX_AGE_S` and every path that expires a
   wait-list entry (`_waiting_max_age_s`, the expiry predicate, `_drop_waiting`).
2. **`waiting:draft` handling** — what happens to a wait-list entry classified
   `draft` across ticks, at expiry, and at the merge step (`_merge_draft_guard`).
3. **Grade-attempt branch moves** — when a grade attempt rebases and pushes the
   card branch (lease-staleness class): which orders move the branch, on which
   outcomes the branch stays moved, and every lease the queue takes.

## Method

Read code at pinned refs; every finding cites `file:line` + a business-logic
statement + a concrete repro command or failing test. Critical severity is only
claimed where a reproduced failure is shown in this doc.

SAFETY DIRECTIVE 12:5x (operator, live): every repro here runs ONLY from this
card's worktree with `HSCC_STATE_DIR` pointed at a scratch dir; any repro that
could reach `subprocess.Popen`/`run` (health.py, sparkrun, relaunch) must
monkeypatch those AND assert the stub was called — argv must never reach a real
binary. No repro touches `:4000`, `~/.cache/sparkrun`, live `~/.hscc` state, or
launchctl. Every repro file lives under this repo's `hscc_daemon/tests/` tree
(AUDIT LAW UPDATE 13:1x, reviewer).

Code under audit (pinned):
- hscc @ `b2330ebd25` (origin/main, 2026-12-21)

## Findings

### F1. The merge-step draft-guard hold drops the `pre_push_sha` it has in hand — the one field the #778 lag-fix needs — on the direct (post-push) call path — **MEDIUM, CONFIRMED**

- **Where**: `hscc_daemon/merge_queue.py:4868-4880` (the draft-guard read-failed
  hold) vs the function parameter `pre_push_sha` at `:4684`; every OTHER
  `_hold_ci_pending` call in the same function passes the parameter —
  `:4709-4711`, `:4747-4749`, `:4783-4785`, `:4813-4815`, `:4828-4830`.
- **Business logic (what SHOULD happen)**: when the guard's last read before the
  ONLY merge call cannot be answered, the claim is held at `ci-pending` so a
  later tick re-decides (fail-closed — correct). The held claim must carry
  `pre_push_sha` — the SHA GitHub called the head BEFORE our push — because
  `_pushed_head_read_state` (`:4591-4605`) needs it to classify a later read
  of that sha as read-lag `"stale"` (hold) rather than a foreign push
  `"moved"` (release). Without it, a resume that reads the pre-push sha
  releases a claim whose gate PASSED with the message "head moved from the
  pushed <sha>" — exactly the false-release class #742/#761 caused and #778
  (`53cf8c3bf8`) fixed.
- **Mechanics**: the hold reads `entry.get("pre_push_sha")` (`:4875-4876`).
  `_settle_pushed_head` is entered from two callers. The RESUME caller
  (`_resume_ci_pending` `:5011-5016`) passes the claim dict as `entry`, and the
  claim does carry the field (written by `_hold_ci_pending` `:4581-4585`) —
  those calls are fine. The DIRECT caller (`process_entry` `:3689-3694`)
  passes the FIFO entry, which never has `pre_push_sha` — so the guard's hold
  writes the claim WITHOUT it (`if pre_push_sha:` skips the falsy field,
  `:4581`), while the correct value sat unused in the `pre_push_sha`
  parameter.
- **Blast radius (read, not reproduced)**: the claim survives with
  `pushed_sha`/`ci_since` (so no merge of a wrong SHA is possible — the merge
  re-checks head identity at `:4723` and `--match-head-commit` at `:4890`);
  the exposure is one next-tick window where a GitHub lagging head read is
  misclassified as a foreign push and the validated claim is released, costing
  a full re-grade (rebase + every gate leg) — the exact cost #778 removed for
  every other hold.
- **Severity rationale**: MEDIUM, not CRITICAL — no wrong code can land; the
  failure is a false release + re-gate, and it needs two coincidences
  (guard read fails AND a later head read still lags).
- **Repro (GREEN, this card)**:
  `hscc_daemon/tests/test_merge_queue_draft_guard_lag_sha_t_a104d8ee.py`
  (4 passed, 2.1 s, fakes + a LOCAL git pair only — the gh-fake assertion
  and the run's `SPARKRUN FENCE` / `GH PROBE FENCE` lines print in-suite):
  1. `test_guard_hold_on_the_direct_path_records_no_lag_sha` — one FULL
     tick from a fresh FIFO entry drives the direct path to the guard hold
     (the push really moves the local origin); the resulting
     `in_flight` claim carries `pushed_sha` but has **no `pre_push_sha`
     field**.
  2. `test_lagged_read_after_that_hold_false_releases_the_claim` — next
     tick, a head read still serving the pre-push sha: the validated
     claim is RELEASED (`result == "waiting"`, log
     "head moved from the pushed …") — the false foreign-push release.
  3. CONTROL `test_control_same_reads_with_the_field_hold` — the
     identical physical reads against the claim with the field recorded
     (what every other hold writes) classify `"stale"` and HOLD.
- **Minimal fix shape (NOT applied — read-only card)**: pass the
  `pre_push_sha` parameter at `:4875-4876` instead of the entry field.

### F2. A 24 h-expiry comment on a **draft** wait-list entry says "its checks never went green" and prescribes a re-add that cannot work — the draft is dropped and re-earned identically every budget — **LOW, CONFIRMED-by-read**

- **Where**: expiry block `hscc_daemon/merge_queue.py:4380-4395` (no
  `isDraft` branch anywhere between the budget test at `:4380` and the
  `_expiry_body` call at `:4385-4388`); the body text
  `_expiry_body` `:4268-4279` asserts "its checks never went green on
  `<base>`" and prescribes `hscc merge-queue add <project> <pr>`.
- **Business logic (what SHOULD happen)**: every other red-action path in this
  module refuses to treat a draft as work — `_red_on_stale_base` `:3793` and
  `_waiting_own_red` `:3966` both return False for `isDraft` ("a comment
  there is noise"), and the merge step's law is "the reviewer readies a PR,
  the queue never does" (`:4885`). The expiry pass is the one path that acts
  on a draft: it comments on it, and its comment misdiagnoses it (a draft's
  CI typically never ran — "checks never went green" is the wrong story) and
  prescribes a fix that cannot flip readiness, since `_pr_ready` `:1821`
  refuses drafts, so a re-added draft re-enters the wait list
  (`process_entry:3426`) and re-expires on the next budget.
- **Repro (GREEN, this card)**: a fenced pytest lives in the
  `test_draft_waiting_entry_expires_with_a_misdiagnosing_comment` test
  below-F1's (same file) — driving `_drain_waiting` with a
  `FakeGh` draft view + a stale `enqueued_at`, asserting the drop and the
  misdiagnosing comment body verbatim.
- **Severity**: LOW — one comment per 24 h per PR, no lost merge
  correctness; the entry leaves the queue either way. **CONFIRMED** (the
  fenced test above passes on this card: 4 passed, 2.1 s).

### F3. A ci-pending RELEASE leaves the claim's `stage`/`pushed_sha`/`ci_since` on the WAITING entry, and the next claim promotes them verbatim into `in_flight` — a restart in the claim→grade window resumes from the STALE pushed head instead of re-grading — **LOW-MEDIUM, CONFIRMED-by-read**

- **Where**: every ci-pending release calls
  `_requeue_waiting(state_path, project, entry)` with the CLAIM dict as
  `entry` — `:4703`, `:4737`, `:4754`, `:4772`, `:4804`, `:4822`, `:4834`,
  `:4854`, `:4881`; `_requeue_waiting` (`:3697-3712`) appends that dict
  WITHOUT stripping any flight field. The tick's recovery block keys a
  live claim purely on `stage == CI_PENDING_STAGE` (`:5521-5527`) and the
  resume block on the same (`:5702-5707`); the claim step promotes the
  full entry verbatim (`:5829-5830`, and `_claim_entry` `:5145-5158`).
  `enqueued_at` is likewise never re-stamped between wait-list and FIFO
  (`add_to_queue` is the only writer, `:585`/`:5679-5686`) — the 24 h
  budget is TOTAL queue time, which the expiry comment states honestly
  ("It entered the queue at…") but `waiting_budget_s`'s docstring
  ("seconds an entry may stay in project's wait list", `:4193`) does not.
- **Business logic (what SHOULD happen)**: a released wait-list entry is
  no longer a pushed-head claim — its validation belongs to a head that
  may no longer exist. Until a fresh grade runs, nothing may treat it as
  a validated claim. Today it carries `stage="ci-pending"` + the old
  `pushed_sha`/`ci_since`, and a daemon restart in the window between
  the claim write (`:5830`) and the grade path's first
  `_update_flight(stage="rebasing")` (`:3437`) makes the next daemon's
  recovery read `stage="ci-pending"` — "NOT a dead run" — and the resume
  path then decides on the STALE `pushed_sha`: a head that still equals
  it merges without a fresh draft guard re-auth question being due (the
  merge's own read covers that, `:4868`), and a head that moved
  false-releases again with "head moved from the pushed …" (same harm as
  F1.2, from an even older reference).
- **Why not reproduced (yet)**: the window between claim and
  stage-stamp is one `gh pr view` wide; killing the tick inside it needs
  a runner hook (the existing `_fake_subprocess` machinery hooks the
  GATE, not this gap). A fix-card can force it by claiming a planted
  poisoned FIFO entry and raising from a `pr_view_settled` stub on the
  first read, then re-running `tick()` — the claim's stage is asserted to
  still be `ci-pending` at that point, which is the whole defect; every
  field trace above is line-pinned here.
- **Severity**: LOW-MEDIUM — needs a restart inside a sub-second window;
  the merge authority's own re-reads keep wrong code from landing.

## Verified-clean seams

Reading so far (code read at `b2330ebd25`, listed for coverage):

- **Green-first, then exits** — `_drain_waiting` `:4363-4364`: a PR that can
  land is returned to the FIFO whatever its age; merged/closed exits run
  BEFORE expiry (`:4368-4378`), so a landed PR is never dropped with the
  expiry story.
- **None-age never expires** — `_waiting_expired` `:4238-4245`: a missing or
  unparseable `enqueued_at` cannot drop a PR (bookkeeping bug ≠ lost work).
- **Budget override hardening** — `waiting_budget_s` `:4192-4207` and
  `ci_pending_budget_s` `:4544-4565`: non-positive / bool / string registry
  values fall back to the default (the `ci_pending` one WARNs).
- **Drops land on a fresh read** — `_drop_waiting` `:4282-4310` re-reads
  under the file lock and never double-drops; reason-stamps land AFTER the
  drops (`:4431-4435`) so a dropped entry's row is never re-stamped.
- **Waiting-reason is reporting only** — `_waiting_reason` `:1885-1935`
  decides nothing and fetches nothing; no drain decision branches on it
  (module law at `:1863-1865` honored — verified by reading every use).
- **Held PRs are skipped entirely by the drain** — `:4344-4347` (an
  explicit-hold entry is never probed, never expires by the drain — matches
  the t_662753d6 hold law).
- **Draft cannot be graded/moved from the wait list** — a draft fails
  `_pr_ready` (`:1821`) so `process_entry` moves it to waiting untouched
  (`:3426`), and the refresh/hand-back passes skip drafts (`:3793`, `:3966`).
  **The merge step carries its own fresh non-draft read** —
  `_merge_draft_guard` `:1830-1851`, fail-closed on unreadable — and the
  drain's post-push re-read also parks a draft (`:4832-4837`).
- **Post-push head reads classify three ways** — `_pushed_head_read_state`
  `:4591-4605` (ours / stale→hold-and-repoll / moved→release) with
  `_await_settled_head` `:4608-4637` re-polling stale, per the #778 law;
  a resume with a claim that recorded NO `pushed_sha` at all releases rather
  than merges (`_resume_ci_pending` `:5002-5008`).
- **Acting on a red needs a red ON THE CURRENT HEAD** — the
  `_head_check_run_state` gate (`:4640-4679`) runs before every refresh
  (`:4406-4410`), before red-ci hand-back (`:4768-4769`), and a
  not-confirmed red parks as `waiting-on-current-head` (`:4770-4787`), never
  an action; a read that cannot answer keeps the rollup red (fail-closed).
- **Merge authority** — one `gh pr merge --squash --delete-branch
  --match-head-commit <pushed_sha>` call (`:4889-4891`) behind cancel
  re-check (`:4841-4843`), author-identity gate (`:4852-4860`), and the
  draft guard above; `gh pr update-branch` is never issued against a draft.
- **`_rebase_onto` conflict path aborts** (`:2064`) — a conflicted
  grade-attempt leaves no half-rebased worktree; the branch on origin is
  never pushed on a conflict (push only runs on the ok path, `:3486` /
  `:3667`).

## Open threads, closed (each read to the end, no further finding)

- **Where `enqueued_at` is stamped** — only `add_to_queue` (`:585`) and the
  auto-enqueue writer (`:5684`) stamp it; no wait-list round re-stamps, so
  the 24 h budget is TOTAL queue time (folded into F3 as the docstring
  divergence — the user-facing comment itself is honest).
- **Stale in-flight fields across a release** — became **F3**.
- **`ensure_worktree` / `_prepare_head` (`:2001-2044`)** — CLEAN: the queue
  worktree is FETCH-origin-pruned every grade attempt and
  `_prepare_head` checks out `--detach --force FETCH_HEAD`, so every
  attempt re-begins from the CURRENT remote head; no stale local branch can
  be pushed by a later attempt.
- **Batch claim/release mechanics (`:5113-5158`, `:5161+`)** — reviewed;
  members are released/re-claimed whole, the batch record is one claim,
  the per-PR phase reuses the single path (`_single` → `_claim_entry`);
  no new lease or expiry semantics introduced.
- **`_retry_or_drop` (`:4511-4541`)** — bounded at
  `MAX_ERROR_ATTEMPTS = 3`, claim-revalidated under the lock before
  re-queuing; an expired attempt count lands a terminal `error` `last`
  row rather than an endless retry loop. Clean.
- **Auto-enqueue vs waiting (`:5672-5678`)** — a waiting PR that went
  green is MOVED to the FIFO, never duplicated; a `remove`d PR's
  re-discovery is gated by `_auto_enqueue_suppressed` (`:3091`) reviewed.
  Clean.

## Repro / evidence

    cd <this worktree>
    HSCC_STATE_DIR=$(mktemp -d) \
      ~/.hermes/hermes-agent/venv/bin/python -m pytest -q \
      hscc_daemon/tests/test_merge_queue_draft_guard_lag_sha_t_a104d8ee.py
    # 4 passed — SPARKRUN FENCE + GH PROBE FENCE both print 0-live.

F3's repro is deliberately NOT attempted this card (needs a kill-timing
runner hook; the window and every field trace are line-pinned above).
