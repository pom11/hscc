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
2. **PRE-WINDOW GATE (hard): `apply_patches.py --check` against a
   throwaway clone at `v1.0.2` is DONE and green before 22:00.** No
   green `--check` report ⇒ the window does not open — §2.3 cannot run
   without it, and a mid-window re-roll of a rejected patch is exactly
   the blind work this gate exists to prevent:
   ```bash
   git clone --branch v1.0.2 --depth 1 <upstream-url> /tmp/hermes-1.0.2-check
   python3 hscc-bootstrap/apply_patches.py --check \
     --target /tmp/hermes-1.0.2-check --set hermes   # expect "ok": true
   ```
   (This is the §1.2 note made operational: any patch that fails
   `--check` is re-rolled against pristine 1.0.2 and re-checked BEFORE
   the window, not during it.)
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

### 2.4 Rebuild the runtime venv — exact commands

This is the venv the `ai.hermes.gateway` and `com.hscc.api` launchd plists
run directly (`venv/bin/python -m hermes_cli.main …`), i.e. rebuilding it
wrong stops the fleet, not just a REPL. The flow below is the one proven at
the 0.23 cutover — see `docs/audits/2026-11-06-hermes-0.23-compat.md` §5 —
measured again against today's tree (the live `venv/` is already a
uv-managed 3.14.10 tree created by `uv sync`). The rebuild is exactly:
stop services → freeze the old venv → sync the new one from the
`v1.0.2`-applied tree's `uv.lock` → restore the pinned extras → re-run
HSCC bootstrap.

1. **Freeze the old venv for the diff** (read-only against the tree):
   ```bash
   ~/.hermes/hermes-agent/venv/bin/pip freeze \
     > ~/.hermes/venv-v0.23-freeze-$(date +%Y%m%d).txt
   ```
2. **Stop the services that run from this venv** (same control surface
   that starts them): the gateway launchd job, then the HSCC API and
   daemon (`hscc api stop`, `hscc stop`).
3. **Sync the new venv** — the tree is already at 1.0.2 + the §2.3 patch
   set, so the repo's own `uv.lock` is the source of truth:
   ```bash
   cd ~/.hermes/hermes-agent
   mv venv venv.aside-hermes-1.0.2-<YYYYMMDD-HHMM>   # §2.1 — already done
   UV_PROJECT_ENVIRONMENT=venv uv sync --frozen --managed-python --python 3.14 \
     --extra all --extra messaging --extra telegram --extra slack \
     --extra discord --extra edge-tts --extra anthropic
   ```
   **Trap 1 — `uv sync --frozen` alone yields an EMPTY venv on this
   project.** `v1.0.2` `pyproject.toml` keeps the 0.23 law
   `[tool.uv] environments = ["python_version >= '3.14'"]`: any non-3.14
   interpreter makes every core-dep marker evaluate False and syncs zero
   packages. `--managed-python --python 3.14` is not a preference — use
   the uv-managed CPython 3.14 (a python.org/Homebrew 3.14 has no CA
   bundle for stdlib HTTPS). And `--extra` flags are additive decisions:
   1.0.2's `[all]` deliberately holds only the always-on extras
   (`cron/pty/mcp/uvloop/sms/acp/google/web/youtube`) — messaging,
   anthropic, voice and friends are opt-in extras that NO sync installs
   unless named. The extra list above is exactly today's freeze (telegram
   is lazy-resolved but pinned here so a first telegram turn never
   compiles mid-window); anything else the step-1 freeze names that
   `uv sync` skipped goes to step 4's diff, not to improvisation.
4. **Restore what `uv sync` structurally cannot carry** (0.23 precedent —
   these are installed outside the lock and a fresh sync never re-adds
   them; diff step 1's freeze against the new venv and reinstall):
   ```bash
   uv pip install --python ~/.hermes/hermes-agent/venv/bin/python --no-deps \
     memori==3.3.6 sqlalchemy faiss-cpu numpy grpcio pyfiglet   # memori stack, pinned
   uv pip install --python ~/.hermes/hermes-agent/venv/bin/python \
     <hscc-checkout>/hscc-cli   # the `hscc` CLI shim lives IN this venv
   uv pip install --python ~/.hermes/hermes-agent/venv/bin/python orchpad   # orchestrator pad
   ```
   `memori`/`sqlalchemy` are load-bearing beyond memory: 0.23+'s plugin
   loader refuses any plugin whose `plugin.yaml` `python_dependencies`
   are missing (`memori_byodb` declares `sqlalchemy>=2.0.0`), so a venv
   without them silently drops BOTH memori plugins at boot.
   **`ensure_memori_sdk.py` does NOT cover this venv — §2.5 runs it
   here by hand.**
5. **Config migrations on first boot — BACK UP FIRST, DIFF AFTER.**
   The first `hermes` command after the upgrade runs the config-
   migration ladder. This home already sits at ladder version 52 (the
   0.23 cutover); 1.0.2 extends it to 56 — known steps 52→53 lower
   `agent.clarify_timeout` 3600→90, 54 defaults `prompt_caching.cache_ttl`
   to `auto`, 55/56 record platform-retirement notes. So:
   ```bash
   cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak-$(date +%Y%m%d-%H%M)
   # first boot of the new venv, then:
   diff ~/.hermes/config.yaml.bak-<same-stamp> ~/.hermes/config.yaml
   ```
   Re-assert anything HSCC owns (the §2.6 caps block,
   `auto_review.review_roles`, `sessions.auto_prune: false`) that the
   diff shows moved.
6. **Telemetry/onboarding consent prompt — expect it, answer
   explicitly.** 1.0.2 ships the `telemetry.shared_metrics`
   (`enabled`/`send`) consent surface plus first-touch onboarding hints;
   neither block exists in this config today, so the first interactive
   command may ask. Do not answer reflexively at the prompt: decide
   beforehand, answer deliberately, then verify the resulting block in
   `config.yaml` matches the decision (both keys move together).
7. **Start services and smoke the interpreter:**
   ```bash
   ~/.hermes/hermes-agent/venv/bin/python -V          # Python 3.14.x
   ~/.hermes/hermes-agent/venv/bin/python -c "import hermes_cli"
   ```
   then bootstrap the gateway/API/daemon jobs again and continue to §2.5
   BEFORE §2.6.

**py3.14 behaviour notes (measured today, still law at 1.0.2).** The
runtime venv carries NO `litellm` and NO `uvx` package — by design: model
traffic goes through the fleet's LiteLLM proxy service, and `uv`/`uvx` are
the separate Homebrew binaries on PATH (today `uv 0.13.12`), not venv
packages. Nothing here may "restore" a litellm into this venv. What 3.14
does change: (a) any `uvx`-spawned stdio server resolves its own deps in
its own cache — after the rebuild, confirm one cold spawn of an MCP
server still succeeds before declaring the gateway healthy, because a
package with no cp314 wheel builds from sdist on that first spawn; (b)
extras deliberately marked away from 3.14 (e.g.
`neutts[all]; python_version < '3.14'`) stay off the step-4 restore list
— they failed the 0.23 rebuild for the same reason and nothing
regressed.

### 2.5 memori SDK on EVERY env — the sweep, plus the runtime venv BY HAND

```bash
python3 hscc-bootstrap/ensure_memori_sdk.py           # report (JSON) what is missing
python3 hscc-bootstrap/ensure_memori_sdk.py --apply   # install where missing
```

**Coverage, verified against the script today:** `ensure_memori_sdk.py`
globs `installs/*/environments/*/venv/bin/python` under the Hermes root —
current **and** side generations, excluding install roots marked
`test-environment` (Hermes's own CI/test checkouts). That is its ENTIRE
surface: it does **not** touch the runtime `venv/` under
`~/.hermes/hermes-agent`. The earlier claim in this doc that it "walks …
plus the runtime venv" was wrong — an env rebuilt under §2.4 gets NO
memori from this script. The managed envs still matter: the gateway
REPLs and worker sessions run from `installs/*/environments/*/venv`, so
one missed env = "Memori SDK dependency missing" on every session that
lands there. The pins are installed `--no-deps` by design (memori's
`protobuf<6` pin conflicts with the 1.0.2 lock's `protobuf==6.33.6`; the
local BYODB path never imports protobuf).

**Post-2.4 step — the runtime venv, explicitly.** After the venv rebuild,
install the same pins into it (step 4 of §2.4 already put them there —
this is the verification, and the standalone command if §2.4's restore
was skipped) and smoke the exact import the provider does at boot:

```bash
uv pip install --python ~/.hermes/hermes-agent/venv/bin/python --no-deps \
  memori==3.3.6 faiss-cpu==1.16.0 grpcio==1.85.3 pyfiglet==1.0.4
~/.hermes/hermes-agent/venv/bin/python -c "import memori.embeddings"   # exit 0 = smoke green
```

(These are exactly `PINS` from `ensure_memori_sdk.py`; sqlalchemy stays
at whatever §2.4 step 4 installed.) The gateway plist and the hscc-api
serve watchdog both run from this interpreter — a smoke failure here is
a fleet-wide memory outage, not a per-session one.

**Sweep EVERY env, every time.** Managed envs appear outside this
plan's control — one landed today at 13:11 with no memori, found only by
running the report. So the rebuild checklist closes with a full sweep:
run the `--apply` form above, then the report form again, and require
zero `missing` across EVERY entry under `installs/*/environments/*`
(current and side generations) **plus** the post-2.4 runtime-venv smoke
above — a sweep that predates the newest env proves nothing.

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
