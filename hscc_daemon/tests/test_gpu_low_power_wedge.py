"""Fixture traces for the GPU low-power-wedge detector (t_4b4460ef).

All traces are SYNTHETIC: hosts ``node-a`` / ``node-b`` and values shaped like
the incident's measurements (wedged ~513 / ~800 MHz at 12 / 14 W, healthy
~2180 MHz at 28-45 W) — no real hostnames or addresses anywhere, per the
public-repo rule. The three traces the order names — healthy, stuck, and
mixed-duration — run through the REAL tick with faked seams only: the
detector never touches the metrics store, the alert feed, or the state dir.

The mixed-duration trace is what makes the 10-minute window load-bearing:
nine stuck minutes, one clear minute, nine more stuck minutes never alert —
the window must be CONTIGUOUS — and the tenth contiguous stuck minute does.
"""

import pytest

from hscc_daemon import gpu_low_power_wedge as gw

# Arbitrary minute-aligned epoch anchor for every trace.
BASE = 1_800_000_000 - (1_800_000_000 % 60)

# Incident-shaped synthetic levels (rounded, no identifiers).
WEDGED_A = 513.0     # MHz, ~12 W
WEDGED_B = 800.0     # MHz, ~14 W
HEALTHY_CLOCK = 2180.0
HEALTHY_UTIL, WEDGED_UTIL = 40.0, 95.0


class Harness:
    """Fakes for the three seams + a readable log of every state stamp."""

    def __init__(self):
        self.rows = []
        self.alerts = []            # every alerts_fn call, kwargs in order
        self.alert_reason = "created"
        self.stamps = []            # every write_state_fn stamp, in order
        self.prior = {}

    def add_minutes(self, n, host="node-a", util=HEALTHY_UTIL,
                    clock=HEALTHY_CLOCK, minutes_start=0, power=None):
        for i in range(n):
            self.rows.append({
                "tier": 1, "ts": BASE + (minutes_start + i) * 60,
                "host": host, "gpu_util_pct": util, "gpu_clock_mhz": clock,
                "gpu_power_w": power,
                "n": 30, "error": None,
            })

    def add_unknown_minute(self, host="node-a", minutes_start=0):
        # A minute the node did not report — the honest None, not a zero.
        self.rows.append({"tier": 1, "ts": BASE + minutes_start * 60,
                          "host": host, "gpu_util_pct": None,
                          "gpu_clock_mhz": None, "n": 0, "error": "timeout"})

    def add_gap(self):  # a missing minute is simply NO row
        pass

    def host_rows_fn(self, since):
        return [r for r in self.rows if r["ts"] >= since]

    def alerts_fn(self, **kw):
        self.alerts.append(kw)
        if self.alert_reason == "created":
            return {"created": True, "deduped": False, "reason": "created"}
        return {"created": False, "deduped": self.alert_reason == "duplicate",
                "reason": self.alert_reason}

    def write_state_fn(self, stream, data):
        self.stamps.append(data)
        self.prior[stream] = data

    def read_state_fn(self, stream):
        return self.prior.get(stream)

    def tick(self, minute):
        """Run one check tick at the end of minute ``minute``."""
        return gw.check_gpu_low_power_wedge(
            now=BASE + minute * 60 + 30, host_rows_fn=self.host_rows_fn,
            alerts_fn=self.alerts_fn, write_state_fn=self.write_state_fn,
            read_state_fn=self.read_state_fn)

    @property
    def last(self):
        return self.stamps[-1]


# ── the healthy trace: 40 healthy minutes are silence ──────────────────────

def test_healthy_trace_stays_green_and_silent():
    h = Harness()
    h.add_minutes(10, util=92.0, clock=HEALTHY_CLOCK)        # busy, full clock
    assert h.tick(10) is True
    h.add_minutes(10, util=HEALTHY_UTIL, clock=HEALTHY_CLOCK, minutes_start=10)
    assert h.tick(20) is True
    h.add_minutes(20, util=75.0, clock=2150.0, minutes_start=20)
    assert h.tick(40) is True
    assert h.alerts == []
    assert h.last["wedged"] == [] and h.last["ok"] is True
    assert h.last["status"] == "healthy"


# ── the stuck trace: exactly ONE alert, latched, red until recovery ────────

def test_stuck_trace_alerts_once_not_per_sample():
    h = Harness()
    for minute in range(1, 26):
        h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A,
                      minutes_start=minute - 1)
        h.tick(minute)
        if minute < 10:
            # Under the window: no alert, never red — just "watching".
            assert h.alerts == []
            assert h.last["ok"] is True
    # the 10th contiguous minute closes the window: exactly one alert.
    assert len(h.alerts) == 1
    alert = h.alerts[0]
    assert alert["key"] == f"{gw.CONDITION}/node-a"
    assert alert["node"] == "node-a"
    assert alert["level"] == "critical"
    assert gw.CONDITION in alert["title"]
    # minutes 11-25 stay latched: no per-sample spam, episode stays declared.
    assert h.last["ok"] is False
    assert h.last["wedged"] == ["node-a"]
    assert h.last["latched"]["node-a"]["raised_ts"] is not None


# ── mixed duration: 10 minutes of CONTIGUOUS evidence is load-bearing ──────

def test_nine_plus_one_plus_nine_never_alerts_ten_does():
    h = Harness()
    h.add_minutes(9, util=WEDGED_UTIL, clock=WEDGED_A)          # 9 stuck
    assert h.tick(9) is True
    assert h.alerts == []
    assert h.last["status"] == "watching"                        # visible, not loud
    h.add_minutes(1, util=20.0, clock=HEALTHY_CLOCK, minutes_start=9)   # 1 clear
    assert h.tick(10) is True
    h.add_minutes(9, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=10)  # 9 more
    assert h.tick(19) is True
    assert h.alerts == []            # each episode is < 10 min — the window broke
    h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=19)  # the 10th
    assert h.tick(20) is False       # window met on the NEW episode
    assert len(h.alerts) == 1


def test_missing_minute_breaks_the_sustained_window():
    h = Harness()
    h.add_minutes(5, util=WEDGED_UTIL, clock=WEDGED_A)
    # minute 5 intentionally absent — the node did not answer
    h.add_minutes(5, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=6)
    assert h.tick(11) is True
    assert h.alerts == []            # 5 contiguous + gap + 5: never 10


def test_unreported_minute_is_never_counted_toward_the_window():
    h = Harness()
    h.add_minutes(6, util=WEDGED_UTIL, clock=WEDGED_A)
    h.add_unknown_minute(minutes_start=6)
    h.add_minutes(6, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=7)
    assert h.tick(13) is True
    assert h.alerts == []            # UNKNOWN breaks the run; it is not a zero


# ── the thresholds are strict, as ordered ──────────────────────────────────

@pytest.mark.parametrize("util,clock,expect_alert", [
    (80.0, WEDGED_A, False),        # not > 80
    (95.0, 1500.0, False),          # not < 1500
    (80.01, 1499.9, True),          # both strictly met
])
def test_thresholds_are_strict(util, clock, expect_alert):
    h = Harness()
    h.add_minutes(12, util=util, clock=clock)
    h.tick(12)
    assert (len(h.alerts) == 1) is expect_alert


# ── recovery clears the latch; the next episode alerts afresh ──────────────

def test_recovery_clears_latch_and_next_episode_alerts_again():
    h = Harness()
    h.add_minutes(12, util=WEDGED_UTIL, clock=WEDGED_A)
    assert h.tick(12) is False
    assert len(h.alerts) == 1
    h.add_minutes(2, util=HEALTHY_UTIL, clock=HEALTHY_CLOCK, minutes_start=12)
    assert h.tick(14) is True                       # recovered: green, unlatched
    assert h.last["latched"] == {}
    assert h.last["wedged"] == []
    h.add_minutes(10, util=WEDGED_UTIL, clock=WEDGED_B, minutes_start=14)
    assert h.tick(24) is False                      # episode 2 alerts again
    assert len(h.alerts) == 2


def test_missing_minutes_never_clear_a_latch():
    # No evidence is not recovery: only an observed CLEAR minute ends one.
    h = Harness()
    h.add_minutes(12, util=WEDGED_UTIL, clock=WEDGED_A)
    assert h.tick(12) is False
    assert h.tick(30) is False          # no new rows: tail still wedged
    assert len(h.alerts) == 1           # latched — one alert, not two
    assert h.last["wedged"] == ["node-a"]
    # An UNKNOWN trailing minute makes the episode UNCONFIRMED at the tail
    # (green) but keeps the latch — a blind gap never splits one episode into
    # two alerts.
    h.add_unknown_minute(minutes_start=12)
    assert h.tick(13) is True
    assert h.last["wedged"] == []
    assert "node-a" in h.last["latched"]
    # A 10-minute wedge episode resuming after the blind gap: still ONE alert.
    h.add_minutes(10, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=13)
    assert h.tick(23) is False
    assert len(h.alerts) == 1


# ── per-node independence ──────────────────────────────────────────────────

def test_two_nodes_latch_independently():
    h = Harness()
    h.add_minutes(12, host="node-a", util=HEALTHY_UTIL, clock=HEALTHY_CLOCK)
    h.add_minutes(12, host="node-b", util=WEDGED_UTIL, clock=WEDGED_B)
    assert h.tick(12) is False
    assert [a["node"] for a in h.alerts] == ["node-b"]
    assert h.last["wedged"] == ["node-b"]
    # node-b recovers, node-a stays healthy: green again.
    h.add_minutes(1, host="node-b", util=30.0, clock=HEALTHY_CLOCK,
                  minutes_start=12)
    assert h.tick(13) is True
    assert h.last["latched"] == {}


# ── alert-feed verdicts route the latch honestly ───────────────────────────

def test_duplicate_alert_latches_without_retry():
    h = Harness()
    h.alert_reason = "duplicate"
    h.add_minutes(11, util=WEDGED_UTIL, clock=WEDGED_A)
    assert h.tick(11) is False
    assert len(h.alerts) == 1          # the feed already carries it — latch
    h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=11)
    assert h.tick(12) is False
    assert len(h.alerts) == 1          # no retry loop


def test_rate_limited_alert_retries_next_tick_then_latches():
    h = Harness()
    h.alert_reason = "rate_limited_key"
    h.add_minutes(10, util=WEDGED_UTIL, clock=WEDGED_A)
    assert h.tick(10) is True          # NOT declared — we have no alert yet
    assert h.last["status"] == "watching"
    h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=10)
    h.tick(11)
    assert len(h.alerts) == 2          # retried
    h.alert_reason = "created"
    h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=11)
    assert h.tick(12) is False
    assert len(h.alerts) == 3          # the one alert for the episode
    h.tick(13)
    assert len(h.alerts) == 3          # latched


def test_paused_node_is_suppressed_not_declared():
    h = Harness()
    h.alert_reason = "paused_node"
    h.add_minutes(11, util=WEDGED_UTIL, clock=WEDGED_A)
    assert h.tick(11) is True          # parked: an instruction, not a fault
    assert h.last["suppressed"] == ["node-a"]
    assert h.last["wedged"] == [] and h.last["ok"] is True
    h.alert_reason = "created"         # unpaused
    h.add_minutes(1, util=WEDGED_UTIL, clock=WEDGED_A, minutes_start=11)
    assert h.tick(12) is False         # alerts as if never attempted
    assert len(h.alerts) == 2


# ── the stamp contract: every path, even the nothing-to-read path ──────────

def test_no_history_stamps_absent_and_stays_ok():
    h = Harness()

    def no_history(since):
        return None

    ok = gw.check_gpu_low_power_wedge(
        now=BASE + 600, host_rows_fn=no_history, alerts_fn=h.alerts_fn,
        write_state_fn=h.write_state_fn, read_state_fn=h.read_state_fn)
    assert ok is True
    assert h.last["ok"] is True and h.last["history"] == "absent"
    assert h.last["last_check"] and h.last["condition"] == gw.CONDITION


def test_detector_bug_fails_open_with_named_degradation():
    h = Harness()

    def raising(since):
        raise RuntimeError("boom")

    ok = gw.check_gpu_low_power_wedge(
        now=BASE + 600, host_rows_fn=raising, alerts_fn=h.alerts_fn,
        write_state_fn=h.write_state_fn, read_state_fn=h.read_state_fn)
    assert ok is True                       # a bug here never reddens the fleet
    assert h.alerts == []
    assert h.last["ok"] is True
    assert h.last["degradation"].startswith("detector_error")


def test_state_stamped_on_every_path_with_thresholds():
    h = Harness()
    h.tick(5)                                              # empty history path
    stamp = h.last
    for key in ("ok", "status", "condition", "wedged", "watching", "latched",
                "thresholds", "last_check", "message"):
        assert key in stamp, key
    assert stamp["thresholds"] == {"util_gt": gw.UTIL_GT,
                                   "clock_lt": gw.CLOCK_LT,
                                   "sustain_s": gw.SUSTAIN_S}


# ── the window math, pinned directly ───────────────────────────────────────

def test_ten_rows_span_six_hundred_seconds():
    rows = [{"ts": BASE + i * 60, "gpu_util_pct": 95.0,
             "gpu_clock_mhz": 513.0} for i in range(10)]
    run = gw.tail_wedge_run(rows)
    assert run is not None
    assert run["span_s"] == 600.0               # the 10-minute gate, exact
    assert run["since_ts"] == BASE and run["until_ts"] == BASE + 9 * 60


# ── the SURFACE data + wording (t_b3264d8c) ────────────────────────────────

def _wedged_harness(power=12.0):
    """Ten contiguous incident-shaped minutes on node-a, ticked to a verdict."""
    h = Harness()
    h.add_minutes(10, util=WEDGED_UTIL, clock=WEDGED_A, power=power)
    h.tick(10)
    return h


def test_alert_body_carries_the_verbatim_fix():
    h = _wedged_harness()
    assert len(h.alerts) == 1
    body = h.alerts[0]["body"]
    # The content requirement, ONE verbatim unit: an alert that omits it is
    # how a wedge dies as an unanswered "restart the service?" ticket.
    assert "shut down, pull the power for a minute" in body
    assert "a reboot is NOT enough, per community reports" in body


def test_measured_numbers_land_in_the_stamp():
    h = _wedged_harness()
    m = h.last["measured"]["node-a"]
    assert m["clock_mhz"] == 513.0
    assert m["power_w"] == 12.0
    assert m["util_pct"] == 95.0
    assert m["window_min"] == 10


def test_measured_refreshes_on_every_tick_of_a_long_episode():
    h = Harness()
    h.add_minutes(10, util=WEDGED_UTIL, clock=WEDGED_A, power=12.0)
    h.add_minutes(2, util=WEDGED_UTIL, clock=WEDGED_A, power=18.0,
                  minutes_start=10)
    h.tick(10)                          # latches
    h.tick(12)                          # still wedged, window grew
    m = h.last["measured"]["node-a"]
    # (10*12.0 + 2*18.0) / 12 — the stamp shows the CURRENT episode mean,
    # never the numbers frozen at latch time.
    assert m["power_w"] == round((10 * 12.0 + 2 * 18.0) / 12, 1)
    assert m["window_min"] == 12


def test_measured_absent_power_reads_as_none_not_zero():
    h = _wedged_harness(power=None)
    assert h.last["measured"]["node-a"]["power_w"] is None


def test_healthy_stamp_carries_no_measured():
    h = Harness()
    h.add_minutes(12)
    h.tick(12)
    assert h.last["measured"] == {}


# ── the surface readers, pinned directly ───────────────────────────────────

def test_wedge_message_formats_digits_and_questions():
    line = gw.wedge_message("node-a", {"clock_mhz": 513.0, "power_w": 12.4,
                                       "util_pct": 95.0, "window_min": 10})
    assert "513 MHz" in line and "12.4 W" in line and "95% " in line
    assert "held 10 min" in line
    assert gw.REMEDY in line
    # A measurement never reported renders '?', NEVER a fabricated 0 —
    # "0 W" would read as idle, the exact misreading this condition kills.
    line2 = gw.wedge_message("node-a", {})
    assert "? MHz @ ? W" in line2
    assert "0 MHz" not in line2 and "0 W" not in line2


def test_wedge_fields_defends_against_hand_edited_stamps():
    # declared host without a measured entry: still named, digitless.
    fs = gw.wedge_fields({"wedged": ["node-b"], "measured": {}})
    assert fs == [{"host": "node-b"}]
    # junk measured map, junk state: no raise, only the honest answers.
    assert gw.wedge_fields({"wedged": ["node-b"], "measured": "oops"}) == \
        [{"host": "node-b"}]
    assert gw.wedge_fields(None) == []


def test_wedge_lines_use_the_one_wording():
    lines = gw.wedge_lines({"wedged": ["node-a"],
                            "measured": {"node-a": {"clock_mhz": 513.0,
                                                   "power_w": 12.0,
                                                   "util_pct": 95.0,
                                                   "window_min": 10}}})
    assert lines == [gw.wedge_message("node-a", {"clock_mhz": 513.0,
                                                 "power_w": 12.0,
                                                 "util_pct": 95.0,
                                                 "window_min": 10})]
    assert gw.wedge_lines({}) == []


def test_read_wedge_state_never_raises():
    def raising(_stream):
        raise RuntimeError("unreadable state dir")
    assert gw.read_wedge_state(read_state_fn=raising) == {}
    assert gw.read_wedge_state(read_state_fn=lambda _s: None) == {}
    assert gw.read_wedge_state(read_state_fn=lambda _s: {"wedged": ["x"]}) \
        == {"wedged": ["x"]}


# ── registration: cadence SOT + CHECKS row (t_8e8b0656) ────────────────────
#
# Precedent: test_proxy_stall.py / test_metrics_history.py pin their own
# registration the same way — a cadence without a check body is a stream that
# never runs, and a body without a cadence falls through to verify's flat
# window.

def test_cadence_is_registered_in_the_sot():
    from hscc_daemon import daemon_ops, verify
    assert daemon_ops.PERIODIC_INTERVALS[gw.STREAM] == 60
    assert verify._live_stream_intervals().get(gw.STREAM) == 60
    # verify's per-stream rule for a 60 s stream is the usual 600 s floor —
    # the tick stamps on every path, so the floor never cries wolf.
    assert max(600, 2 * 60 + 90) == 600


def test_checks_table_maps_the_stream_to_the_detector_fn():
    """CHECKS is a local dict inside run_daemon_loop, so pin the row from
    source text (the metrics_history precedent) — a cadence entry whose name
    maps to no fn starts no thread."""
    from hscc_daemon import daemon_ops
    src = open(daemon_ops.__file__).read()
    assert f'"{gw.STREAM}": check_gpu_low_power_wedge' in src
    assert "from .gpu_low_power_wedge import check_gpu_low_power_wedge" in src


def test_stream_starts_exactly_one_supervised_thread_at_the_sot_cadence(
        monkeypatch):
    """Boot the loop with supervision stubbed: the stream must appear exactly
    once, at the SOT cadence, wired to the detector fn itself."""
    from hscc_daemon import daemon_ops, daemon_singleton as ds
    seen = []

    def fake_supervised(stop_event, check_fn, interval, stream_name):
        seen.append((stream_name, interval, check_fn))
        stop_event.set()

    for path in ("hscc_daemon.autodown.resume_from_restart_defensive",
                 "hscc_daemon.serving.resolve_cluster_config",
                 "hscc_daemon.sparkrun_bin.ensure_on_path",
                 "hscc_daemon.recover.recover_engine_wedge",
                 "hscc_daemon.dispatcher_wedge.recover_dispatcher_wedge",
                 "hscc_daemon.lifecycle.pipeline_watchdog",
                 "hscc_daemon.trigger.trigger_engine"):
        monkeypatch.setattr(path, lambda *a, **k: None)
    monkeypatch.setattr(ds, "hold_daemon_loop_lock_fail_open",
                        lambda **k: (True, ""))
    monkeypatch.setattr(daemon_ops, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon_ops, "run_autodown_loop", lambda ev, **k: None)
    monkeypatch.setattr(daemon_ops, "_run_supervised_periodic",
                        fake_supervised)
    monkeypatch.setattr(daemon_ops, "run_heartbeat_loop",
                        lambda ev, **k: ev.wait(2))
    monkeypatch.setattr(daemon_ops, "write_stopped", lambda: None)
    monkeypatch.setattr(daemon_ops, "prune_dead_files",
                        lambda *a, **k: {"removed_dead": 0, "pruned_bak": 0})
    daemon_ops.run_daemon_loop()
    rows = [s for s in seen if s[0] == gw.STREAM]
    assert len(rows) == 1, seen
    assert rows[0][1] == daemon_ops.PERIODIC_INTERVALS[gw.STREAM]
    assert rows[0][2] is gw.check_gpu_low_power_wedge


def test_the_tick_satisfies_the_checks_call_contract():
    """The loop calls a CHECKS entry with NO arguments — every parameter must
    carry a default (same law as the tick's never-raises wrapper, pinned
    structurally so a future required arg fails HERE, not in a daemon
    thread's log)."""
    import inspect
    sig = inspect.signature(gw.check_gpu_low_power_wedge)
    missing = [p.name for p in sig.parameters.values()
               if p.default is inspect.Parameter.empty
               and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    assert missing == [], f"CHECKS entry needs required args: {missing}"
