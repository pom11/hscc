# AUDIT — public-repo guards (t_ccb2b95c)

Date: 2026-12-21 · Auditor: backend-engineer · Mode: **READ-ONLY** (no fixes;
follow-ups are this doc's findings, not its diff).

Scope per card: `scripts/address_guard.py`, `scripts/ai_name_guard.py`,
`scripts/commit_identity_guard.py` (+ `hscc_daemon/commit_identity.py` as its
policy module), the names-file work (#1032 / `80c51b0179`), the
"advisory wall" design question, and hooks-path integrity (`.githooks/`).

Repro evidence: `scripts/tests/test_audit_guards_repros_t_ccb2b95c.py` (runs in
the `scripts` leg; each test is **evidence that a current miss exists**, not a
pin of desired behaviour — see its docstring). Every repro spawns only
`git`/`sh`/`grep` inside a `tmp_path` sandbox; nothing in this card's runs
touches sparkrun, :4000, `~/.hscc`, or launchctl (conftest redirects `HOME`
per test; the runs used `HSCC_STATE_DIR` under a tmp dir).

## Lineage note on "1081"

The card names "the 1081-advisory-wall design question". **1081 is not
resolvable** in this repo: `gh pr view 1081` → *"Could not resolve to a
PullRequest"* (highest existing PR is 1060, measured via `gh pr list`). The
advisory-wall design question does exist in code, and is answered for its
actual state in §D. If 1081 was a placeholder (this board has a known
placeholder-lineage pattern — see this card's own parent-id correction
comment), §D is the scope item it pointed at.

## Method

Read end-to-end: `scripts/address_guard.py` (1180 l), `scripts/ai_name_guard.py`
(132 l), `scripts/commit_identity_guard.py` (72 l), `hscc_daemon/commit_identity.py`,
`.githooks/pre-commit` + `commit-msg` + `pre-push`, `.github/workflows/address-guard.yml`
(422 l), `.github/scripts/scan_pr_messages.py`, `.github/scripts/redact_guard_report.py`,
`hscc-bootstrap/install_hooks.py`, `hscc_daemon/tests/test_no_real_addresses_committed.py`,
`scripts/tests/test_ai_name_guard.py`, `hscc_daemon/merge_queue.py` (identity gate
@1580–1605, 4845–4862).
Ran: each repro below; `gh api repos/pom11/hscc/actions/variables` for the live
ENFORCE posture; `git ls-files -s .githooks` for hook modes.

Repro run (this worktree, 2026-12-21, `HSCC_STATE_DIR` a tmp dir):
`pytest scripts/tests/test_audit_guards_repros_t_ccb2b95c.py -q` → **7 passed**;
`readme_lint.py --repo . --strict` → `findings: 0`. Each of F-1..F-7 has its
named test; each test additionally carries a CONTROL assertion proving the
gate works where it is claimed to (so a green suite means the miss, not a
dead harness).

## Gate coverage matrix (the "coverage classes" scope item)

Class × the gate that actually sees it. `hook` = `.githooks` (local, bypassable
by `--no-verify`); `CI` = address-guard.yml (server-side, per push-to-main /
per PR); `suite` = pytest gate; `MQ` = merge queue (pom11's own merge path).

| Class | pre-commit | commit-msg | CI (push main) | CI (PR) | suite | MQ |
|---|---|---|---|---|---|---|
| address (LAN/tailnet) | ✓ staged index | ✓ | ✓ red¹ | ✓ | ✓ | — |
| home path | ✓ (blocking) | ✓ | ✓ red¹ | ✓ | ✓ | — |
| hostname | ✓ (blocking) | ✓ | ✓ red¹ | ✓ | ✓ | — |
| build artefact | ✓ by name | — | ✓ red¹ | ✓ | ✓ | — |
| AI name (files) | ✓ | — | ✓ red (hard) | ✓ | ✓² | — |
| AI name (messages) | — | ✓³ | — (messages are PR-only) | ✓ | — | — |
| private name (files) | ✓ only if `$HOME/.hscc/guard-banned-names.txt` exists | ✓ same | ⚠ ADVISORY (see §D) | ⚠ ADVISORY | —⁴ | — |
| private name (messages) | — | ✓ (same file) | — | ✓ HARD | — | — |
| attribution trailer | — | ✓ strips, then refuses survivors | — | ✓ HARD | — | drops non-fleet co-authors |
| commit identity | ✓ resolved `git var` | — | —⁵ | —⁵ | — | ✓ pre-merge authors check |

¹ behind `ADDRESS_GUARD_ENFORCE` — **measured `true`** (`gh api …/actions/variables`).
² `test_ai_name_guard.py::test_tracked_tree_is_clean` (subprocess of the guard).
³ with the fail-open caveats F-1.
⁴ no committed names list exists by design; the suite cannot carry the class.
⁵ F-9: the identity class has **no server-side check on a direct push to main**.

Live posture measured 2026-12-21: `ADDRESS_GUARD_ENFORCE=true`,
`HSCC_TESTS_ENFORCE=true`, `NAMES_GUARD_ENFORCE` **unset** (absent from the
variables list). `GUARD_BANNED_NAMES` is a secret — presence not readable
without admin scope, so whether the names class has any list to scan against
in CI is UNVERIFIED from here (and is the core of §D).

---

## Findings

No finding here claims CRITICAL: none is a reproduced *blocking failure* —
they are misses and asymmetries, each reproduced as a pass-through or a
silent-skip.

### F-1 — `.githooks/commit-msg` fails OPEN where every sibling guard fails CLOSED — CONFIRMED — medium

* **Where**: `.githooks/commit-msg:30-31` (`|| exit 0` on top-level resolve
  and on missing python), `:32` and `:50` (guard script absent → block skipped
  silently). Contrast `.githooks/pre-commit:29-38,49-52` — same failure
  shapes, and it prints *"commit blocked"* and exits 1.
* **Business logic**: the repo's stated posture is "a guard that CANNOT RUN
  fails either way — never a silent pass" (`.github/workflows/address-guard.yml:32`
  and the pre-commit hook's own text). The commit-msg hook is the ONLY
  gate for the message classes (attribution trailers, address, home-path and
  hostname classes **in message text**, AI names via the guard's delegation);
  on any of three
  environmental failures it commits the message unscanned, silently.
* **Concrete miss**: an interpreter lookup narrower than pre-commit's.
  pre-commit resolves `$HOME/.hermes/hermes-agent/venv/bin/python` by full
  path (PATH-independent, `pre-commit:45`); commit-msg's AI-check block uses
  only `command -v python3 || command -v python` (`commit-msg:31`) — a
  minimal-PATH launcher (git GUI apps ship their own git and a stripped
  PATH) satisfies pre-commit via the venv path, then makes commit-msg
  `exit 0` with the whole message guard skipped.
* **Repro** (`test_f1_commit_msg_fails_open_without_python_on_path`): hook
  invoked exactly as git invokes it (`sh <hook> <msgfile>`, hook-cwd = repo),
  msg file carrying an AI-assistant name (assembled) + a `Co-Authored-By`
  trailer, PATH stripped of every python. Hook exits **0** — a message the
  same repo blocks everywhere else is accepted, trailer unstripped.
* **Fix shape** (NOT done here): mirror pre-commit — venv-path preference +
  fail closed (exit 1) on no interpreter / unresolvable top-level / missing
  guard, and share one interpreter-resolution helper between the two hooks.

### F-2 — the tree private-name scan never reads FILE NAMES; the AI-name class does — CONFIRMED — medium

* **Where**: `scripts/address_guard.py:1014-1033` (`scan_blob_names` matches
  per **line of content** only) and callers `:1036-1078`; contrast
  `scripts/ai_name_guard.py:55-56` which flags `"<path>: (file name)"`.
* **Business logic**: #1032's stated incident class is "a private
  project-lane name reached public `main` inside a tracked file" — but a
  tracked **path** is as public as its content (`git ls-files`, GitHub's tree
  UI, every clone's dir listing). One identity class in this repo already
  treats a name-in-path as an offender; the newer class silently does not, so
  a commit that only renames a file/directory to a banned name passes
  `--tracked --names-file` rc=0, locally and in CI.
* **Repro** (`test_f2_banned_name_in_file_path_passes_tree_names_scan`):
  sandbox with an invented token (`zeta-fixture-name`, the CI fixture's own
  vocabulary — never a real lane name): content clean + banned path → rc 0;
  same token moved into content → rc 1. The gate's blindness is the path, not
  the matcher.
* **Fix shape**: run the same `private_name_patterns` over
  `tracked_paths()`/`staged_paths()` in the names modes, same value-free
  offender form (one detector per class, honoured).

### F-3 — `ai_name_guard --staged` omits typechanges the address guard reads — CONFIRMED — low

* **Where**: `scripts/ai_name_guard.py:79` — `--diff-filter=ACMR`;
  `scripts/address_guard.py:588-602` — `--diff-filter=ACMRT`.
* **Business logic**: both commit-time gates must judge the **same staged
  population** (the two-gates-one-verdict rule the address guard's module
  docstring exists to enforce, `address_guard.py:16-18`). A path whose type
  changes (tracked symlink → regular file carrying an AI name) is status
  `T`: the address gate scans it, the AI gate never lists it.
* **Repro** (`test_f3_ai_name_guard_staged_skips_typechange`): commit a
  symlink, replace it with a regular file containing the AI name, `git add`;
  `ai_name_guard --staged` rc **0**. Same-shaped sandbox with an
  address-shaped value instead: `address_guard --staged` rc **1** — the
  asymmetry, side by side.
* **Fix shape**: `ACMRT` in `scan_staged` (one character).

### F-4 — `ai_name_guard --tracked` scans the CWD subtree, not the repo — CONFIRMED — low

* **Where**: `scripts/ai_name_guard.py:49-50,69-75` — bare `_git("ls-files")`
  (git restricts to cwd) + `open(p)` relative reads; no `--repo` flag exists.
  Contrast `address_guard._git` (`:567-579`, always `git -C <repo>`) and
  `tracked_paths` (whole index).
* **Business logic**: "--tracked" is documented as "every tracked file"; a
  gate whose population depends on the caller's cwd is green-from-a-subdir and
  red-from-the-root for one tree. Commit path is covered (the hook runs
  `cd "$TOP"` first, `pre-commit:99`); CI runs at the checkout root — so this
  is a **human/orchestrator pre-flight** miss, the exact audience the
  docstring advertises (`ai_name_guard.py:17-20`).
* **Repro** (`test_f4_ai_name_guard_tracked_is_cwd_scoped`): one sandbox,
  planted file outside a subdir; `--tracked` from the root rc 1, from the
  subdir rc 0.
* **Fix shape**: `git -C <toplevel> ls-files` + reads rooted at the toplevel
  (or an explicit `--repo`, matching the address guard).

### F-5 — `ai_name_guard`'s comment-strip rests on a false premise; it exempts `#`-lines the CLI otherwise guards — CONFIRMED — low

* **Where**: `scripts/ai_name_guard.py:90-92` (`_strip_comments`: "git strips
  them, so they are never committed") applied to `--message`/`--message-file`
  (`:108,117`).
* **Business logic**: the premise holds only for editor commits. For
  `git commit -m`, cleanup is `whitespace` — comment lines are **kept**
  (git-commit(1), `--cleanup=default`: "same as strip if the message is to be
  edited, whitespace otherwise"). So a `#`-line with an AI name is committed
  history while the tool told the caller it was clean.
* **Repro** (`test_f5_hash_prefixed_ai_name_survives_minus_m_and_escapes_message_scan`):
  (a) sandbox `git commit -m "subject\n\n# note <AI-name>"` → the committed
  message still carries the `#` line; (b) `ai_name_guard --message "# x <name>"`
  → rc **0**.
* **End-to-end caveat, stated so it is not over-read**: the commit path
  survives this anyway — the commit-msg hook's address-guard block
  (`address_guard --message-file`, `address_guard.py:931-955` scanning raw
  lines, no strip) catches the same line and blocks. The miss is the
  **standalone tool** and the two message gates disagreeing about what a
  "message" contains — the two-gates-disagreeing pattern this repo keeps
  paying for.
* **Fix shape**: drop `_strip_comments` for the non-editor modes, or make
  address_guard's message mode share the same filter — one population for
  both message gates.

### F-6 — the names scan's "same skip policy" claim is false at the binary-hatch tier — CONFIRMED (latent) — low

* **Where**: `scripts/address_guard.py:1024` (`scan_blob_names` skips ANY
  NUL-bearing blob unconditionally) vs `:521-522` (`scan_blob` decodes a
  NUL-bearing blob when the path is on `ALLOWED_BINARY_PATHS`) — the
  docstring at `:1017-1022` asserts "EXACTLY the files the public scan
  already reads".
* **Business logic**: the hatch's own rule is *"may be tracked, never may be
  unread"* (`:504-509, 520`). At the hatch tier the public class reads the
  bytes and the name class declines them — a future allow-listed binary can
  carry a banned private name invisible to the #1032 class while its
  address/home bytes ARE judged. Latent today: `ALLOWED_BINARY_PATHS` is
  empty (`:252`), which is why this is low, not medium.
* **Repro** (`test_f6_hatch_nul_blob_read_by_public_class_only`):
  monkeypatched hatch entry, one NUL-bearing blob: public `scan_blob` returns
  an address offender, `scan_blob_names` returns `[]` on the same bytes.
* **Fix shape**: `scan_blob_names` honour `ALLOWED_BINARY_PATHS` exactly as
  `scan_blob` does.

### F-7 — hooks-path integrity covers ONE of three committed hooks — CONFIRMED — low

* **Where**: `hscc-bootstrap/install_hooks.py:47` (`PRE_COMMIT = "pre-commit"`
  — the only hook exec-bit-repaired, `:145-150`), `posture()` (`:172-236`)
  checks only `.githooks/pre-commit` + the address guard, yet reports the
  state word `armed`.
* **Business logic**: the committed population is three guards
  (`pre-commit`, `commit-msg`, `pre-push`; all mode 100755 in the tree —
  verified `git ls-files -s .githooks`). git **skips a non-executable hook
  with only a warning to stderr** and the commit proceeds — the exact
  armed-but-blind state `posture()` was written to surface (its own
  docstring: *"does the hook git will actually run here EXIST and is it
  EXECUTABLE"*) — but it asks that question for one hook only. Any tool that
  copies the tree without preserving bits (or a stray `chmod`) silently
  disarms the message and push fences while `hscc check` keeps reporting
  `armed`.
* **Repro** (`test_f7_posture_arms_with_a_dead_commit_msg_hook`): sandbox
  checkout, `core.hooksPath=.githooks`, `chmod -x .githooks/commit-msg` →
  `posture()` still returns `state="armed"`; `install_hooks()` returns
  `verified` and repairs nothing.
* **Fix shape**: iterate the committed hook set in both `install_hooks()`
  and `posture()`; a non-executable committed hook should read
  `armed-but-absent` (or a new `partially-armed`).

### F-9 — the identity class has no server-side gate on a direct push to `main` — UNVERIFIED intent — low/informational

* **Where**: `.github/workflows/address-guard.yml` (no identity step, full
  read), `hscc_daemon/merge_queue.py:4847-4862` (pre-merge author check —
  queue path only), `.githooks/pre-commit:60-67` (local, `--no-verify`-able).
* **Business logic**: `commit_identity.py`'s own docstring: identity is
  enforced "the pre-commit gate and the merge queue's pre-merge check". Both
  are pom11's queue and local hooks; a commit authored via an inline
  `-c user.name=<machine account>` and pushed straight to `main` (the
  ledger-tick path that exists today) meets no gate — and it is the #880
  shape (foreign author published to public main). Workflow comment
  `:76` records "This repo has no branch protection today", so nothing
  server-side closes it either.
* **Not CONFIRMED as a bug**: may be accepted posture (the queue is the
  intended main-entry). Listed because the coverage matrix (§top) otherwise
  invites the wrong comfort. Needs an operator decision, not a code fix.

### F-10 — a personal gmail literal is committed in the identity policy — CONFIRMED (pre-public) — informational

* **Where**: `hscc_daemon/commit_identity.py:33-36` (`POM11_EMAILS`).
* Stated honestly: this email is **already public** in `git log origin/main`
  commit metadata (that is how the constant is documented — "both public
  pom11 emails seen in history"), so this file adds no new disclosure; but no
  guard class covers email addresses, so nothing would have caught it as a
  *new* addition, and greppable code is more enumerable than history. The
  policy needs an allow-list, so a fix is a design question (e.g. hash the
  emails) rather than a deletion. Operator's call.

### Nit — `redact_guard_report.py` defines `MASK` twice (`:105` and `:413`, identical values) — harmless dead redefinition; fold into the next touch of that file.

---

## §D — the advisory wall (design question)

Measured state (commands in Method): `NAMES_GUARD_ENFORCE` **unset** → the
private-name **tree** step (`.github/workflows/address-guard.yml:199-226`) is
warning-only: a finding emits a `::warning::` annotation, the job stays
green, nothing blocks. The **message** side of the same class is HARD
(`:392-422`) and the **local** pre-commit is hard when the operator's
`~/.hscc/guard-banned-names.txt` exists (`pre-commit:81-86`). So the class's
enforcement is: strictest locally, hard in PR messages, advisory in
committed trees — inverted from where its own incident (#1027 — a name in a
**tracked file**) happened.

The flip-gate is sound as written — "advisory until a measured rc=0 of the
names scan over main exists" (`:40-43`), and the no-red-by-default rule that
earns it is proven in this repo (HOME_PATHS_ENFORCE's baseline story,
`address_guard.py:331-350`). The design problem is the **wall of
warnings**:

1. **Nothing forces the measurement to be taken.** No tracked artifact
   records a names-scan rc=0 over main (grep of docs/ + changelog.d — none).
   Advisory "until measured" with no measured-and-no-measurer is a
   permanent posture by drift.
2. **The wall can be double-blind.** If `GUARD_BANNED_NAMES` is unset, the
   materialised file is empty, `patterns=[]`, and the names scan never even
   runs (`address_guard.py:1132-1139` — empty patterns skip the scan) — the
   step is then green *vacuously*, and the only signal is one more
   per-run `::warning::` (`:117`). Secret presence is UNVERIFIED from here
   (no admin scope). Flipping `NAMES_GUARD_ENFORCE=true` while the secret is
   unset would be a green wall guarding nothing.
3. **Precedent says warnings don't hold.** The docs-index lint sat
   advisory-in-legs and three PRs merged through it (workflow comment
   `:302-305`, t_d55365c9/t_970e0067/t_c242073f) — the exact reason it was
   promoted to a HARD step. Same geometry, smaller stakes.
4. **Marker wrinkle** (`:215-225`): a mixed tree — public finding AND name
   finding — carries the `NAMES_FINDINGS=` marker, so a names-enforced step
   would go red for the *combined* verdict; the public half is
   independently owned by the address step. Harmless today (both
   adjudications agree on red when both enforced), but it makes the
   NAMES step's red text attribute a public leak to the name gate. Worth
   one sentence of comment or a "mixed" marker when the flip happens.

Recommended path (decision belongs to the operator, hence no fix here):
run `address_guard --tracked --names-file <operator list>` over a clean
`main` checkout locally (the scan is value-free in names mode,
`address_guard.py:1143-1155`, so the measurement publishes nothing), commit
the rc as a tracked record, set the secret, then flip
`NAMES_GUARD_ENFORCE=true`. Two knobs that must move together — flipping
without the secret is theatre; measuring without recording leaves the
posture unjustifiable to the next auditor.

## Fix pass (t_e1a45527, reviewer 12-24 — this PR is the fix PR)

Every CONFIRMED finding F-1..F-7 was fixed in its owning file, one commit
per finding-file, and its `xfail(strict)` repro marker was deleted in the
same commit — all seven repros now assert GREEN. F-1's fix mirrors
pre-commit's fail-closed interpreter resolution into
`.githooks/commit-msg`; F-2/F-6 land the path population and hatch parity in
`scripts/address_guard.py`, F-3/F-4/F-5 land the ACMRT parity, the
repo-rooted `--tracked` read, and the raw message population in
`scripts/ai_name_guard.py` (with the one sibling pin in
`test_ai_name_guard.py` amended to the corrected law), F-7 widens
`install_hooks`/`posture()` to the whole committed hook set.

Unchanged by rule: **F-9** (UNVERIFIED intent — needs an operator
decision, no speculative fix), **F-10** and **§D** (design judgment — the
email allow-list shape and the advisory-wall flip knobs belong to the
operator). The Nit (double `MASK` in `redact_guard_report.py`) stays
parked for that file's next touch.

## What is genuinely solid (checked, not assumed)

* Staged reads come from the **index** (`cat-file --batch`, `:605-647`), with
  a per-path fallback for newline-in-filename evasion — the 2026-08-30
  scrubbed-worktree class is closed properly.
* Build-artefact **refusal by name**, and the hatch cannot waive a compiled
  suffix (`:436-459`) — the `.pyc` blind spot is closed at the only layer
  that works.
* `all_hits` vs `find_in_text` separation is deliberate and pinned (an
  address never hides behind a home path on one line, `:261-273`).
* The home branch's no-`\b`, lookahead-not-lookbehind law is documented with
  its measured blind-spot trade (`:110-142`) and pinned by named tests.
* `redact_guard_report.py`'s process-boundary design (child holds no fd to
  the job log; nothing from the child is ever echoed) is the correct answer
  to three in-process containment attempts that each got bypassed —
  reproduced-by-their-own-admission at `:33-71`.
* `commit_identity_guard` reads **resolved** `git var` identities, so inline
  `-c` overrides and `GIT_AUTHOR_*` env are seen through (`:26-35`).
* The two ENFORCE variables are deliberately separate so neither class can
  mute the other (`workflow:34-43`) — correct, and §D.4 is the only crack.
