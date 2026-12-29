# AUDIT — project new/remove/purge + orch profile rendering

Card: t_6bd1b1b1 (HSCC-AUDIT-2026-12 child). READ-ONLY audit — no fixes in this card.
Base: origin/main `59fc351808`. Family refs audited around: PRs #1009 (W2-1 ordering),
#1012 (CLOSED unmerged), #1014 (W2-4 checklist/grace), #1019 (purge e2e wakeability),
#1020 (ROADMAP commit), #1022 (typed partial success), #1027 (project-skill fan).

Findings format: `file:line` | business-logic statement (what SHOULD happen) |
concrete repro or failing test | severity | CONFIRMED/UNVERIFIED.
No finding claims critical without a REPRODUCED failure shown below.
The three repros started as REPRO-AS-PIN tests; per the reviewer convention
they assert the CORRECT behaviour under `xfail(strict)`, and the fix PRs
(F1/F3 1058, F2 t_39095803) deleted all three markers — every repro is now
a green LAW test.

## Findings

### F1 — a failed ROADMAP commit reports an `ok` step, yet blocks the only exit verb — MEDIUM — CONFIRMED

> **FIXED (fix PR 1058):** step 4 now reports the failed commit as a
> `failed` roadmap step (and the run as not-ok); the repro marker is
> deleted and the test is green.

- **Where.** `hscc-project/flightdeck/core/project_lifecycle.py:2167-2169`
  (a `failed:` commit token keeps the roadmap step `"ok"`), consumed against
  `hscc-project/flightdeck/commands/project.py:345-357` (`_purge_repo_guard`)
  and `hscc-project/flightdeck/core/git_state.py:204-225`
  (`uncommitted_files` counts **untracked**).
- **SHOULD happen.** PR #1020 exists precisely because a seed the product
  wrote untracked made a brand-new project impossible to retire
  (`ensure_roadmap` docstring, project_lifecycle.py:320-328: "a brand-new
  project could never be retired without a human committing a file the
  product itself wrote"). When that very commit FAILS (unborn HEAD + no git
  identity — the common first-repo state), the file is still untracked, the
  purge guard still refuses, and the only recovery is a manual human commit.
  A failure with that exact consequence must not be reported as `ok` — it is
  the "ok step hiding a deterministic defect" shape W2-1 (#1009) just fixed
  for the template token, re-appearing one step earlier.
- **Repro (green pin).**
  `hscc-project/tests/test_audit_provisioning_t_6bd1b1b1.py::test_f1_roadmap_commit_failure_reports_ok_yet_blocks_purge`
  — drives `create_project` end-to-end with the `_run` seam only (no real
  git/hermes): roadmap step asserts `status == "ok"` with
  `"commit failed"` buried in the detail, and `_purge_repo_guard` on the same
  state returns the refusal naming `ROADMAP.md`.
  Run: `cd hscc-project && uv run --with pytest --with rich python -m pytest
  tests/test_audit_provisioning_t_6bd1b1b1.py -q` → `2 passed`.

### F2 — W2-5 purge drops the `orch_map` entry but leaves the board's waker STATE entries behind — MEDIUM — CONFIRMED

> **FIXED (fix card t_39095803, ruling on the LEFT):** both halves were
> true — the residual is real, and the repro's PATH premise was wrong.
> Production never writes a config-sibling `<dir>/state.json`; the two
> artefacts are `<root>/orch_waker.json` (config, `DEFAULT_CONFIG_PATH`)
> and `<root>/state/orch_waker.json` (state, `DEFAULT_STATE_PATH` /
> `_waker_files`). So the fix clears the REAL state document: a new
> `drop_board_state(board, state_path=None)` drops the board from the five
> waker-OWNED per-board keys (`last`/`pending`/`sent`/`fail`/`paneless` —
> never `orch_map_fp`, which is a whole-map fingerprint), keeping the
> config writer's discipline (absent file / absent entry -> never create or
> rewrite; non-object doc -> raise; foreign keys and other boards carried
> through). `drop_orch_map_entry(board, path=None, state_path=None)` now
> clears BOTH files, defaults resolving at call time exactly like every
> other path seam — so a production purge with no seams is fixed, and tests
> inject. The purge threads a hidden `--waker-state-path` seam mirroring
> `--waker-path`. The repro is rewritten to the honest scenario (state
> under `state/`, both paths explicit) and its xfail marker is DELETED —
> it runs green as the LAW.

- **Where.** Purge's only waker write is
  `hscc-project/flightdeck/core/project_lifecycle.py:1464` →
  `_drop_waker_entry` (1344-1354) →
  `hscc_daemon/orch_waker.py:2359` `drop_orch_map_entry`, which touches ONLY
  the config's `orch_map`. The separate state document's per-board entries
  (`fail`, `paneless`, `last`/`pending`/`sent`, orch_waker.py:77-192) have no
  purge-time cleanup — the only `fails.pop` sites are a successful delivery
  (orch_waker.py:1601) and the no-window path (1626), unreachable for a
  retired board.
- **SHOULD happen.** `drop_orch_map_entry`'s own reasoning — "a stale
  `orch_map` entry … would silently wake the retired project's profile", so
  the purge clears it — applies equally to the state doc: it is keyed by
  board slug, and a re-created board reusing the slug reads the RETIRED
  project's consecutive-failure counter on its first tick. At
  `n >= DEFAULT_FAIL_THRESHOLD` (3) the first delivery lands inside the dead
  project's backoff window (`backoff_seconds_left`, 900 s default) and is
  silently skipped, and one new failure re-arms a full window instead of
  starting the board's own 3-attempt grace. A parked (`paneless`) residual
  has the same reuse hazard.
- **Repro (green LAW since t_39095803; was a `xfail(strict)` pin).**
  `hscc_daemon/tests/test_audit_waker_purge_residual_t_6bd1b1b1.py::test_purge_drops_orch_map_AND_per_board_waker_state`
  — honest config + state (state under `state/`), explicit paths;
  `drop_orch_map_entry` returns `"dropped"` and BOTH documents come back
  clean; the sibling test
  `::test_purge_never_creates_or_stamps_a_waker_file` pins the
  never-create/never-stamp discipline of the state half.
  Run: `uv run --with pytest --with rich python -m pytest
  hscc_daemon/tests/test_audit_waker_purge_residual_t_6bd1b1b1.py -q` →
  `2 passed` (SPARKRUN + GH fences: 0 blocked calls).
- **Scope note.** The state-residual and the backoff arithmetic are
  reproduced; the full live-tick suppression of a re-created board is
  code-read (`fail_state` keyed by board is the tick's own input), not
  driven end-to-end.

### F3 — the create_project rollback reports a leftover profile that does not exist (1022-class residual on the rollback path) — MEDIUM — CONFIRMED

> **FIXED (fix PR 1058):** the rollback now runs the same
> `hermes profile list` look the purge step trusts; a delete that reported
> failure but shows the profile absent is recorded as rolled back (with an
> ok `profile-cleanup` note naming hermes' retry). The repro marker is
> deleted and the test is green.

- **Where.** `hscc-project/flightdeck/core/project_lifecycle.py:2326-2341`
  keys the atomicity rollback on `delete_profile()`, which is
  `delete_profile_reported(...)[0]` = **rc == 0** (project_lifecycle.py:1963-1986).
- **SHOULD happen.** PR #1022 measured that rc cannot tell a COMPLETED removal
  (hermes rmtree's + records before the identity settlement, then exits 1 with
  the typed `ProfileIdentitySettlementPending`) from a leftover — so the
  PURGE step gained a fresh `hermes profile list` look and never marks either
  way on the rc (project_lifecycle.py:1442-1461, comment "Never mark done on
  the rc in either direction"). The rollback kept the old trust: a completed
  rollback delete prints "could not roll back created profile … — remove it
  with: hermes profile delete …", instructing the operator to hand-delete a
  profile that is already gone. Same run5 evidence, unfixed half.
- **Repro (green pin).**
  `hscc-project/tests/test_audit_provisioning_t_6bd1b1b1.py::test_f3_rollback_delete_reports_leftover_that_does_not_exist`
  — session step fails (`_session_db` yields None), rollback delete exits 1
  with the typed-pending stderr while the name vanishes from the next list:
  the run still reports a `profile-cleanup` FAILED step claiming a leftover.
  Same pytest command as F1, `2 passed`.

## Audited, no confirmed finding

- **#1009 class (registry-before-template).** Re-read the whole
  `create_project` sequence (project_lifecycle.py:2097-2350): the registry
  write precedes the profile step, its content depends only on steps 1-4, a
  registry failure stays a reported step, and the 6a template writer
  (`_apply_orch_template`, 661-688) resolves identity from that entry. The
  rollback keying (`profile_created`, 2326) is correct for the
  template-fail + session-fail compound; a TEMPLATE-only failure intentionally
  leaves the home for the marker-first gate (`_orch_template_gate`, 633-658:
  a SOUL without `## Role:` counts as bare, so the retry re-templates) —
  repairable by design, no finding.
- **#1014 first-run grace + operator checklist** — the grace reads the
  profile-dir age (orch_waker.py:1897-1933, 2029-2031), i.e. a genuinely
  fresh home; the checklist block (`commands/project.py:158-174`) prints only
  on `result["ok"]`. A never-paned orch from a run that partially failed
  still gets the W2-4 grace from the dir age but no printed checklist — a
  prose gap, not a mechanism break: **no claim made, UNVERIFIED as
  behaviour** (not driven).
- **#1012** (CLOSED unmerged) — the purge verb on main descends from the
  landed W2-5 line (#1019/#1020/#1022), not from the closed PR; nothing to
  audit "against" it beyond the family above.
- **#1027 project-skill fan** — `hscc-roles/project_skill.py` (255 lines):
  guard-first (`skill_guard.resolution` + `guard_write`), NO_BUNDLED_MARKER
  respected, forced replaces move to `skills-backups/` — guard call sites
  verified at 44-55, 94-119. Read for guard presence only; **not**
  exhaustively driven. No finding claimed.

## Method (what was read / run)

- Read whole: `commands/project.py` (new/list/remove/purge/repair),
  `core/project_lifecycle.py` steps 4, 5, 6a (+extras/gate/writers),
  `purge_project` + `_board_state`/`_remove_board`/`drop_orch_map_entry` +
  fail/paneless state accessors, `git_state.uncommitted_files`,
  `ensure_session`, `delete_profile(_reported)`,
  #1027 commit shape + guard call sites.
- Ran (this worktree only; SAFETY DIRECTIVE 12:5x + AUDIT LAW 13:1x — every
  repro under the repo's tests/, injected `_run`/`state_path` seams, no real
  hermes/git/sparkrun, conftest sparkrun fence reported 0 blocked calls):
  `hscc-project/tests/test_audit_provisioning_t_6bd1b1b1.py` → 2 passed;
  `hscc_daemon/tests/test_audit_waker_purge_residual_t_6bd1b1b1.py` → 1 passed.
