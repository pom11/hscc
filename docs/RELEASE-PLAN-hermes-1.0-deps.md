# RELEASE PLAN — Hermes 1.0 runtime + memori deps release

**Status: PLAN ONLY — this is the review artifact, not the cutover.**
Nothing described here has been executed against the live runtime. Every
runtime fact below was gathered READ-ONLY (`git status`/`git log`/config reads
under the Hermes root); no file under the Hermes root was written, moved or
renamed by the author of this plan. The cutover (§5) is executed by the human
reviewer alone, in the agreed window.

Cross-references: card t_2fca5602 (this board); card t_cfee0613 on the
ecofire-flows board — cited here as the reference for the MCP
registration-drift symptom that motivated the upstream target, that board is
not touched by this work.

House rules honoured throughout: no operator paths (everything is written
under `~`), no hostnames, no operator or account names.

---

## 1. Exact Hermes upstream target

**Target: the official tag `v1.0.2` of the upstream hermes-agent repository**
(NousResearch/hermes-agent). Tag commit `750c82d8c6`, tagged
2026-12-10. This is "Hermes 1.0" at its newest patch release.

### 1.1 What the runtime is today (measured, read-only)

The shared runtime checkout at `~/.hermes/hermes-agent` reports:

- `git describe` → `v0.23.0-7-g045881137d`
- branch `hscc-v0.23.0`, seven commits after tag `v0.23.0`
- working tree: 1 tracked deletion + 1 untracked directory (see §1.3)
- runtime venv present at `venv/` (the interpreter the `evozon-demo` MCP
  server launches — see §4)

### 1.2 The seven local commits (what the "dirty paths" actually are)

The card's phrase "7 dirty paths" is best read as the **seven local commits**
(`git describe` reports exactly `-7-` commits over `v0.23.0`). Measured today
the working tree itself carries only two paths (§1.3), and the seven-commit
diff touches eight files, itemised per commit below.

These seven commits ARE the HSCC-carried delta. They are already captured as
`git format-patch` artifacts in `patches/hermes/` and are reapplied onto a
fresh upstream checkout by
`hscc-bootstrap/apply_patches.py --target <hermes checkout> --set hermes`
(see `patches/MANIFEST.md`). Measured commit list, oldest first, with the
dirty paths each touches and the keep/port decision:

| # | Commit | Path(s) touched | What it is | Decision + rationale |
|---|--------|-----------------|------------|----------------------|
| 0001 | `c5178c2a9b` fix(kanban): rewrite unknown create-assignee to `default_assignee` | `tools/kanban_tools.py` | Unknown assignee on `kanban_create` is rewritten to the configured default instead of stranding the card in `ready` forever | **Port.** The fleet's dispatcher depends on it — an unassignable card is a silently dead card. |
| 0002 | `071e9a0031` feat(kanban): pure review-pairing transform for decompose | `hermes_cli/kanban_decompose.py`, `tests/test_kanban_review_pairing.py` | Pure transform that pairs review cards during decompose (pairing itself stays off by policy) | **Port.** Decompose wiring depends on the helpers being present; behaviour unchanged by default. |
| 0003 | `d52c4e619d` feat(kanban): `auto_review` config policy reader | `hermes_cli/kanban_decompose.py` | Reads the `kanban.auto_review.review_roles` policy block from config | **Port.** The root config carries a live `auto_review` block; dropping the reader would strand that policy. |
| 0009 | `84c95e13d2` fix(kanban): re-read dispatch caps live every tick, not at boot | `gateway/kanban_watchers_dispatcher.py` | The dispatcher re-resolves `max_spawn` / `max_in_progress` / `max_in_progress_per_profile` from fresh config each tick, fail-safe to no-gate | **Port.** This is what makes the §2.6 cap re-check live without a gateway restart. |
| 0010 | `ab2839b9d4` test(kanban): prove caps resolve live each tick | `tests/gateway/test_kanban_caps_live_reload.py` | Test companion of 0009 | **Port.** Ships with 0009 — the pair is the regression net. |
| 0011 | `b1cf2281ad` fix(kanban): reset `started_at` on reclaim, set fresh on each claim | `hermes_cli/kanban_db.py` | A reclaimed/re-claimed card gets a fresh clock so the stale-timeout doesn't instantly re-reap it | **Port.** Reap-and-retry churn on this fleet is real; without it reclaimed cards die in a loop. |
| 0012 | `045881137d` feat(kanban): configurable out-of-tree worktree root for compiler-root repos | `hermes_cli/kanban_db_workspace.py`, `tests/hermes_cli/test_kanban_worktree_isolation.py` | Lets card worktrees live outside a repo whose build root forbids in-tree worktrees | **Port.** The compile-gated project repos need it. Note: this commit is ALSO still open on sibling branch `hscc/active-pr-merged-resolve-t_547dedc5` (carrying 0013, `fix(kanban): active_pr guard resolves a merged PR`); 0013 exists only as a patch file under `patches/hermes/` — during the re-base, re-capture it from that branch if it has not landed by then. |

None of the seven commit subjects appear in upstream `main` as of this
planning pass (checked with `git log origin/main --format=%s | grep -qxF`
per subject) — i.e. **none has been absorbed by Hermes 1.0 yet; all seven
must be re-based and re-applied, not dropped.** The re-base onto 1.0.2 is
mechanical but not guaranteed clean: upstream's 1.0.x window refactored
`tools/mcp` heavily and touched kanban/gateway areas. Run
`apply_patches.py --check` against the fresh checkout BEFORE the cutover
window and re-roll any conflicting patch by hand.

### 1.3 The two live working-tree paths

| Path | What it is | Decision + rationale |
|------|------------|----------------------|
| ` D contributors/emails/agent@agents-<host>.local` | A deletion of one generated contributor-email mapping file (the leaf name embeds a machine name; redacted here), present for two upgrade cycles (also held in `stash@{1}`) | **Drop.** Generated contributor bookkeeping, not runtime state; a fresh checkout at 1.0.2 simply will not carry the stale entry. Do not re-create the deletion. |
| `?? .fastembed_cache/` (untracked dir, repo root) | Local model/cache data written by the embedding library at runtime | **Keep in place.** Not code, regenerable, and re-downloading model data mid-cutover adds minutes and a network dependency to the window. It survives untouched because §2 never deletes the checkout. |

Three historical stashes exist on the runtime checkout (`hermes023-predirty`,
`pre-upgrade-dirty`, and an older dep-bump WIP — all `package-lock.json` or
the email-file churn). **Decision: leave every stash untouched.** They are
the previous cutovers' safety nets; nothing in them is needed for 1.0.2.

### 1.4 The upstream fix this release is for

The 2026-12-04 upstream MCP window lands the registration-drift reconcile —
most directly `b186100384` *"refactor(mcp): extract tools/mcp/reconcile.py
(<1000L discovery.py), update tool_timeout on hot policy apply, scope tool
deregistration per profile"* and `60c82ecbb0` *"…diff-reconcile CLI reload"*
from the same day. Verified with
`git merge-base --is-ancestor <sha> v1.0.2` — both are ancestors of the
target tag. This is the upstream fix behind the symptom recorded on
ecofire-flows card **t_cfee0613**: a cold-started profile's registered MCP
toolset drifting from config (BC tools invisible until `/reload-mcp`). §4
accepts this release only when the cold listing works without the reload.

---

## 2. Upgrade steps — safe pattern

Invariant for the whole window: **move things ASIDE with `mv`, never `rm`.**
Every artifact an earlier step consumed stays reachable on disk until
acceptance passes; deletion is a separate, later, deliberate act outside
this window. **autodown stays DISABLED for the entire window** —
`~/.hscc/autodown.json` currently reads `enabled: false` and must still read
that at the end (§4); nothing here may flip it (`hscc-bootstrap/`
`preserve_autodown.py` guarantees bootstrap never flips it either way).

### 2.0 Pre-flight (before the window, T-1h)

1. Boards idle: no card in `running` on any board; dispatcher quiescent.
2. Re-run `apply_patches.py --check` (dry-run, read-only) against the
   current checkout to see today's baseline, then again against a throwaway
   clone at `v1.0.2` to pre-detect re-base conflicts (§1.2 note).
3. Snapshot operator state copies (config backups already follow the
   existing `config.yaml.bak-*` convention).

### 2.1 Move the runtime venv ASIDE (never rm)

In `~/.hermes/hermes-agent`:

```bash
mv venv venv.aside-hermes-1.0.2-<YYYYMMDD-HHMM>
```

The named aside keeps the exact old interpreter tree (including the in-place
memori SDK installs) recoverable for §3.

### 2.2 Update the checkout to the target

```bash
git fetch --tags            # remotes already configured (official upstream + fork)
git checkout -b hscc-v1.0.2 v1.0.2
```

The old branch `hscc-v0.23.0` is left in place, untouched — it is itself a
rollback path independent of §3.

### 2.3 Re-apply the HSCC patch set

```bash
python3 hscc-bootstrap/apply_patches.py --target ~/.hermes/hermes-agent --set hermes
```

(From the hscc repo checkout — `apply_patches.py` resolves its own patch
manifest; each patch must apply onto pristine 1.0.2, per the MANIFEST rule.)
Expect the 0001–0003 + 0009–0012 series plus, once re-captured, 0013. A
`git am` failure names the offending patch — re-roll that one against
pristine 1.0.2, re-check with `--check`, never hand-edit the checkout
directly.

### 2.4 Rebuild the runtime venv

Recreate `venv/` per the install surface's normal flow (the
package-manager-managed install under `~/.hermes/installs/` is the current
channel — a new install generation is created alongside the old ones, which
is why "aside, never delete" applies to installs too: old generations stay
until acceptance passes).

### 2.5 memori SDK on EVERY env

```bash
python3 hscc-bootstrap/ensure_memori_sdk.py           # report (JSON) what is missing
python3 hscc-bootstrap/ensure_memori_sdk.py --apply   # install where missing
```

"EVERY env" is load-bearing: the script walks
`~/.hermes/installs/*/environments/*/venv/bin/python` (current **and** side
generations, excluding Hermes's own test environments) plus the runtime
`venv/`. The gateway, every REPL and every worker session runs from a
managed env, so one missed env = "Memori SDK dependency missing" on every
session that lands there. The pins are installed `--no-deps` by design
(memori's `protobuf<6` pin conflicts with Hermes's `protobuf>=6.33.5`; the
local BYODB path never imports protobuf).

### 2.6 Bootstrap caps + config re-check

After the gateway is back (§2.7), verify — do not re-set, unless drift —
the live dispatch caps in root config:

- `kanban.max_in_progress: 10`
- `kanban.max_in_progress_per_profile: 3`

These are the fleet's standing **caps 10/3** (§4 acceptance depends on them
being visible live — patch 0009 makes the dispatcher honour them per tick,
so a config edit needs no restart). Also re-verify `dispatch_in_gateway:
true`, `default_assignee`, `orchestrator_profile`, and the
`kanban.auto_review.review_roles` block survived any config-migration step
the 1.0.2 first-boot may perform.

### 2.7 Restart and acceptance

Restart the gateway, then run §4 in order. Stop at the first failed item and
decide keep-vs-rollback there — with the board still idle, rollback is
cheap.

---

## 3. Rollback — exact inverse

Trigger: any §4 item fails and the cause is not a trivial config fix.

1. Stop the gateway (same control surface that started it).
2. In `~/.hermes/hermes-agent`:
   ```bash
   mv venv venv.failed-1.0.2-<HHMM>          # the new venv goes aside too — never rm
   mv venv.aside-hermes-1.0.2-<YYYYMMDD-HHMM> venv
   ```
3. `git checkout hscc-v0.23.0` on the same checkout (the seven patched
   commits and the old tree are exactly as left).
4. If installs were regenerated: nothing to undo — old install generations
   were never deleted; point the launcher back at the prior generation.
5. Verify the rollback actually runs:
   ```bash
   ~/.hermes/hermes-agent/venv/bin/python -c "import hermes_cli" && hermes --version
   hermes kanban boards          # boards enumerate on the old runtime
   ```
   then start the gateway on the old runtime and re-run §4 items 1–2.
6. Leave every `.aside-*` / `.failed-*` directory in place for the
   post-mortem; they are pruned only by a deliberate later pass.

Rollback is proven by the same discipline as the upgrade: nothing was
deleted, so every step is an `mv` back.

---

## 4. Acceptance checklist (run in order, all must pass)

1. **Gateway up.** The gateway serves and is healthy (`hermes gateway
   status`-surface green; port bound; no boot-loop in the gateway log).
2. **All orchestrator REPLs answer.** One ping/reply round-trip through
   each live orchestrator REPL — the main orchestrator and each project
   orchestrator profile — no model-gateway timeout churn.
3. **Kanban dispatch works.** Create a trivial throwaway card on an idle
   board with a known-good assignee; it promotes `ready` → `running` →
   completes without manual nudging.
4. **memori facts keep growing.** After the first few real turns, the
   memori store for a touched profile shows new rows/facts (count strictly
   greater than the pre-cutover snapshot), i.e. the BYODB provider started
   in that env (no "SDK dependency missing" fault).
5. **Cold MCP listing — the release's namesake check.**
   ```bash
   hermes -p evozon-demo chat -q "…"
   ```
   (single-shot cold start, no reload of any kind) must list the **6 BC
   tools COLD** — the six page-tool entries configured for
   `ecofire-bc-sandbox` — **without** running `/reload-mcp`. This is the
   direct regression test for the §1.4 registration-drift fix. If the
   listing is short until a reload, the release does not ship.

---

## 5. Cutover window

- **When:** tonight, 22:00+, boards idle (per the standing plan; confirm
  board quiescence at §2.0 before starting regardless).
- **Who:** the human reviewer alone. This document specifies the steps; it
  does not self-execute, and nothing here was executed by the plan's author.
- **This PR is NOT the cutover.** It is the review artifact that must be
  approved *before* the window opens. Merging it changes only documentation.

---

## 6. Scope note — what "this release" carries

The window ships, as one coordinated move:

- **Hermes 1.0** runtime at `v1.0.2` + the seven-patch HSCC delta (§1.2),
  with the 2026-12-04 MCP reconcile window as the headline upstream change.
- **The six memori-line PRs on this board — #932, #933, #934, #935, #936,
  #937** — all currently **DRAFT, CI green, rebasing in sibling cards**:
  - #932 — memori_byodb: auto-recall top-K memories in `prefetch()`
  - #933 — bootstrap: `ensure_memori_sdk` smokes the BYODB client, not just
    the import
  - #934 — memori_byodb curation tools: list/forget/edit/compact
    (dry-run default, verified backup before any apply)
  - #935 — bootstrap: `enable_plugins` wires
    `memory.provider=memori_byodb` (root + all profiles)
  - #936 — memori curation: toolset registered for the main orchestrator
    only + SOUL section + bootstrap wiring
  - #937 — `HSCC_TEST_PARALLEL` default 1 → 2 (test-harness posture,
    serial-stream contract re-pinned)

§2.5 (`ensure_memori_sdk.py --apply` on every env) is the step these PRs
depend on physically being true at runtime; #933 is its hardened
verification. Do not open the window with any of the six still un-merged
unless the reviewer consciously chooses to cut over without one — the
acceptance items above assume all six.
