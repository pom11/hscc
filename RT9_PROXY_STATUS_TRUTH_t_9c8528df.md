# RT-9: proxy row in `hscc status` + replay deadlock break (t_9c8528df)

Branch: `fix/rt9-proxy-status-row-t_9c8528df` off origin/main `baaf6a23c4`.

## Findings (measured, this checkout)

1. **Why 'all streams OK' during the outage** — `hscc_daemon/cli.py:395`
   `_STATUS_STREAMS = ["dgx", "gateway", "local", "heartbeat", "nas",
   "watchdog", "triggers", "engine_wedge", "dispatcher", "gateway_leak"]`.
   No `proxy` entry — the stream `check_proxy` writes (`write_state("proxy", …)`,
   health.py:3847/3857/4039/4702) is never rendered, so the 05:08:58Z
   UNHEALTHY verdict with `ok: false` was invisible to the table.
2. **Verdict machinery to reuse (do not reinvent)**: `check_proxy` writes the
   `proxy` stream through `state.write_state` — `write_state` stamps a
   `timestamp` on every write (state.py:99), and the row carries `ok`,
   `message`, `reason`, `port`, and the durable `stall_alerted_at` throttle
   stamp (health.py:4669/4678). The healthy recovery write drops
   `stall_alerted_at` (health.py:4655-4662 comment: the healthy branch
   rewrites WITHOUT the stamp) — so **presence of `stall_alerted_at` while
   `ok` is not True = an OPEN stall alarm**. That is the pin for (a).
3. **The replay deadlock**: dead path is
   `liveness_dead_reason` → detached replay of recorded argv →
   `_proxy_replay_and_verify` (health.py:2680) → `sparkrun proxy start`
   refuses "already running (PID 75257)" because sparkrun's state still
   tracks the DEAD pid. `_proxy_tracked_pid()` (health.py:2579) already reads
   the tracked pid **through sparkrun's own CLI** (`proxy status --json`), so
   stale-detection = `_proxy_tracked_pid()` + `_proc_alive()` liveness probe
   (health.py:3307). No state.yaml parsing, no second transport.
   `_proc_alive` decides, NOT `stop_requested` — per the card.
   Safety added: refuse to `proxy stop` when a LIVE listener owns :4000
   (that is `_proxy_repair_orphan`'s cmdline-vetted reap shape, and a stop
   there would kill a working proxy).

## Design

- **(a)** `cli.py`: add `"proxy"` to `_STATUS_STREAMS` (verdict + last-probe
  ts come free from the table's `ok` + `timestamp` columns). When
  `stall_alerted_at` present and `ok` not True → the proxy row renders
  non-OK **naming the alarm**, and a distinct `[error]` line under the table
  repeats it with the raised-at stamp + the operator recovery command
  (`sparkrun proxy stop` then start — the measured recovery).
- **(b)** `health.py`: `_proxy_clear_stale_state_before_replay()` — tracked
  pid dead + port unowned → `sparkrun proxy stop` (bounded `run_cmd`) before
  the replay spawn. Called at the top of `_proxy_replay_and_verify` via an
  injectable `deadlock_fn=` seam.
- **(c)** tests:
  - `tests/test_status_proxy_row_t_9c8528df.py`
  - `tests/test_proxy_replay_stale_state_t_9c8528df.py`
  Existing `test_proxy_replay_bind_wait_stop_verify_t_352abf50.py` direct
  calls get a neutral deadlock fake to keep their no-live-subprocess rule.

## Status

- [x] orientation + design
- [x] RED-before evidence for each pin
      - p1/p2/p3: 3 failed pre-implementation (proxy row absent from the
        table; no alarm naming).
      - s1: failed pre-implementation (`no stop before replay`).
      - s2–s5 are guard-pins: green before AND verified meaningful —
        s3 went RED when the first wiring forwarded the replay's
        `listener_fn` into detection (real bug the guard caught).
- [x] implementation green — focused:
      `test_status_proxy_row_t_9c8528df.py +
      test_proxy_replay_stale_state_t_9c8528df.py +
      test_proxy_replay_bind_wait_stop_verify_t_352abf50.py +
      test_health.py::TestProxyLivenessReplay + ::TestCheckProxy +
      test_proxy_tcc_blackout + test_cli.py` = **121 passed, 0 failed**
      (after neutral deadlock-fakes wired into the two pre-existing
      hermetic suites + the bare-name ask-assertion pinned to allow only
      the `proxy stop` extra).
- [ ] full `hscc_daemon/tests` leg
- [ ] DRAFT PR + digits-only PR comment on card
