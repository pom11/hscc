# Daemon config — every `HSCC_` setting the daemon reads

The daemon plane reads roughly a hundred environment settings by name. Half of
them were, until recently, un-nameable from the outside: no page said what they
were for, what they defaulted to, or where to set them so the *installed*
service actually saw them. This page is that inventory, and
`hscc_daemon/tests/test_daemon_config_docs_t_21c9f2a1.py` is the law: the
table rows and the code must name exactly the same set, so a new setting
without a line here is red, and a line whose setting left the code is red too.

Scope: every `HSCC_` string literal that appears in a top-level
`hscc_daemon/*.py` module (the same non-recursive walk the guard-env law test
uses — `*.py` under the package root, `tests/` excluded). Settings consumed
only by install-time shell scripts or by sibling trees are listed as
appendices, in prose, so the enforced table stays exactly the daemon plane.

## Two classes of reader

**Numeric guard settings** go through `hscc_daemon/guard_env.py`
(`guard_env.read_int` / `read_float`). The semantics are the finding-8 law
(audit 2026-12-28): a bad value — unparseable, fractional for `read_int`, or
non-finite (`nan`/`inf`) — keeps the default and logs ONE `WARN` naming the
setting and the rejected text. It never raises at import, so one mistyped
plist value cannot crash-loop the daemon.

**Plain string settings** — paths, tokens, kill-switches, comma lists — are
read with `os.environ.get` at use time. Empty or unset means "use the
default"; there is no shared validation layer under them, so each row's
default column is the contract.

A value that parses fine but is semantically wrong (a minutes number typed
into a seconds knob) is not any reader's job to catch — every seconds column
below says which unit it expects.

## How to set a value so the installed daemon sees it

launchd gives a job the environment written into its plist at load time; it
does NOT inherit your shell. There is **no runtime "set one setting" command**
today — no env-file loader, no `hscc daemon env set` verb (the smallest
proposal for one lives in the trail of PR
"docs: ops/daemon-config.md", card t_21c9f2a1, not in code). What exists:

- **launchd job (the blessed install).** The installed
  `~/Library/LaunchAgents/com.hermes.hscc_daemon.plist` is a GENERATED file —
  its header says do not edit the installed copy, and the next
  `launchd-setup.sh` run would overwrite your edit anyway. The mechanism is:
  edit the EnvironmentVariables dict of the source template,
  `hscc_daemon/com.hermes.hscc_daemon.plist.template` (one
  `<key>NAME</key><string>value</string>` pair per setting), then re-run
  `./launchd-setup.sh force` from `hscc_daemon/` — it renders the template
  over the installed plist, `launchctl bootout`s the old job and bootstraps
  the new one. `./launchd-setup.sh render-only` prints the render without
  touching launchd. One key has a shortcut: `TMUX_TMPDIR` is injected by the
  installer when the *installing shell* exports it (the
  `__TMUX_ENV__` placeholder), so for that one the blessed path is
  `export TMUX_TMPDIR=… && ./launchd-setup.sh force`, not a template edit.
- **The other emitter.** `hscc_daemon/install.py` writes the same plist
  label through `generate_plist()` (and a systemd user unit through
  `generate_systemd_unit()`), emitting only `PATH`/`PYTHONPATH`
  (`HOME` where templated). To set daemon settings on that path, add them to
  the template dicts (`PLIST_CONTENT`, `SYSTEMD_UNIT_CONTENT`, one
  `Environment=NAME=value` line per setting for systemd) and re-run
  install. systemd additionally supports `EnvironmentFile=`, which this
  emitter does not wire — nothing reads a daemon env file on either path.
- **Foreground runs** (`python -m hscc_daemon start-daemon`, gate legs,
  rigs): plain `export NAME=value` in the shell before launch. This is also
  the only way the per-call readers below (`HSCC_RESUME_CONFIRM_BUDGET`,
  `HSCC_KANBAN_PAUSE_STATE`, …) pick up a one-off value.

Numeric columns below print the literal the code passes as the default; the
law test compares them against the AST, so a drifted row is red.

## Core paths and state roots

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_HOME` | `~/.hscc` | The hscc state root — alert store, kanban/notify CLI, board pin, merge-queue and node-pause readers all resolve this first. |
| `HSCC_DIR` | `~/.hscc` | Second root knob for the wake-log and merge-queue readers, resolved after `HSCC_HOME`. Deliberately NOT a relocation for the cron-watcher ledger: its writers do not follow it (see `cron_watchers.py` t_adb66608 block), which is why one root stays one root. |
| `HSCC_PYBIN` | unset | Preferred interpreter baked into a generated plist / systemd unit at install time; skipped when missing or non-executable, then the hermes venv, then PATH pythons. |
| `HSCC_BOOTSTRAP_SH` | unset | Points the bootstrap-script lookup in `hscc.py` at a named script, checked before discovery (tests + custom installs). |
| `HSCC_SPARKRUN_BIN` | unset (PATH) | Pins the sparkrun CLI every fleet read shells out to — hermetic runs and non-standard installs. |
| `HSCC_KANBAN_PAUSE_STATE` | `~/.hscc/state/kanban_paused.json` | Where the kanban-pause record lives; the pause stream and its CLI readers share this one path. |
| `HSCC_MEMORI_DB_PATH` | unset (profile config) | Explicit path to a memori BYODB sqlite for the memory-capture stream. |
| `HSCC_LOCAL_REQUIRE` | empty | Comma list of local services whose ABSENCE fails health. Empty means every missing local service is informational only. |

## Fleet reads and worker auto-heal (`health.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_KEEPALIVE_NODES` | empty | Extra IPs (comma/space separated) always treated as fleet members when `serving.json` is absent, so keepalive probes still reach the fleet. |
| `HSCC_FLEET_STALE_LOST_AFTER_S` | 300.0 | How long (s) a stale fleet read may stand before a lost-member verdict is allowed to fire. |
| `HSCC_FLEET_LOST_AFTER_CONSECUTIVE_FAILURES` | 3 | Consecutive failed fleet reads before the fleet counts as lost (one blip is not an outage). |
| `HSCC_SPARKRUN_STATUS_TIMEOUT` | 40 | Whole-cluster sparkrun status query budget, in seconds. |
| `HSCC_SPARKRUN_SWEEP_HOST_TIMEOUT` | 10 | Per-host budget inside the status sweep, in seconds. |
| `HSCC_WORKER_AUTOHEAL_DEBOUNCE` | 3 | Consecutive unhealthy samples before a worker is auto-healed. |
| `HSCC_WORKER_AUTOHEAL_COOLDOWN_MINUTES` | 10 | Minimum gap between two auto-heals of the same worker. |
| `HSCC_WORKER_AUTOHEAL_LOAD_GRACE` | 1200 | Seconds of post-boot/load grace in which auto-heal abstains — load alone is not a wedged worker. |

## Engine-wedge guard (`health.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_ENGINE_WEDGE_THRESHOLD` | 2 | Consecutive slow/failed engine probes before a wedge is declared. |
| `HSCC_ENGINE_WEDGE_TIMEOUT` | 10 | Probe request timeout, seconds. |
| `HSCC_ENGINE_WEDGE_MAX_TOKENS` | 40 | `max_tokens` ceiling for the probe generation — the probe must stay a ping, not a poem. |
| `HSCC_ENGINE_WEDGE_BUSY_CHECK_TIMEOUT` | 2 | Budget (s) for the "is it actually busy" side-check. |
| `HSCC_ENGINE_WEDGE_INCONCLUSIVE_THRESHOLD` | 3 | Consecutive inconclusive busy checks before the wedge call stands. |
| `HSCC_ENGINE_WEDGE_LOAD_GRACE` | 240 | Seconds of load grace in which the guard abstains. |
| `HSCC_ENGINE_WEDGE_PROBE_SHARE_TTL` | 20 | Seconds a fresh probe result may be shared between ticks; an explicit operator request always probes fresh. |

## Proxy (`:4000` worker relay)

The relaunch/stall/TCC guards live in `health.py`; the stall probe has its own
module (`proxy_stall.py`), the log archiver its own (`proxy_log_archive.py`).

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_PROXY_PORT` | 4000 | The worker-proxy port — the address every proxy read and relaunch targets (read identically by `cluster_live.py`). |
| `HSCC_PROXY_RELAUNCH_COOLDOWN_S` | 300 | Minimum gap between proxy relaunches. |
| `HSCC_PROXY_RELAUNCH_DOWN_COOLDOWN_S` | 60 | Shorter cooldown path when the port was found fully down. |
| `HSCC_PROXY_RELAUNCH_MAX_CONSECUTIVE` | 3 | Consecutive relaunches without recovery before the guard escalates instead of restarting again. |
| `HSCC_PROXY_REPAIR_VERIFY_WAIT_S` | 20.0 | Grace (s) before verifying a repair took. |
| `HSCC_PROXY_REPLAY_BIND_WAIT_S` | 120.0 | Time (s) to wait for the relay to re-bind after a replay relaunch before judging it. |
| `HSCC_PROXY_STOP_VERIFY_WAIT_S` | 15.0 | Wait (s) confirming a stop landed. |
| `HSCC_PROXY_STOP_KILL_WAIT_S` | 5.0 | Wait (s) after SIGKILL before giving up on the stop. |
| `HSCC_PROXY_COMPLETION_PROBE_TIMEOUT` | 10.0 | Timeout (s) of a completion probe against the relay. |
| `HSCC_PROXY_COMPLETION_HUNG_STREAK` | 3 | Consecutive hung completions before an action. |
| `HSCC_PROXY_SLOW_LOAD_METRICS_TIMEOUT` | 2.0 | Per-node budget (s) for the `/metrics` read in the slow-load check. |
| `HSCC_PROXY_VERDICT_HEARTBEAT_TICKS` | 30 | Ticks a healthy verdict anchor stays trusted before a fresh heartbeat is required. |
| `HSCC_PROXY_STALL_METRICS_TIMEOUT` | 3.0 | `/metrics` read budget (s) in the stall probe. |
| `HSCC_PROXY_STALL_PROBE_TIMEOUT` | 10.0 | Stall probe request timeout (s). |
| `HSCC_PROXY_STALL_SUSTAIN_S` | 120.0 | How long (s) a stall must persist before the verdict stands. |
| `HSCC_PROXY_STALL_RESTART_COOLDOWN_S` | 600.0 | Cooldown (s) between stall-triggered restarts. |
| `HSCC_PROXY_STALL_NOTIFY_COOLDOWN_S` | 1800.0 | Cooldown (s) between stall alerts. |
| `HSCC_PROXY_TCC_LOG_WINDOW_S` | 600.0 | Window (s) in which a TCC-blocked-log event still counts as live; older is a resolved incident. |
| `HSCC_PROXY_TCC_TAIL_BYTES` | 262144 | Bytes of log tail the TCC check reads. |
| `HSCC_PROXY_TCC_VERIFY_WAIT_S` | 120.0 | Wait (s) for the effect of a relaunch this check itself just issued. |
| `HSCC_PROXY_LOG_CAP_BYTES` | 67108864 | Per-file size cap before the log archiver rotates. |
| `HSCC_PROXY_LOG_KEEP` | 5 | Rotated archives kept. |

## NAS health (`health.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_NAS_MOUNT` | `/Volumes/NAS` on macOS, `/mnt/nas` elsewhere | The mount point the NAS probe checks. |
| `HSCC_NAS_PING_TIMEOUT` | 2.0 | Ping budget (s) before a NAS host counts unreachable. |
| `HSCC_NAS_PROBE_TIMEOUT` | 5.0 | Mount-read probe timeout (s). |
| `HSCC_NAS_WEDGE_BACKOFF` | 60.0 | Backoff (s) after a NAS wedge verdict before re-probing. |

## Launch guard and drift repair

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_LAUNCH_GUARD_TTL_S` | 20.0 | TTL (s) of the cached launch-status read the guard shares between checks. |
| `HSCC_LAUNCH_GUARD_ALERT_COOLDOWN_S` | 1800.0 | Cooldown (s) between launch-guard alerts. |
| `HSCC_DRIFT_REPAIR_MAX_NEVER_SERVED` | 3 | Times drift repair may act on a never-served unit inside one daemon life before it stops and reports. |
| `HSCC_DRIFT_HEAL_HOURLY_BOUND` | 3 | Hourly bound on drift heals a verify run may apply (`verify.py`). |

## Heal breaker and heal lease

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_HEAL_BREAKER_MAX` | 6 | Heals inside the window after which the breaker trips and refuses further heals. |
| `HSCC_HEAL_BREAKER_WINDOW_S` | 900.0 | Sliding window (s) the breaker counts heals in. |
| `HSCC_HEAL_BREAKER_NOTIFY_COOLDOWN_S` | 1800.0 | Cooldown (s) between trip notifications. (The retired `HSCC_HEAL_BREAKER_SUSPEND_S` is in the appendix — it is GONE, do not set it.) |
| `HSCC_HEAL_LEASE_TTL_S` | 600.0 | TTL (s) of a heal lease — the one-actor-per-target lock the healers take. |

## Dispatcher-wedge guard (`dispatcher_wedge.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_DISPATCHER_DETECT_TICKS` | 5 | Consecutive zero-spawn ticks before the dispatcher counts as wedged. |
| `HSCC_DISPATCHER_RESTART_AFTER` | 3 | Detection passes before a gateway restart is attempted. |
| `HSCC_DISPATCHER_RECOVER_CHECK_INTERVAL` | 60 | Cadence (s) of recovery re-checks. |
| `HSCC_DISPATCHER_RECOVER_COOLDOWN_SECONDS` | 1800 | Cooldown (s) between recovery attempts. |
| `HSCC_DISPATCHER_RECOVER_MAX_ATTEMPTS` | 3 | Recovery attempts before escalating. |
| `HSCC_DISPATCHER_HOLD_LOOKBACK_SECONDS` | 900 | Lookback (s) for a kanban pause/hold that EXPLAINS a zero-spawn state — an explained state must not alarm. |
| `HSCC_DISPATCHER_HOLD_NOTIFY_COOLDOWN_SECONDS` | 3600 | Notify cooldown (s) once a hold is blamed. |
| `HSCC_DISPATCHER_GATEWAY_LABEL` | `ai.hermes.gateway` | The launchd label whose liveness gates dispatcher recovery. |

## Recover guard (`recover.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_RECOVER_CHECK_INTERVAL` | 60 | Cadence (s) of the recover guard's checks. |
| `HSCC_RECOVER_CONSECUTIVE_WEDGES` | 3 | Consecutive wedge sightings before recovery acts. |
| `HSCC_RECOVER_COOLDOWN_SECONDS` | 1800 | Cooldown (s) between recovery attempts. |
| `HSCC_RECOVER_MAX_ATTEMPTS` | 3 | Attempts before the guard stops and reports. |

## Autodown (`autodown.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_AUTODOWN_PRCI_REPOS` | `pom11/hscc,pom11/ecofire,pom11/flightdeck,pom11/efsdriver` | The repos whose merged-PR CI is consulted before powering a node down. |
| `HSCC_AUTODOWN_PRCI_TTL` | 90.0 | Cache TTL (s) of a PR-CI lookup. |
| `HSCC_AUTODOWN_RECONCILE_DEBOUNCE` | 2 | Consecutive agreeing reconcile ticks before an autodown acts. |
| `HSCC_AUTODOWN_WAKE_STALL_DEBOUNCE` | 2 | Consecutive agreeing wake-stall ticks before an alert acts. |

## Merged-PR resolve pass (`merged_pr_resolve.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_MERGED_PR_RESOLVE` | on | Kill switch — `off` disables the pass entirely. |
| `HSCC_MERGED_PR_RESOLVE_DRY_RUN` | off | `1` plans and reports without touching a board. |
| `HSCC_MERGED_PR_GH_TIMEOUT` | 20 | Timeout (s) per `gh` call. |
| `HSCC_MERGED_PR_HOLD_WINDOW_SECONDS` | 86400 | Age window (s) within which a merged PR may still be resolved. |
| `HSCC_MERGED_PR_MAX_ATTEMPTS` | 3 | Attempts per PR before it is left for a human. |
| `HSCC_MERGED_PR_NOTIFY_SECONDS` | 3600 | Cooldown (s) between notifications. |

## Post-boot relaunch (`post_boot.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_POST_BOOT_RELAUNCH` | `1` | Operator off-switch — `0` disables the whole pass. |
| `HSCC_POST_BOOT_COOLDOWN_S` | 600.0 | Cooldown (s) between relaunch passes. |
| `HSCC_POST_BOOT_FETCH_TIMEOUT_S` | 45.0 | Timeout (s) of a status fetch during the pass. |
| `HSCC_POST_BOOT_MAX_ATTEMPTS` | 3 | Relaunch attempts per target. |

## Stream-silence guard (`stream_silence.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_STREAM_SILENCE_THRESHOLD_S` | 600.0 | Silence (s) on a watched stream before it is suspect. |
| `HSCC_STREAM_SILENCE_SESSION_MATCH_S` | 180.0 | Window (s) in which a live session still EXPLAINS the silence (explained silence must not alert). |
| `HSCC_STREAM_SILENCE_HEARTBEAT_FRESH_S` | 600.0 | A heartbeat fresher than this (s) counts as alive. |
| `HSCC_STREAM_SILENCE_NOTIFY_COOLDOWN_S` | 1800.0 | Cooldown (s) between silence alerts. |

## Serve lifecycle and watchdog (`lifecycle.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_NODES` | empty | Comma list of nodes the serve-lifecycle check walks when no serving record exists. |
| `HSCC_VLLM_LOAD_GRACE_MINUTES` | 20 | Minutes after a vLLM load in which "not answering yet" is not a fault. |
| `HSCC_VLLM_SERVE_VERIFY_INTERVAL_S` | 5.0 | Poll interval (s) while waiting for a serve to come up. |
| `HSCC_VLLM_SERVE_VERIFY_TIMEOUT_S` | 180.0 | Total wait (s) for a serve to verify. |
| `HSCC_WATCHDOG_BACKOFF_MINUTES` | 10 | Backoff (min) between watchdog relaunch attempts. |
| `HSCC_WATCHDOG_VERIFY_ALARM_AFTER` | 2 | Watchdog verify failures before it alarms. |

## Node-pause resume (`node_pause_exec.py`)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_RESUME_CONFIRM_BUDGET` | 900 | Seconds a manual `hscc node resume` waits for its units to confirm, tunable per call without a restart; `0` keeps ask-once, which is what the daemon stream uses. Unparseable falls back to the default. |

## Cron-watcher cadence overrides (`cron_watchers.py`)

Each watcher row has a built-in cadence its staleness verdict assumes; the env
override is for an operator who reinstalled the cron job on a REAL different
cadence and must point the window at it. Seconds.

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_DEP_WATCHER_CADENCE_S` | row default (daily) | Assumed dep-watcher cadence for the staleness verdict. |
| `HSCC_ESCALATE_CADENCE_S` | row default (15 min) | Same, escalate watcher. |
| `HSCC_ALONE_SWEEP_CADENCE_S` | row default (24 h) | Same, alone-sweep gate. |

## API surface and gate-sweep budget

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_API_URL` | unset | Default API endpoint for `notify_cli` when `--api` is omitted — a flag or this env is a complete answer, not a hint. |
| `HSCC_THEME` | auto (dark) | Palette name for themed console output; a value naming a real palette wins outright (for shells that never set `COLORTERM`), anything else falls back to detection. |
| `HSCC_LAUNCHD_PROBE` | unset | Test hook in `api_cli.py`: forces the launchd-visibility probe on. |
| `HSCC_SWEEP_BUDGET_SECONDS` | 80 | Total wall-clock budget for one API-route sweep pass (`api_route_sweep.py`); the default is the code's parent budget minus startup reserve (120 − 40) and stays one computed expression — a bad value keeps it. |

## Gate / verify plane (`verify.py` and friends — run by gates, not the launchd loop)

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_TEST_PY` | unset (running interpreter) | Interpreter a verify capture runs legs with; hermetic runs set it to control exactly which venv executes a leg. |
| `HSCC_WAKE_RECENT_S` | 86400 | "Recent" window (s) for wake-event reporting. |
| `HSCC_PRESERVE_MANIFEST` | unset | Manifest path naming artifacts verify must NOT remove. |
| `HSCC_RELEASED_PAYLOAD` | unset | Explicit path to the released payload — authoritative the same way the installed record is. |

## Disk pressure, gate holds, GPU wedge (`disk_pressure.py`, `gate_holds.py`, `gpu_low_power_wedge.py`)

The last hard-coded guard trip points (audit 2026-12-28, finding 9). Defaults
are exactly the historical values; a wrong value is refused with a WARN and
the default stands.

| Setting | Default | What it gates |
| --- | --- | --- |
| `HSCC_DISK_WARN_FREE_BYTES` | 16106128384 | Free-disk WARN watermark in bytes (15 GB): below it the `disk` stream names a `warn` episode once. |
| `HSCC_DISK_REFUSE_FREE_BYTES` | 5368709120 | Free-disk REFUSE watermark in bytes (5 GB): the dispatcher-start gate refuses new card starts below it. Read by TWO processes — the daemon surface here and hermes' dispatch gate (carrier 0019 + 0022, same name) — so set it in the gateway's environment too, or do not set it at all. |
| `HSCC_GATE_HOLD_ALERT_AFTER_S` | 21600 | How long (s) a card may sit gate-held before one keyed alert fires (6 h). The alert title names the patience actually in force. |
| `HSCC_GPU_WEDGE_UTIL_GT` | 80.0 | GPU utilisation strictly ABOVE this holds the wedge signature. |
| `HSCC_GPU_WEDGE_CLOCK_LT` | 1500.0 | GPU clock (MHz) strictly BELOW this holds the wedge signature. |
| `HSCC_GPU_WEDGE_SUSTAIN_S` | 600.0 | Seconds the AND of the two must hold, contiguously, before the wedge is confirmed. |

## Appendices (outside the enforced table, on purpose)

**Install-time schedules.** The three watcher installers under `scripts/`
read `HSCC_DEP_WATCHER_SCHEDULE` (default `0 8 * * *`),
`HSCC_ESCALATE_SCHEDULE` (default `*/15 * * * *`) and
`HSCC_ALONE_SWEEP_SCHEDULE` (default `30 4 * * *`) as cron specs when they
register the Hermes cron jobs. They are set by whoever runs the installer,
never read by the daemon — pair one with the matching
`HSCC_*_CADENCE_S` row above so the staleness verdicts stay true.

**Test-suite env.** `HSCC_TEST_LEGS` (which legs `run_tests.sh` runs) and the
`HSCC_*` names inside `hscc_daemon/tests/` belong to the suite surface, not
the daemon plane, and are deliberately out of this page's table and law.

**Retired — do not set, setting them does nothing.**
`HSCC_WORKER_MAX_RUNTIME_MINUTES` (read but never used — deleted, PR #1203)
and `HSCC_HEAL_BREAKER_SUSPEND_S` (the breaker's suspend was decision-dead —
deleted, PR #1203) survive only as provenance comments in the code, which is
exactly why they are absent from the table: the law reads string literals, not
comments.
