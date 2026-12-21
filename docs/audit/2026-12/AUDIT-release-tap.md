# AUDIT — release cut / fold / tag / tap tooling (HSCC-AUDIT-2026-12)

Card: t_59350eb0 · Auditor: backend-engineer · Date: 2026-12-21 · Base: origin/main @ 59fc351808 (includes release 2.22.0 @ 68cfa87e47)

Read-only audit of the release-cut surface: `scripts/changelog_fragments.py`
(fragment fold), `scripts/apps_release.py` + `scripts/release_apps.sh` (app
cut + notes), `scripts/bump_formula.py` + `scripts/bump_cask.py` (tap bump),
plus version-pin coverage (`VERSION`, README badge, tarball cross-check, dep
drift guard). No fixes landed here — two repro tests are added (`scripts/tests/test_audit_release_tap_repro_t59350eb0.py`, pure + tmp-dir git only, no tap/network/live-binary reach) and everything else is reads and non-mutating commands.

## Findings

### F1 — `release_apps.sh` PREV_TAG selects a LEGACY tag, not the previous app release — CONFIRMED (mis-selection) / MEDIUM

- **file:line** — `scripts/release_apps.sh:96`:
  `PREV_TAG="$(git tag -l --sort=-v:refname 'apps-v*' 'ios-v*' 'macos-widgets-v*' | head -1)"`,
  consumed at `scripts/release_apps.sh:129-131` as `notes --since "$PREV_TAG"`
  → window for `git_app_fragments` (`scripts/apps_release.py:427-451`).
- **Business logic** — the notes window is defined as "the
  changelog.d/ fragments that touched `ios-app/` or `macos-app/` **since the
  previous app tag**" (`RELEASING.md:23-25`; same wording in the script header
  at `scripts/release_apps.sh:13-14`). The previous app release today is
  `apps-v1.5.1`.
- **Repro (green test, `scripts/tests/test_audit_release_tap_repro_t59350eb0.py::test_r2_...`)** — the
  verbatim pipeline against a throwaway repo carrying the three prefixes the
  live repo actually has (`apps-v1.5.1`, `ios-v1.0.0`,
  `macos-widgets-v1.0.0`) returns `macos-widgets-v1.0.0` as
  `head -1`: `--sort=-v:refname` compares whole refnames, and
  `macos-* > ios-* > apps-*` lexicographically, so the legacy pre-migration
  tags always out-rank every `apps-v*` tag. Reproduced against the live
  worktree tag set too (same output).
- **Consequence analysis** — the `git log` window becomes
  `macos-widgets-v1.0.0..HEAD` (≈ since the 1.0.0 baseline) instead of
  `apps-v1.5.1..HEAD`: every app-touching fragment committed at ANY point
  since 1.0.0 counts as in-scope for the next app release's notes. With
  today's `changelog.d/` the two windows happen to render identically
  (measured: `notes --since macos-widgets-v1.0.0` and
  `notes --since apps-v1.5.1` both render 0 entries — all 21 current
  fragments are CLI-domain, none co-occur with app paths in either window),
  so no wrong-notes incident exists at audit time — the latent window is the
  defect. The adjacent line (`release_apps.sh:97`, via
  `apps_release.py last_released_version`, `scripts/apps_release.py:78-98`)
  computes the correct previous version by parsing each prefix — the two
  lines disagree by construction.
- **Severity: MEDIUM** — silent wrong notes window for app releases; no
  reproduced END-TO-END wrong output today, therefore not claimed critical.

### F2 — tap dependency-pin drift is NOT covered by CI: the guard skips whenever the tap checkout is absent — CONFIRMED, coverage gap, MEDIUM

- **file:line** — `scripts/tests/test_formula_dep_drift.py:6-12` (skip
  design) + `:52-58` (formula path resolved through `bump_formula.py`'s
  seam `$HSCC_TAP_DIR` → `~/dev/homebrew-hscc` → cached clone).
- **Business logic** — the formula's `resource` blocks are a second, manual
  statement of `requirements.txt` (`venv.pip_install resources` never reads
  the SOT), and this guard is the gate that exists BECAUSE of a shipped
  incident (header: `httpx==0.28.1` landed in the SOT at `07bbfcdf`, the
  2.14.0 tap formula shipped without it, users got
  `No module named 'httpx'`). A gate that never runs on the merge gate is
  not a gate for the failure class it was written for.
- **Repro** — CI-equivalent HOME (no tap checkout anywhere):
  `env HOME=$(mktemp -d) python3 -m pytest scripts/tests/test_formula_dep_drift.py -q -rs`
  → `4 passed, 4 skipped`; the four skipped tests are exactly the
  requirement↔formula comparison (presence / exact pins / ranges /
  structure-vs-SOT); the 4 that pass are parser + non-vacuity checks against
  fabricated formulas only. The leg still reports green with the
  tap-comparison silently absent. The skip reason is explicit and
  by-design ("the guard does not clone"), so this is a COVERAGE finding —
  the gap is that no CI job arms `HSCC_TAP_DIR` (`.github/workflows/pytest-legs.yml`
  never clones the tap; measured grep of the workflow: no tap checkout step).
- **Severity: MEDIUM** — a `requirements.txt` pin can merge for any number of
  releases with no CI signal that brew users get a broken venv, exactly the
  2.14.0/httpx incident class. The only trigger that catches it is a human
  running the leg on a machine that happens to carry a tap checkout.

### F3 — no monotonicity guard on the tap bump: a stale/older tag silently DOWNGRADES the public formula — CONFIRMED (pure-function repro) / LOW-MEDIUM

- **file:line** — `scripts/bump_formula.py:419-505` (`rewrite_formula`),
  `bump()` flow `:738-933`. Neither path compares the currently-pinned
  version (`formula_version`, `:508-523`, computed at `:759` but only used
  for the human-readable print at `:799`) against the requested tag.
- **Business logic** — bumping the public tap to a LOWER version should be
  refused (or require an explicit `--allow-downgrade`), the same way
  `release_apps.sh:98-109` refuses an app version not greater than the last
  released, and the same way `bump_formula` itself refuses a malformed tag
  rather than "let a human undo it later". Today a mis-typed
  `bump_formula.py --tag v2.10.0` passes every gate (tarball VERSION
  cross-check included — a genuine old tarball agrees with its old tag) and
  pushes the regression to `pom11/homebrew-hscc` main.
- **Repro** —
  `scripts/tests/test_audit_release_tap_repro_t59350eb0.py::test_r1_bump_formula_rewrite_accepts_downgrade`:
  a fabricated 2.22.0 formula + `rewrite_formula(text, "2.10.0", ...)`
  returns applied changes and `formula_version(new_text) == "2.10.0"` —
  no refusal anywhere in the pure path; nothing in `bump()` adds one.
- **Mitigation on record** — Homebrew itself will not silently downgrade an
  installed user (version comparison blocks it), so blast radius is a wrong
  public pin + fresh installs of an old release, not forced downgrades.
- **Severity: LOW-MEDIUM** — mis-invocation hazard on a public artifact;
  deliberate rollback stays possible via the tag move, which an explicit
  flag would not block.

### F4 — the CLI release cut is unscripted: nothing ties `changelog_fragments.py release --version X` to the `VERSION` file or the tag — CONFIRMED (absence), UNVERIFIED as incident / MEDIUM (coverage)

- **file:line** — `scripts/changelog_fragments.py:408-451` (`release()`
  never reads or writes `VERSION`; the only version-shaped thing it checks is
  duplicate-section collision at `:427-428`). Grep for any caller of
  `changelog_fragments.py release` across `scripts/`, `.github/`,
  `RELEASING.md` finds only documentation prose — the cut (VERSION bump +
  `release --version` + tag) is a manual operator step. Measured from the
  real cut: `git show --stat 68cfa87e47` ("release: 2.22.0 (#1034)") =
  VERSION + CHANGELOG.md + 12 fragment→archive renames, 15 files.
- **Business logic** — a release tool that takes `--version` should own or
  verify the repo's version facts: `release --version X` should assert (or
  set) `VERSION == X`, and CHANGELOG's new `## [X]` heading is otherwise the
  only place the version is ever machine-echoed.
- **Current safety net (why severity is not higher)** — the one downstream
  consumer that would ship a lie is the tap, and
  `bump_formula.check_tarball` (`scripts/bump_formula.py:379-403`) refuses a
  tag whose tarball `VERSION` disagrees with the tag ("Fix the release
  (bump VERSION, re-tag) instead of bumping the tap"). Verified live:
  2.22.0's cut has VERSION=2.22.0 and the public
  `pom11/homebrew-hscc` `Formula/hscc.rb` url pins
  `.../refs/tags/v2.22.0.tar.gz` (read via GitHub contents API; no
  `revision` line present). The remaining exposure without any gate:
  GitHub "latest" release + git-clone installs would carry a lying
  `hscc --version` for however long the mistake survives between tag and
  tap-bump — the window is exactly where `check_tarball` fires.
- **Severity: MEDIUM** as tooling-gap (no incident reproduced).

### F5 — `git_app_fragments` matches fragment+app-path co-occurrence per NON-MERGE commit only — design-note, UNVERIFIED / LOW

- **file:line** — `scripts/apps_release.py:427-451`: the per-commit file
  lists come from `git log --format=%x1e%H --name-only`, and git shows no
  file list for merge commits by default.
- **Business logic** — "fragments that touched ios-app/ or macos-app/
  (`RELEASING.md:23-25`)" is a per-RELEASE set-membership statement; the
  implementation approximates it per-COMMIT ("committed together"). Under
  the repo's squash-merge convention (verified on the 2.22.0 cut and recent
  history — squash single commits), one PR commit carries both the fragment
  and the app-path change, so the approximation holds. A PR landed as a
  true merge whose fragment and app-path edits sit in different commits
  would have its fragment silently excluded from app notes.
- **No repro of an actual miss** — would need a non-squash landing with
  split commits; not observed in surveyed history. Flagged as the fragile
  invariant behind the selector, nothing more.

### F6 — `release_apps.sh --ios-only` still burns the macOS version and build — design-note, by-design read / LOW

- **file:line** — `scripts/release_apps.sh:185-193`: both `project.yml`
  files and `apps/BUILD_NUMBER` are bumped and the single `apps-v<version>`
  tag is cut regardless of the platform flags (one build counter is stated
  intent, `RELEASING.md:17-20`).
- **Business logic** — acceptable, but the recorded consequence: an
  `--ios-only` cut advances `macos-app/project.yml` to a version that is
  never built, tagged, published to the appcast, or cask-bumped, and that
  version number is then spent (`last-released` counts the tag). Not a bug;
  nothing enforces the two feeds stay in lockstep afterwards.

## Truth-checks that came back CLEAN (method — what was read/run)

1. **Fragment consumption truth for the 2.22.0 cut** — the cut consumed
   exactly the fragments that existed at cut time and nothing in flight:
   `git ls-tree 68cfa87e47 changelog.d/` = README + archive only; the
   release commit renamed exactly 12 fragments into
   `changelog.d/archive/2.22.0/`; all 21 `changelog.d/t_*.md` fragments
   present at audit time are verified NEW-after-cut
   (`git ls-tree 68cfa87e47 <path>` empty for each) — i.e. no in-flight
   fragment was consumed by the 2.22.0 cut, none was lost: the archive
   renames touch only the 12, and a merge-queue rebase of a later
   fragment-add never collides with the pointer-block rewrite because
   `check` accepts the pointer form with live fragments
   (`scripts/changelog_fragments.py:672-685`).
2. **Tap bump correctness as of 2.22.0** — public tap formula pins
   v2.22.0, no stale `revision` line (contents API read, read-only).
   `bump_formula` has no `revision` handling at all, so had a revision been
   carried, a fresh-version cut would keep the old `/N` — Homebrew's own
   bump tooling strips it; noted, not filed as a finding because the live
   tap carries none today.
3. **bump_formula read-path integrity** — digest always from the live
   tarball, `--sha256` deliberately absent (`:22-24`), the
   no-up-to-date-claim-before-sync rule (`:748-753`), the
   unpushed-bump recovery ladder (`:835-870`), and the
   foreign-commits-not-published refusal (`:724-735`, `:877-894`) all read
   and match their tests' subject (`scripts/tests/test_bump_formula.py`).
4. **Cask render path** — url/version/digest all derived from the local zip
   + version arg (`scripts/bump_cask.py:114-133`,
   `scripts/templates/hscc-widgets.cask.rb.tmpl`), template-token
   completeness and cask-header assertions at `:180-186`; both gates
   (guard + `ruby -c`) unskippable on the push path (`:377-388`).
5. **Version-pin coverage map** — `VERSION` (manual, see F4) ·
   README badge `v2.22.0` == VERSION, gated by `readme_lint.py` rule 1
   (`scripts/README.md:246-253`; no root `pyproject.toml`, so the
   VERSION-file branch is the live one — measured `ls pyproject.toml`
   absent at root) · CHANGELOG `## [X]` heading generated by
   `changelog_fragments.py release` (only writer) · tarball
   `VERSION` ↔ tag cross-checked at tap-bump (`bump_formula.py:379-403`) ·
   formula version inferred from url, pinned-asserted post-rewrite
   (`_plan`, `:704-721`) · cask version = release arg (consistent by
   construction with the derived asset url) · app
   `MARKETING_VERSION`/`CURRENT_PROJECT_VERSION` written
   fail-loud-exactly-one (`apps_release.py:409-422`).
6. **Repro hygiene** — the two added repro tests are pure-function and
   tmp-dir git only; no test or command in this audit invoked sparkrun,
   touched :4000, `~/.cache/sparkrun`, `~/.hscc`, launchctl, or the tap
   checkout (`~/dev/homebrew-hscc` was inspected read-only: `git log -1`,
   `git status`, grep; nothing written, nothing fetched into it).

## Test evidence

- `uv run --with pytest python -m pytest scripts/tests/test_audit_release_tap_repro_t59350eb0.py -q` → `2 passed`
- `env HOME=$(mktemp -d) uv run --with pytest python -m pytest scripts/tests/test_formula_dep_drift.py -q -rs` → `4 passed, 4 skipped` (skips = the four requirement↔formula comparisons, reproduced CI-blindness)
- `python3 scripts/apps_release.py notes --version 9.9.9 --since <tag>` for both tags → identical 0-entry render today (F1 consequence latent, measured).
