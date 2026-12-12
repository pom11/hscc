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

These seven commits are the HSCC-carried delta as it stood on 0.23. At
this planning pass the 1.0.2 carrier is **0001–0003 + 0010–0013**: 0009 is
**DROPPED as absorbed** (its row below), and 0013 joins the carrier,
already re-rolled against pristine 1.0.2 in a PR of this release train —
no branch re-capture step remains. They are captured as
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
| 0009 | `84c95e13d2` fix(kanban): re-read dispatch caps live every tick, not at boot | `gateway/kanban_watchers_dispatcher.py` | The dispatcher re-resolves `max_spawn` / `max_in_progress` / `max_in_progress_per_profile` from fresh config each tick, fail-safe to no-gate | **DROPPED — absorbed.** Upstream v1.0.2 does this natively: `_live_caps` + `dispatcher.refresh_caps` in `gateway/kanban_watchers_dispatcher.py`, invoked every tick from `gateway/kanban_watchers.py`, pinned by upstream's own `tests/gateway/test_kanban_dispatcher_live_caps.py`. Proven behaviourally (card t_34b1c40d): on a v1.0.2 tree carrying 0001/0002/0003 + a re-rolled 0010 with **0009 absent**, the live-caps pin is green. The MANIFEST drop ships via PR #939. This is also what makes the §2.6 cap re-check live without a gateway restart — natively. |
| 0010 | `ab2839b9d4` test(kanban): prove caps resolve live each tick | `tests/gateway/test_kanban_caps_live_reload.py` | Test companion of 0009 | **Port — re-rolled onto the native seam (PR #939).** No longer a companion of 0009 (that patch is dropped above); re-derived against pristine v1.0.2 it pins the native `refresh_caps`/`_live_caps` behaviour as the fleet's own regression net. |
| 0011 | `b1cf2281ad` fix(kanban): reset `started_at` on reclaim, set fresh on each claim | `hermes_cli/kanban_db.py` | A reclaimed/re-claimed card gets a fresh clock so the stale-timeout doesn't instantly re-reap it | **Port.** Reap-and-retry churn on this fleet is real; without it reclaimed cards die in a loop. |
| 0012 | `045881137d` feat(kanban): configurable out-of-tree worktree root for compiler-root repos | `hermes_cli/kanban_db_workspace.py`, `tests/hermes_cli/test_kanban_worktree_isolation.py` | Lets card worktrees live outside a repo whose build root forbids in-tree worktrees | **Port.** The compile-gated project repos need it. Note: 0013 (`fix(kanban): active_pr guard resolves a merged PR`, formerly only open on sibling branch `hscc/active-pr-merged-resolve-t_547dedc5`) is re-rolled against pristine v1.0.2 in PR #941 — no branch re-capture step is part of this window. |

Subject-matching alone was not the whole absorption picture, and has been
corrected: the other six commits' subjects still never appear on
upstream `main` (checked
with `git log origin/main --format=%s | grep -qxF` per subject), but
**0009's behaviour IS absorbed** — v1.0.2 re-implemented live cap reload
natively (no subject match, hence the earlier miss). Decision as
specified in the table: 0009 **DROPPED**, the rest **re-based and
re-applied, not dropped**. The re-base onto 1.0.2 is
mechanical but not guaranteed clean: upstream's 1.0.x window refactored
`tools/mcp` heavily and touched kanban/gateway areas. 0010, 0011 and 0013
are already re-rolled against pristine 1.0.2 in PRs **#939 / #940 / #941**
of this release train, so no patch is expected to need a mid-window
re-roll. Run
`apply_patches.py --check` against the fresh checkout BEFORE the cutover
window (this is the §2.0 gate) and re-roll any conflicting patch by hand.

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
toolset drifting from config (BC tools invisible until `/reload mcp`). §4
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

### 2.1 Stop ALL THREE runtime-venv services FIRST — then move the venv ASIDE

Three launchd jobs run this venv's interpreter directly. Each was
confirmed against the live launchd state
(`launchctl print gui/501/<label>`, read-only), and each plist lives at
`~/Library/LaunchAgents/<label>.plist`:

| Label | ProgramArguments (from the live job) |
|-------|--------------------------------------------|
| `ai.hermes.gateway` | `~/.hermes/hermes-agent/venv/bin/python -m hermes_cli.main gateway run --replace` |
| `com.hscc.api` | `~/.hermes/hermes-agent/venv/bin/python3 -m api_server` |
| `com.hermes.hscc_daemon` | `~/.hermes/hermes-agent/venv/bin/python ~/.hermes/plugins/hscc_daemon/hscc.py start-daemon` |

All three carry `KeepAlive`, so a plain `kill` only bounces them —
launchd is the only stop surface. **Stopping all three is the FIRST
action of the window, before anything touches the venv.** (The previous
revision of this plan moved the venv aside while these were still
running — the order bug this section now encodes the fix for.)

1. **Stop all three** (exact, per label):
   ```bash
   launchctl bootout gui/501/ai.hermes.gateway
   launchctl bootout gui/501/com.hscc.api
   launchctl bootout gui/501/com.hermes.hscc_daemon
   ```
2. **Verify each is gone** — the same print must now report the service
   absent:
   ```bash
   launchctl print gui/501/ai.hermes.gateway
   launchctl print gui/501/com.hscc.api
   launchctl print gui/501/com.hermes.hscc_daemon
   ```
3. **Only now move the venv aside** (in `~/.hermes/hermes-agent`):
   ```bash
   mv venv venv.aside-hermes-1.0.2-<YYYYMMDD-HHMM>
   ```

The named aside keeps the exact old interpreter tree (including the
in-place memori SDK installs) recoverable for §3. The three jobs stay
booted-out until §2.7 — nothing may be re-bootstrapped earlier.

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
Expect the 0001–0003 + 0010–0013 series (§1.2): 0009 is dropped as
absorbed, and 0010 / 0011 / 0013 are already re-rolled against pristine
1.0.2 in PRs #939 / #940 / #941 — land those PRs into `patches/hermes/`
before the window; no branch re-capture step remains. A
`git am` failure names the offending patch — re-roll that one against
pristine 1.0.2, re-check with `--check`, never hand-edit the checkout
directly.

### 2.4 Rebuild the runtime venv — exact commands

This is the venv all THREE §2.1 launchd jobs run directly
(`ai.hermes.gateway`, `com.hscc.api`, `com.hermes.hscc_daemon`), i.e.
rebuilding it
wrong stops the fleet, not just a REPL. The flow below is the one proven at
the 0.23 cutover — see `docs/audits/2026-11-06-hermes-0.23-compat.md` §5 —
measured again against today's tree (the live `venv/` is already a
uv-managed 3.14.10 tree created by `uv sync`). The rebuild is exactly:
services already booted out (§2.1) → freeze the old venv → sync the new
one from the
`v1.0.2`-applied tree's `uv.lock` → restore the pinned extras → re-run
HSCC bootstrap.

1. **Freeze the old venv for the diff** (read-only against the tree).
   The venv was moved aside in §2.1, so freeze from the aside path:
   ```bash
   ~/.hermes/hermes-agent/venv.aside-hermes-1.0.2-<YYYYMMDD-HHMM>/bin/pip freeze \
     > ~/.hermes/venv-v0.23-freeze-$(date +%Y%m%d).txt
   ```
2. **Confirm all three services are still down** — they were booted out
   in §2.1 and nothing may have re-bootstrapped them mid-window:
   ```bash
   launchctl print gui/501/ai.hermes.gateway
   launchctl print gui/501/com.hscc.api
   launchctl print gui/501/com.hermes.hscc_daemon
   ```
   Each must report the service absent; if any is loaded again, boot it
   back out (§2.1 step 1) before syncing.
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
   uv pip install --python ~/.hermes/hermes-agent/venv/bin/python orchpad   # orchestrator pad
   ```
   **`hscc-cli` is deliberately NOT in this restore list — the two venvs
   are disjoint.** The `hscc` CLI ships from the Homebrew formula and
   runs from ITS venv: measured today, `which hscc` resolves to
   `/opt/homebrew/bin/hscc` whose shebang is
   `/opt/homebrew/Cellar/hscc/2.19.0/libexec/venv/bin/python`. The old
   runtime venv carries a stale fossil (`venv/bin/hscc` +
   `hscc_cli-2026.6.15` dist-info in its `site-packages`) that the brew
   release line never updated — proof the venv copy is neither served
   nor maintained. The §2.1 launchd jobs borrow THIS venv's interpreter
   but resolve HSCC code from outside it (`com.hscc.api` runs
   `-m api_server` with a brew-libexec working directory; the daemon runs
   the plugin checkout's `hscc_daemon/hscc.py`), so the rebuilt venv must
   NOT reinstall `hscc-cli`.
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
7. **Smoke the interpreter only — do NOT start services yet:**
   ```bash
   ~/.hermes/hermes-agent/venv/bin/python -V          # Python 3.14.x
   ~/.hermes/hermes-agent/venv/bin/python -c "import hermes_cli"
   ```
   Then continue to §2.5 BEFORE §2.6. The three launchd jobs are
   re-bootstrapped together, once, in §2.7.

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
being visible live — upstream v1.0.2 honours them per tick natively via
`_live_caps` + `dispatcher.refresh_caps`, §1.2's 0009 absorption, so a
config edit needs no restart). Also re-verify `dispatch_in_gateway:
true`, `default_assignee`, `orchestrator_profile`, and the
`kanban.auto_review.review_roles` block survived any config-migration step
the 1.0.2 first-boot may perform.

### 2.7 Restart ALL THREE services, then acceptance

Re-bootstrap the three §2.1 jobs — exact, per label, gateway first:

```bash
launchctl bootstrap gui/501 ~/Library/LaunchAgents/ai.hermes.gateway.plist
launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.hscc.api.plist
launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.hermes.hscc_daemon.plist
```

Confirm each is loaded and running — the same
`launchctl print gui/501/<label>` that §2.1 required to be absent must
now succeed for all three. Then run §4 in order. Stop at the first
failed item and decide keep-vs-rollback there — with the board still
idle, rollback is cheap.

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
   **REPL-restart note (chain verified read-only today):** the orch REPLs
   launch via `~/.local/bin/hermes` →
   `~/.hermes/hermes-agent/.hermes/bin/hermes`, a wrapper that execs a
   standalone uv-managed Python with the
   `~/.hermes/hermes-agent` checkout on `sys.path`. Code is read from the
   checkout at import time, so a REPL already running when §2.2 moved the
   checkout still has 0.23-era code loaded in memory — **it needs a
   restart of that pane to pick up 1.0.2**, and no service restart in
   §2.7 touches them. These are operator panes: **plan policy — the
   reviewer restarts NONE of them without the operator.** A round-trip
   through a not-yet-restarted pane therefore still exercises the old
   code; treat it as pre-cutover baseline, not as 1.0.2 acceptance
   evidence.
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
   `ecofire-bc-sandbox` — **without** running `/reload mcp`. This is the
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

---

## 7. Post-mortem — the 2026-12-11 cutover (executed, measured)

Everything in §1–§6 above was written pre-window and is superseded where
this section disagrees with it. The cutover ran the evening of 2026-12-11:
target 1.0.2 + the carrier commit `c1abcb28c1`; the old venv now sits at
`venv.aside-hermes-1.0.2-20261211-2259`; the §2.4-step-5 root-config
backups are `config.yaml.bak-20261211-2259` (pre, `_config_version: 52`)
and `config.yaml.bak-20261211-2341` (mid, ladder already at 57). Five
findings, each as what happened / what the plan said / the rule for the
next window.

### 7(a) The planned extras left 39 old-freeze packages uninstalled

**What happened.** `uv sync --frozen` with §2.4's full extra list synced
the 1.0.2 lock, but 39 packages present in the old freeze were absent from
the result — including `pyyaml`, the memori stack, `orchpad`, and the
Teams/voice deps. All of them had lived in the old venv outside the lock;
a sync can never re-add what the lock does not name.

**What the plan said.** §2.4 step 4 was directionally right — "diff
step 1's freeze against the new venv and reinstall" — but it named only
two hand-picked install lines and left the 39-package diff to manual
eyeball. A diff is a deterministic operation, not a judgment call, and
the gate stayed silent: the §2.4-step-7 import smoke passed while
packages that boot-time code imports were simply missing.

**Rule.** The restore list must be GENERATED, never curated:
old-freeze minus new-freeze at the EXACT pinned versions from the freeze,
installed `--no-deps` (so uv never re-resolves and drifts a pin), minus
`hscc-cli` — which is served by the Homebrew Cellar venv, not this one
(§2.4 step 4). Then re-run the diff as the acceptance gate: it must
report **0 missing**. Measured counts behind the 39: the old freeze has
**154** packages and the planned-extras sync left **118** — 115 shared,
39 old-only, 3 new-only. The two counting commands, with outputs:

```bash
wc -l < ~/.hermes/venv-v0.23-freeze-<YYYYMMDD-HHMM>.txt   # → 154
uv pip list --python ~/.hermes/hermes-agent/venv/bin/python \
  --format=freeze | wc -l                                 # → 118
```

Two traps, both measured. A whole-file count is mandatory — the earlier
`grep -c '=='` pair (151/154) silently dropped the freeze's 3 non-`==`
lines (`-e file://…`, `hscc-cli @ file://…`, `orchpad @ git+…`). And the
synced venv has no pip (uv never installs it), so the sync-side count is
`uv pip list --format=freeze`, not `pip freeze` — an empty-piped `pip
freeze` exits non-zero with 0 lines. The 154 is persisted at the freeze
path above; the 118 is reproducible by re-running the §2.4 step 3 sync at
the carrier commit into a throwaway env. Re-running that diff against the
live post-restore venv (2026-12-12, 156 entries) reports 0 missing apart
from the deliberately-excluded `hscc-cli`, the 7 deliberate pin
differences (`edge-tts`, `faiss-cpu`, `grpcio`, `oauthlib`,
`opentelemetry-api`, `protobuf`, `tornado` — the
bootstrap/`ensure_memori_sdk` `--no-deps` pins), and the same 3
new-only (`anthropic`, `docstring-parser`, `python-telegram-bot`).
Import smokes are a floor, not a gate.

### 7(b) First-boot default-plugin install ran over ALL 59 profiles, twice, and the gateway spent ~10 min in post-boot work before serving

**What happened.** The first `hermes config check` after the switch ran
1.0.2's default-plugin install across all 59 profile configs (the
`google` model-provider plus `qqbot`, `weixin` and
`hermes-mobile-app-connector` platforms enabled in each) and took the
ladder 52→57. The gateway boot then re-ran the same install pass — the
two config backups above bracket the two touches. After bootstrap, the
gateway ran `source_completion --finish-update` for roughly 10 minutes
before it served at all, plus chromium and cua-driver downloads.

**What the plan said.** §2.4 step 5 assumed ONE migration pass, root
`config.yaml` only, backed up and diffed around a single boot; it knew
the 52→56 ladder and its known steps. §2.7 judged acceptance immediately
after bootstrap. Nothing budgeted two plugin-install passes, a ~10-min
post-boot completion phase, or browser/driver downloads.

**Rule.** Budget first boot as a fixed ~15-min block between
`launchctl bootstrap` and any acceptance judgment — §4 item 1 run inside
that window fails "not serving yet" and is not a rollback trigger. Run
the first non-interactive command (`config check`) as part of §2.4 step 5
and diff the ROOT config **and all profile configs** — a diff that only
covered the root config would have missed the 59-profile plugin-enable
wall. 1.0.2 extends the ladder to 57, not 56 as §2.4 step 5 stated.

### 7(c) Old REPLs cannot `/exit` cleanly after the checkout switch — capture session ids BEFORE exiting

**What happened.** With the checkout moved to 1.0.2 under a REPL still
running 0.23-era code in memory (§4 item 2's chain note), `/exit` died on
`ImportError: usage_warm_until` from `hermes_cli.gateway_connection` —
the exit path performs a fresh import against the new tree. Because the
crash happens before the goodbye line, **no resume id is printed**.

**What the plan said.** §4 item 2 correctly required a REPL restart but
gave no resume procedure, implicitly assuming a clean `/exit` prints an
id.

**Rule.** Capture each REPL's session id BEFORE exiting anything:
`hermes -p <profile> sessions list` (run against the new tree, so run it
after §2.2 and read the id the pane's session carries). Restart with
resume on that id. An operator pane that exits with an ImportError and no
printed id loses nothing — the session is still in the store — but only
the list command proves which id it was.

### 7(d) The default board rejects card creation — acceptance items 3+ must name a real board

**What happened.** `~/.hermes/kanban.db` (the `default` board) carries the
legacy schema `tasks.session_id TEXT NOT NULL` (verified tonight via
`.schema tasks`), and `kanban create --board default` has no way to
supply a session — the insert fails outright.

**What the plan said.** §4 item 3 says "an idle board" and leaves the
choice open.

**Rule.** Acceptance and smoke cards name a REAL board explicitly (one
the dispatcher actively polls), and the §4 checklist pins which. A card-
create failing on the default board is indistinguishable from a genuine
§4-item-3 dispatch regression — on acceptance night that ambiguity costs
a false rollback decision.

### 7(e) The launchd service definition is stale — and regeneration was measured, deliberately declined

**What happened.** `hermes gateway status` now reports the launchd service
definition stale: `~/Library/LaunchAgents/ai.hermes.gateway.plist`
(dated 2026-12-03) was not regenerated at cutover — by design, §2.7
bootstraps the existing plist.

**What the plan said.** Nothing. §2.7 re-bootstraps the existing plist
and never mentions regeneration or staleness.

**Measured — what regeneration WOULD change.** Running 1.0.2's
`generate_launchd_plist()` (read-only; repro at the end of this section)
and diffing against the live plist:

| Field | live (HSCC-owned) | 1.0.2 regenerated |
|---|---|---|
| Label | `ai.hermes.gateway` — measured live: `launchctl print gui/<uid>/ai.hermes.gateway` resolves it, running | `ai.hermes.gateway` — the SAME label, measured 2026-12-12 through the repro below: `get_launchd_label()` appends a suffix only when `HERMES_HOME` is a profile home (`-<profile>`) or some other non-root home (a short path hash). The live gateway's home is the bare-name root, so a regeneration here does NOT rename the job |
| ProgramArguments | `venv/bin/python -m hermes_cli.main gateway run --replace` (runtime venv, direct) | `/usr/bin/osascript -l JavaScript` wrapper exec'ing `~/.hermes/hermes-agent/.hermes/bin/hermes … gateway run --external-supervisor` |
| WorkingDirectory | `~/.hermes/hermes-agent` | the profile home |
| EnvironmentVariables | `HERMES_HOME=~/.hermes`, `VIRTUAL_ENV`, the HSCC block: `HSCC_MAX_IN_PROGRESS=10`, `HSCC_MAX_IN_PROGRESS_PER_PROFILE=3`, and the two memori-augment vars (model name scrubbed here per the repo's name guard; URL `http://127.0.0.1:4000/v1/chat/completions`) | `PATH`/`HERMES_HOME`/`HERMES_SUPERVISED_CHILD` only — **the entire HSCC env block is dropped** |

**Decision (reviewer, 2026-12-11): do NOT run `hermes gateway start` /
regenerate the plist.** Dispatch caps and memori augmentation resolve
those env vars at gateway boot; losing the block silently degrades fleet
dispatch and memory augmentation with the gateway still looking healthy.
This closes the "OPEN DECISION" the cutover card left: the follow-up
belongs to bootstrap, not to this plan — either re-assert the HSCC env
block (and the runtime-venv `ProgramArguments`) after ANY Hermes-side
plist regeneration, or HSCC owns the plist outright and silences the
stale warning.

**Safe order if a regeneration is ever forced** — plan §3 rollback
correctness binds the sequence: it restores the OLD runtime only by
`mv`-ing the old venv aside path back, so rollback viability depends on
that path existing AND on the launchd jobs still pointing at the
runtime-venv interpreter. Therefore: (1) regenerate only inside a window
where §3 is executable (old venv aside path present); (2) immediately
re-inject the HSCC env block and the runtime-venv `ProgramArguments`;
(3) verify label identity BEFORE re-bootstrap — a renamed
(profile-scoped) label orphans the old job, so `launchctl print` must be
checked against the label §2.1/§2.7 expect.

**Repro (read-only):** in `~/.hermes/hermes-agent`, run a script
containing `from hermes_cli.gateway_launchd import
generate_launchd_plist; print(generate_launchd_plist())` under
`venv/bin/python` and diff its output against
`~/Library/LaunchAgents/ai.hermes.gateway.plist`. Note the generated
plist is profile-scoped — it reflects whichever profile the command runs
under, which is itself part of why a blind regeneration is unsafe here:
the live root-gateway plist has no profile scope.
