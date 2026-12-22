# PR #991 runtime bump — hermes-agent v1.0.2 → v1.0.8 (verification + runbook)

Task t_c5942548 · backend-engineer · 2026-12-22
Recovery manifest (authoritative for refs/rollback): `~/.hscc/_recovery-pr991-20261222-192544/`

## What the PR is

Single-file lock bump `hscc-bootstrap/runtime-versions.json`: hermes-agent
`v1.0.2 → v1.0.8` (upstream tag `23d9d59566e`, **6522 commits** from v1.0.2 — the
full stream, not a point patch). sparkrun unchanged (`v0.4.2`).

## What is verified (pre-bump, this run)

| item | result |
|---|---|
| Recovery refs pushed | hermes fork `backup+recover/pr991-pre-hermes-20261222-192544` @ `5a3017ab22d`; hscc origin `backup+recover/pr991-pre-hscc-20261222-192544` @ `02bf925f7c` |
| `hscc verify` | all checks passed (2 benign unverified: proxy_watchdog, unreleased_commits) |
| :4000 real completion | `worker-model` answered `PR991 BASELINE OK` in 10.1 s |
| 6 component legs on current runtime | see baseline result appended below |
| Rebase conflict surface | 3 files (manifest §3) |

The carried branch `hscc-v1.0.2` was **local-only** (never on the fork) — the
pushed backup ref is now its only remote copy. Do not delete it.

## The upgrade is a HUMAN step — why

`hermes update` is gate-classified dangerous for unattended runs
(“restarts gateway, kills running agents”); it was raw-blocked from this worker
session at 19:26. Beyond the gate: the gateway and every worker import this
checkout — an agent upgrading it cuts its own control plane mid-upgrade
(prerecorded 0.17 `rm -rf` incident). Run everything below from a clean
**external** terminal (not from an agent). Expect in-flight agent work to die;
the dispatcher reaps and re-queues cards.

## Critical: the runtime is a CARRIED branch, not a channel install

`~/.hermes/hermes-agent` is on `hscc-v1.0.2` = tag + **8 carried hscc commits**
(kanban: review pairing, auto_review policy, worktree-root config, started_at
reset, active_pr merge resolve, assignee rewrite, caps-live test, worker-startup
fatal reason). A plain `hermes update` targets the release channel and moves the
checkout **off** the carried branch — silently dropping the 8 commits, the same
failure class as the sparkrun `git checkout main` balancer-drop. So: **rebase
first, then deps-sync — do NOT let the updater pick the branch.**

## Upgrade runbook (external shell)

```bash
# 0. preview only (read-only):
hermes update --check

# 1. clean the working tree (one deleted tracked file is pending):
git -C ~/.hermes/hermes-agent checkout -- contributors/

# 2. cut the new carried branch and rebase the 8 commits onto v1.0.8:
git -C ~/.hermes/hermes-agent branch hscc-v1.0.8 hscc-v1.0.2
git -C ~/.hermes/hermes-agent checkout hscc-v1.0.8
git -C ~/.hermes/hermes-agent rebase --onto v1.0.8 v1.0.2
#   conflicts expected only in: gateway/session_kanban.py,
#   hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py
#   (upstream rewrote the kanban surface too — re-verify each carried
#   commit's intent survives; `git log v1.0.2..v1.0.8 --oneline -- <file>`)

# 3. re-sync the venv to the new tree (uv-built venv, uv.lock tracked):
cd ~/.hermes/hermes-agent && uv sync
#   (NOT bare `hermes update` — see branch-drop warning above;
#    if it insists, run it AFTER step 2 so the target branch is the current one)

# 4. restart the gateway + hscc daemon via the normal path; confirm
#    `hermes --version` reports v1.0.8+8 on hscc-v1.0.8.

# 5. re-bootstrap HSCC (pull the source root FIRST — ~/dev/hscc was stale at
#    capture time; a brew tree is fine):
git -C ~/dev/hscc pull --ff-only
~/dev/hscc/hscc-bootstrap/bootstrap.sh --yes
#   watch the patch stage: “hermes patches applied” vs
#   “already patched, or upstream drifted” — after v1.0.8 the curated
#   kanban-review patches may be upstreamed (that line is expected, not an error).

# 6. component legs (card roster; runner = hermes venv python):
cd ~/dev/hscc && HSCC_TEST_LEGS="hscc-bootstrap hscc-commands hscc-roles \
  hscc-cluster hscc_daemon sparkrun-hermes" bash scripts/run_tests.sh

# 7. live checks:
hscc verify                     # every stream row quiet
curl -s http://127.0.0.1:4000/v1/models                    # proxy up
# + one real completion through :4000, a slash command in a served pane,
#   and the multiplex served profiles answering (card step 5).
```

Green → merge #991 (human reviewer). Red → rollback commands in
`~/.hscc/_recovery-pr991-20261222-192544/recovery-manifest.txt` §4.

## Baseline leg results (pre-bump, on the v1.0.2 runtime — the known-good the post-bump run must match)

`LEGS_EXIT=0`, 20.6 min wall (parallel=2). 10,051 passed / 4 skipped / 0 failed:

| leg | result |
|---|---|
| hscc-bootstrap | 1829 passed (4:07) rc=0 |
| hscc-commands | 121 passed (0.45s) rc=0 |
| hscc-roles | 636 passed (8.40s) rc=0 |
| hscc-cluster | 1430 passed, 3 skipped (54s) rc=0 |
| hscc_daemon | 5988 passed, 1 skipped, 9 deselected (9:41) rc=0 |
| sparkrun-hermes | 47 passed (4.13s) rc=0 |

Log: `$TMPDIR/pr991-baseline-legs.log` (leg sub-logs `/tmp/hscc-legs-*`).
