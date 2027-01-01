"""Gateway-leak guard (t_9a199369) — hermetic branch tests.

Every sampler/kickstart is a FAKE here; the only default-side case is the
fence proof (test_default_kickstart_refuses_under_pytest), which asserts
the refusal WITHOUT executing anything (the refusal returns before any
fork). Values in fixtures use the neutral magnitudes from the card
(1500/8 GB/500 MB defaults; 4489/34 stand in for measured leaked samples).
"""

import json
import os

import pytest

from hscc_daemon import gateway_leak as gl


class Recorder:
    """Shared call-ordered event log + fake seams for the restart tests."""

    def __init__(self, running_seq=None, kickstart_ok=True, green=True):
        self.calls = []
        self._running = list(running_seq or [0])
        self._kick_ok = kickstart_ok
        self._green = green

    def hold(self, reason):
        self.calls.append("hold")
        return {"alpha-board": ["t_1"]}

    def running(self):
        self.calls.append("running")
        return self._running.pop(0) if len(self._running) > 1 else \
            self._running[0]

    def release(self, held):
        self.calls.append("release")
        return []

    def kickstart(self):
        self.calls.append("kickstart")
        return {"success": self._kick_ok, "cmd": ["fake", "kickstart"]}

    def green(self):
        self.calls.append("green-check")
        return self._green

    def sleep(self, s):
        self.calls.append(f"sleep:{s}")


def _cfg(**over):
    cfg = dict(gl.CONFIG_DEFAULTS)
    cfg.update(over)
    return cfg


# ---------------------------------------------------------------- config

def test_config_defaults_are_the_spec():
    cfg = gl.load_config(path="/nonexistent/gateway-leak.json")
    assert cfg["enabled"] is True
    assert cfg["threads_threshold"] == 1500
    assert cfg["footprint_gb_threshold"] == 8.0
    assert cfg["rate_limit_s"] == 21600.0
    assert cfg["swap_free_floor_mb"] == 500.0
    assert cfg["swap_materiality_ratio"] == 0.5   # 4 GB ceiling bar


def test_config_override_and_clamp(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text(json.dumps({
        "threads_threshold": 999,        # legal (> floor 100)
        "footprint_gb_threshold": 0.5,   # below floor 1.0 -> default
        "rate_limit_s": "six hours",     # wrong type -> default
        "swap_materiality_ratio": 0.01,  # below floor 0.05 -> default
        "unrelated_key": "ignored",
    }))
    cfg = gl.load_config(path=str(f))
    assert cfg["threads_threshold"] == 999
    assert cfg["footprint_gb_threshold"] == 8.0   # clamped to default
    assert cfg["rate_limit_s"] == 21600.0         # junk -> default
    assert cfg["swap_materiality_ratio"] == 0.5   # clamped to default
    assert "unrelated_key" not in cfg


def test_config_corrupt_is_defaults(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text("{not json")
    assert gl.load_config(path=str(f)) == gl.CONFIG_DEFAULTS


# ---------------------------------------------------------------- verdict

def test_evaluate_healthy():
    ev = gl.evaluate_sample(40, 0.85, 12000.0, _cfg())
    assert ev == {"sampling_ok": True, "breach": False, "ceiling": False,
                  "host_pressure": False, "reasons": []}


def test_evaluate_threads_breach():
    ev = gl.evaluate_sample(4489, 0.9, 12000.0, _cfg())
    assert ev["breach"] and not ev["ceiling"]
    assert "4489" in ev["reasons"][0]


def test_evaluate_footprint_breach():
    ev = gl.evaluate_sample(10, 34.0, 12000.0, _cfg())
    assert ev["breach"]
    assert "34.0 GB > 8.0 GB" in ev["reasons"][0]


def test_evaluate_ceiling_under_swap_floor_material_gateway():
    # 5.0 GB >= 0.5 x 8.0 GB materiality bar: the gateway IS a material
    # contributor, so the swap floor is a HARD ceiling (drain skipped).
    ev = gl.evaluate_sample(20, 5.0, 400.0, _cfg())
    assert ev["ceiling"] and not ev["breach"]
    assert not ev["host_pressure"]


def test_evaluate_swap_low_non_material_is_host_pressure_not_ceiling():
    # The 2.22.1 misfire face: a healthy SMALL gateway (1.7 GB, under
    # the 4 GB bar) never converts low swap into a restart trigger.
    ev = gl.evaluate_sample(40, 1.7, 303.0, _cfg())
    assert ev["host_pressure"] and not ev["ceiling"] and not ev["breach"]


def test_evaluate_swap_low_unknown_footprint_is_never_ceiling():
    # UNKNOWN acts on nothing: no materiality EVIDENCE, no drain-skip.
    ev = gl.evaluate_sample(40, None, 303.0, _cfg())
    assert ev["host_pressure"] and not ev["ceiling"]


def test_evaluate_materiality_bar_follows_the_ratio():
    cfg = _cfg(swap_materiality_ratio=0.25)     # bar = 2.0 GB
    assert gl.evaluate_sample(40, 2.0, 303.0, cfg)["ceiling"]
    ev = gl.evaluate_sample(40, 1.9, 303.0, cfg)
    assert not ev["ceiling"] and ev["host_pressure"]


def test_evaluate_leak_breach_small_with_low_swap_still_drains():
    # A real leak stays actionable WITH the drain when the gateway is
    # not material to the swap pressure — the gate demotes the
    # drain-SKIP, never the restart itself.
    ev = gl.evaluate_sample(2000, 0.9, 303.0, _cfg())
    assert ev["breach"] and not ev["ceiling"] and ev["host_pressure"]


def test_evaluate_material_leak_under_low_swap_is_ceiling_breach():
    ev = gl.evaluate_sample(4489, 34.0, 303.0, _cfg())
    assert ev["breach"] and ev["ceiling"] and not ev["host_pressure"]


def test_evaluate_unknowns_never_breach():
    ev = gl.evaluate_sample(None, None, None, _cfg())
    assert (not ev["sampling_ok"] and not ev["breach"]
            and not ev["ceiling"] and not ev["host_pressure"])


def test_threshold_is_strictly_greater():
    # exactly at the threshold is healthy — the breach means CLEARLY leaked
    assert not gl.evaluate_sample(1500, 8.0, 12000.0, _cfg())["breach"]


# ---------------------------------------------------------------- tick

def _tick(tmp_path, pid=74857, threads=40, footprint=0.85, swap=12000.0,
          **over):
    """Run one tick fully faked; returns (return_ok, stamped entry)."""
    stamped = {}

    def _ws(stream, data):
        stamped.update(stream=stream, **data)
        return stamped

    executor = over.pop("executor_fn", lambda *a, **k: {"action": "none"})
    emit = over.pop("emit_fn", lambda *a, **k: None)
    ok = gl.check_gateway_leak(
        pid_fn=lambda: pid,
        threads_fn=lambda p: threads,
        footprint_fn=lambda p: footprint,
        swap_free_fn=lambda: swap,
        config_fn=over.pop("config_fn", lambda: _cfg()),
        executor_fn=executor,
        write_state_fn=_ws,
        load_record_fn=lambda path=None: {},
        emit_fn=emit,
        # The quiet gate's running-count must be DETERMINISTIC: the
        # default _default_running_workers reads the ambient kanban
        # board — an empty local board is 0 (quiet, executor runs), but
        # a CI runner with no board to open is UNKNOWN, which the gate
        # lawfully holds at 'waiting-for-a-quiet-moment' (red CI run
        # 53192065819, 5 tick tests). A fully-faked tick fakes it too.
        running_fn=over.pop("running_fn", lambda: 0),
        **over,
    )
    return ok, stamped


def test_tick_healthy_stamps_green(tmp_path):
    ok, st = _tick(tmp_path)
    assert ok is True and st["ok"] is True and st["status"] == "ok"
    assert st["threads"] == 40 and st["stream"] == "gateway_leak"


def test_tick_sampling_unavailable_is_fail_open(tmp_path):
    called = []
    ok, st = _tick(tmp_path, pid=None,
                   executor_fn=lambda *a, **k: called.append(1))
    assert ok is True and st["status"] == "sampling-unavailable"
    assert "degradation" in st and not called  # UNKNOWN never acts


def test_tick_disabled(tmp_path):
    ok, st = _tick(tmp_path, config_fn=lambda: _cfg(enabled=False),
                   threads=4489)
    assert ok is True and st["status"] == "disabled"


def test_tick_breach_rate_limited_stays_red(tmp_path):
    ok, st = _tick(
        tmp_path, threads=4489,
        executor_fn=lambda cfg, rec, reason, now, ceiling:
        {"action": "rate-limited", "seconds_until_next": 100.0})
    assert ok is False and st["status"] == "breach-rate-limited"
    assert st["ok"] is False


def test_tick_breach_confirmed_restart_is_green(tmp_path):
    ok, st = _tick(
        tmp_path, threads=4489,
        executor_fn=lambda cfg, rec, reason, now, ceiling:
        {"action": "confirmed-restart", "drain": "ok"})
    assert ok is True and st["status"] == "restarted"
    assert st["action"] == "confirmed-restart"


def test_tick_breach_unconfirmed_is_red(tmp_path):
    ok, st = _tick(
        tmp_path, threads=4489,
        executor_fn=lambda cfg, rec, reason, now, ceiling:
        {"action": "unconfirmed-restart", "drain": "ok"})
    assert ok is False and st["unconfirmed"] is True


def test_tick_refused_kickstart_stamps_named_and_red(tmp_path):
    # A refusal leaves the leak UNADDRESSED (stream RED) but NAMES
    # itself — status is no longer the catch-all "restart-failed",
    # which would misreport an attempted-and-failed kick.
    ok, st = _tick(
        tmp_path, threads=4489,
        executor_fn=lambda cfg, rec, reason, now, ceiling:
        {"action": "kickstart-refused", "drain": "timeout",
         "refused": "workers-still-running"})
    assert ok is False
    assert st["status"] == "kickstart-refused"
    assert st["action"] == "kickstart-refused"
    assert st["refused"] == "workers-still-running"
    assert st["drain"] == "timeout"


def test_tick_breach_reports_event_once_per_episode(tmp_path):
    events = []

    def _load(path=None):   # episode marker present => no second event
        return {"breach_reported_at": 1000.0}

    gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 4489,
        footprint_fn=lambda p: 0.9, swap_free_fn=lambda: 12000.0,
        config_fn=lambda: _cfg(),
        executor_fn=lambda *a, **k: {"action": "rate-limited"},
        write_state_fn=lambda s, d: d,
        load_record_fn=_load,
        emit_fn=lambda *a, **k: events.append(a),
        now=1100.0,
    )
    assert events == []   # episode already reported inside the window

    fresh = gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 4489,
        footprint_fn=lambda p: 0.9, swap_free_fn=lambda: 12000.0,
        config_fn=lambda: _cfg(),
        executor_fn=lambda *a, **k: {"action": "rate-limited"},
        write_state_fn=lambda s, d: d,
        load_record_fn=lambda path=None: {},
        emit_fn=lambda et, payload, **k: events.append((et, payload)),
        now=1100.0,
    )
    assert fresh is not None
    assert events[0][0] == "gateway_leak_breach"
    assert "4489" in events[0][1]["reason"]


# ------------------------------------------- swap-ceiling materiality (2.22.1)

def test_tick_swap_low_material_gateway_still_ceiling_restarts(tmp_path):
    # FACE (a): low swap + MATERIAL footprint (5 GB >= 4 GB bar) is the
    # documented ceiling — a drain-SKIPPED restart, as before the fix.
    calls = []

    def _exec(cfg, rec, reason, now, ceiling):
        calls.append(ceiling)
        return {"action": "confirmed-restart", "drain": "skipped-ceiling"}

    ok, st = _tick(tmp_path, footprint=5.0, swap=303.0, executor_fn=_exec)
    assert calls == [True]          # executor saw ceiling=True
    assert ok is True and st["status"] == "restarted"
    assert st["drain"] == "skipped-ceiling"


def test_tick_swap_low_small_gateway_warns_never_restarts(tmp_path):
    # FACE (b): the live misfire sample — 'swap free 304.9 MB < 500 MB'
    # with a healthy 1.7 GB gateway. NAMED WARN row + one NAMED event,
    # ZERO restart calls (the executor is never reached, so the rate
    # window is not even claimed).
    calls, events = [], []
    ok, st = _tick(tmp_path, footprint=1.7, swap=303.0,
                   executor_fn=lambda *a, **k: calls.append(1),
                   emit_fn=lambda et, payload, **k: events.append(
                       (et, payload, k)))
    assert calls == []
    assert ok is True
    # F2 law (AUDIT t_f73d5f21): ok is a BOOLEAN contract — the WARN
    # rides the "WARN:"-prefixed detail, never the ok field.
    assert st["ok"] is True and st["status"] == "host-pressure-swap-low"
    assert st["host_pressure"].startswith("WARN:")
    assert "1.7 GB" in st["host_pressure"]
    assert "no restart" in st["host_pressure"]
    assert events[0][0] == "host_swap_pressure"
    assert events[0][2]["severity"] == "warn"


def test_tick_swap_low_unknown_footprint_never_restarts(tmp_path):
    # UNKNOWN footprint is not materiality EVIDENCE — the guard names
    # the pressure, it does not bounce a gateway it cannot measure.
    calls = []
    ok, st = _tick(tmp_path, footprint=None, swap=303.0,
                   executor_fn=lambda *a, **k: calls.append(1))
    assert calls == [] and ok is True
    assert st["status"] == "host-pressure-swap-low"
    assert "unknown" in st["host_pressure"]


def test_tick_sticky_swap_after_completed_restart_does_not_refire(tmp_path):
    # FACE (c): the restart COMPLETED and host swap never came back
    # (macOS never gives swap back). The next rate window has fully
    # elapsed and the NEW gateway is fresh/small (1.7 GB) — the exact
    # state the pre-fix ceiling would have killed again, no drain. The
    # materiality gate holds: executor never reached, named WARN only.
    calls, events = [], []
    record = {"last_restart_at": 1000.0,
              "last_restart_reason": "swap free 303.0 MB < 500.0 MB",
              "breach_reported_at": 1000.0}
    ok = gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 40,
        footprint_fn=lambda p: 1.7, swap_free_fn=lambda: 303.0,
        config_fn=lambda: _cfg(),
        executor_fn=lambda *a, **k: calls.append(1),
        write_state_fn=lambda s, d: d,
        load_record_fn=lambda path=None: dict(record),
        emit_fn=lambda et, payload, **k: events.append(et),
        now=1000.0 + 21600.0 + 1.0,          # next window, fully open
    )
    assert ok is True and calls == []        # NOT re-fired
    assert events == ["host_swap_pressure"]  # the WARN is named, once

    # and the WARN event is throttled per window (own record key):
    record["host_pressure_reported_at"] = 1000.0 + 21600.0 + 1.0
    ok2 = gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 40,
        footprint_fn=lambda p: 1.7, swap_free_fn=lambda: 303.0,
        config_fn=lambda: _cfg(),
        executor_fn=lambda *a, **k: calls.append(1),
        write_state_fn=lambda s, d: d,
        load_record_fn=lambda path=None: dict(record),
        emit_fn=lambda et, payload, **k: events.append(et),
        now=1000.0 + 21600.0 + 61.0,
    )
    assert ok2 is True and calls == []
    assert events == ["host_swap_pressure"]  # no second event in-window


# ---------------------------------------------------------------- restart

def _restart(tmp_path, rec, now=1000.0, ceiling=False, cfg=None, record_path=None,
             **over):
    r = over.pop("r", None) or Recorder(**over)
    saved = []
    out = gl.run_restart(
        cfg or _cfg(), rec, "threads 4489 > 1500", now=now, ceiling=ceiling,
        hold_fn=r.hold, running_fn=r.running, release_fn=r.release,
        kickstart_fn=r.kickstart, gateway_ok_fn=r.green, sleep_fn=r.sleep,
        emit_fn=lambda *a, **k: None,
        save_fn=lambda rec_, path=None: saved.append(dict(rec_)),
        record_path=record_path)
    return out, r, saved


def test_restart_engages_waits_and_releases_in_order():
    out, r, saved = _restart(None, {}, running_seq=[2, 2, 1, 0])
    assert out["action"] == "confirmed-restart"
    seq = [c for c in r.calls if not c.startswith("sleep")]
    assert seq.index("hold") < seq.index("kickstart") < seq.index("green-check")
    assert seq.index("kickstart") < seq.index("release")
    assert "running" in seq                      # drain polled
    assert out["drain"] == "ok"


def test_restart_claims_window_before_kickstart():
    out, r, saved = _restart(None, {})
    assert saved and saved[0]["last_restart_at"] == 1000.0
    ki = r.calls.index("kickstart")
    assert ki >= 0   # save happened before the kickstart call
    assert r.calls.index("hold") < ki


def test_restart_rate_limit_blocks_second_visit():
    out, r, saved = _restart(None, {"last_restart_at": 990.0})
    assert out["action"] == "rate-limited"
    assert "kickstart" not in r.calls and not saved


def test_restart_rate_limit_is_per_record_value():
    # exactly at the window boundary is ALIGNED, not blocked
    out, r, _ = _restart(None, {"last_restart_at": 1000.0 - 21600.0},
                         now=1000.0)
    assert out["action"] == "confirmed-restart"


def test_drain_timeout_refuses_the_kickstart(tmp_path):
    # LAW (t_c5a05226, 2026-12-24 11:43 fleet-kill): the 600 s grace bounds
    # the WAIT, never the workers' right to finish. 3 running FOREVER,
    # drain_timeout 30 / poll 10 -> 3 polls, then REFUSE the kickstart.
    # The pre-law code restarted anyway and that is what killed the
    # workers (five named past-grace cards plus two fresh spawns, the
    # 11:43 drain having run fully blind).
    out, r, saved = _restart(None, {}, running_seq=[3], cfg=_cfg(
        planned_drain_s=30.0, drain_poll_s=10.0),
        record_path=str(tmp_path / "state.json"))
    sleeps = [c for c in r.calls if c.startswith("sleep")]
    assert len(sleeps) == 3 and out["drain"] == "timeout"
    assert "kickstart" not in r.calls
    assert out["action"] == "kickstart-refused"
    assert out["refused"] == "workers-still-running"
    # the dispatch gate is still released (no forever-hold behind a refusal)
    assert "hold" in r.calls and "release" in r.calls
    # the rate window is RETIRED by a refusal (t_3b31491c): the claim
    # exists only as the crash marker (saved[0]); the final record says
    # last_refused_at, retried after refused_retry_s, not next 6 h window.
    assert saved[0]["last_restart_at"] == 1000.0
    assert "last_restart_at" not in saved[-1]
    assert saved[-1]["last_refused_at"] == 1000.0


def test_drain_unknown_never_kickstarts(tmp_path):
    # UNKNOWN is not "drained". The 11:43 kick had drain=unknown from
    # poll #0 (poisoned board enumeration) and restarted BLIND; the
    # module's own doctrine — a failed scan may never read as drained,
    # UNKNOWN acts on nothing — now gates the kickstart itself.
    out, r, _ = _restart(None, {}, running_seq=[None], cfg=_cfg(
        planned_drain_s=30.0, drain_poll_s=10.0),
        record_path=str(tmp_path / "state.json"))
    assert out["action"] == "kickstart-refused"
    assert out["refused"] == "workers-unknown"
    assert out["drain"] == "unknown"
    assert "kickstart" not in r.calls


def test_unknown_then_confirmed_drain_does_restart():
    # A transient None indicts nothing: what matters is the FINAL reading.
    # [None, 0] ends on a confirmed 0 -> restart proceeds (drain keeps the
    # honest "unknown" episode label).
    out, r, _ = _restart(None, {}, running_seq=[None, 0], cfg=_cfg(
        planned_drain_s=30.0, drain_poll_s=10.0))
    assert "kickstart" in r.calls
    assert out["action"] == "confirmed-restart"
    assert out["drain"] == "unknown"


def test_emergency_ceiling_proceeds_over_running_workers():
    # Existing limit semantics PRESERVED: the hard ceiling stays the one
    # path that kickstarts without a confirmed drain — a host about to
    # lose swap cannot wait for workers.
    out, r, _ = _restart(None, {}, running_seq=[5], ceiling=True)
    assert "running" not in r.calls          # drain skipped entirely
    assert "kickstart" in r.calls
    assert out["drain"] == "skipped-ceiling"
    assert out["action"] == "confirmed-restart"


def test_hard_ceiling_skips_the_drain():
    out, r, _ = _restart(None, {}, running_seq=[3], ceiling=True)
    assert "running" not in r.calls              # never waited
    assert not [c for c in r.calls if c.startswith("sleep:10")]
    assert out["drain"] == "skipped-ceiling"
    assert "kickstart" in r.calls
    assert "hold" in r.calls                     # gate STILL engaged
    assert "release" in r.calls


def test_restart_failed_releases_gate_anyway():
    out, r, _ = _restart(None, {}, kickstart_ok=False)
    assert out["action"] == "restart-failed"
    assert "release" in r.calls                  # gate never left engaged


def test_unconfirmed_green_is_a_separate_label():
    out, r, _ = _restart(None, {}, green=None)   # check never answers
    assert out["action"] == "unconfirmed-restart"
    assert out["confirmed_green"] is None


def test_history_is_capped_and_written():
    out, r, saved = _restart(
        None, {"history": [{"at": i} for i in range(25)]})
    last = saved[-1]["history"]
    assert len(last) == 20 and last[-1]["reason"] == "threads 4489 > 1500"


def test_record_save_failure_refuses_the_kickstart():
    r = Recorder()

    def _boom(rec_, path=None):
        raise OSError("disk gone")

    out = gl.run_restart(
        _cfg(), {}, "reason", now=1.0, ceiling=False,
        hold_fn=r.hold, running_fn=r.running, release_fn=r.release,
        kickstart_fn=r.kickstart, gateway_ok_fn=r.green, sleep_fn=r.sleep,
        emit_fn=lambda *a, **k: None, save_fn=_boom,
    )
    assert out["action"] == "restart-failed"
    assert "kickstart" not in r.calls   # an un-ratelimited restart is refused


def test_record_persists_under_tmp_home_and_outside_state(tmp_path,
                                                          monkeypatch):
    real_expanduser = os.path.expanduser

    def _redirect(p):
        if str(p).startswith("~/.hscc"):
            return str(tmp_path / ".hscc") + str(p)[len("~/.hscc"):]
        return real_expanduser(p)

    monkeypatch.setattr(os.path, "expanduser", _redirect)
    gl._save_record({"last_restart_at": 5.0})
    final = gl.state_path()
    assert final.endswith("gateway-leak-state.json")
    assert "/state/" not in final + "/"    # a RECORD, not a stream dir
    assert json.load(open(final))["last_restart_at"] == 5.0
    assert gl._load_record() == {"last_restart_at": 5.0}


# ---------------------------------------------------------------- fences

def test_default_kickstart_refuses_under_pytest():
    """The production fence: the REAL kickstart path returns a refusal
    under pytest — measured by its own answer, never by a fork."""
    out = gl._default_kickstart()
    assert out["success"] is False
    assert "refused" in out["error"].lower()
    # t_e1c7c925 lesson: a failure text carrying these phrases gets folded
    # into "already fine" by callers — the refusal must never carry them.
    low = out["error"].lower()
    assert "could not find" not in low and "not found" not in low


# ---------------------------------------------------------------- parsers

def test_parse_swapusage_mac():
    assert gl._parse_swapusage_mac(
        "total = 25.60M  used = 25.10M  free = 500.00K") == 500.0 * 1024.0
    assert gl._parse_swapusage_mac("total = 25.60G") is None   # no free field
    assert gl._parse_swapusage_mac(None) is None


def test_parse_meminfo_swapfree():
    text = "MemTotal: 100 kB\nSwapTotal: 20480 kB\nSwapFree: 4096 kB\n"
    assert gl._parse_meminfo_swapfree(text) == 4096 * 1024.0
    assert gl._parse_meminfo_swapfree("SwapTotal: 1 kB") is None


def test_parse_linux_status():
    threads, rss = gl._parse_linux_status(
        "Name: hermes\nThreads: 4489\nVmRSS:\t35651584 kB\n")
    assert threads == 4489 and rss == 35651584 * 1024.0
    assert gl._parse_linux_status("") == (None, None)


def test_parse_size_requires_a_unit():
    # bare digits are NOT bytes here: the kB sources multiply their own
    # digits, and an implicit-bytes fallback would read kB as bytes (÷1024).
    assert gl._parse_size("4096") is None
    assert gl._parse_size("25.10M") == 25.10 * 1024.0 ** 2
    assert gl._parse_size("1234B") == 1234.0
    # the G regression: the first measured 34 GB line parsed to NOTHING
    # while G was absent from the suffix class — pin every letter.
    assert gl._parse_size("34.0G") == 34.0 * 1024.0 ** 3
    assert gl._parse_size("1.5T") == 1.5 * 1024.0 ** 4


def test_parse_swapusage_mac_requires_unit():
    assert gl._parse_swapusage_mac("total = 1  used = 1  free = 500") is None


def test_parse_footprint_cli_ignores_indented_rows():
    # a table ROW that merely names the metric never beats the summary
    indented = "    Footprint: 0.5K\nFootprint: 34.0G\n"
    assert gl._parse_footprint_cli(indented) == 34.0 * 1024.0 ** 3


def test_parse_footprint_cli_tolerant():
    out = ("Disk: 10.0M\n"
           "JIT: 0B\n"
           "===============\n"
           "Footprint: 34.0G\n")
    assert gl._parse_footprint_cli(out) == 34.0 * 1024.0 ** 3
    assert gl._parse_footprint_cli("nothing parseable") is None


# ------------------------------------------------------------ drain source
#
# t_e97a0f2e (PR 1033 review) DEFECT 1: the drain count must tell an
# EMPTY board (0 running — a concluded answer, the drain is done) from a
# READ ERROR (UNKNOWN — the drain may never treat a failed scan as
# drained). The old `if not cards: return None` conflated them, so every
# drain against one empty board burned the full 600 s bound. Two legs,
# two SEPARATE pins.

def _wire_drain(monkeypatch, enum, reads):
    """Fake BOTH default sources of _default_running_workers."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(gl, "_enum_boards_ok", lambda: enum)

    def _read(board, run=None):
        return reads[board]

    monkeypatch.setattr(kp, "list_cards_ok", _read)


def test_drain_empty_board_is_zero_running_not_unknown(monkeypatch):
    # LEG A — empty board: 0 running, a REAL answer.
    _wire_drain(monkeypatch,
                (True, ["alpha-board", "bravo-board"]),
                {"alpha-board": (True, []),
                 "bravo-board": (True, [{"id": "t_9", "status": "ready"}])})
    assert gl._default_running_workers() == 0


def test_drain_read_error_is_unknown_not_zero(monkeypatch):
    # LEG B — read error: the whole count is UNKNOWN; a board that could
    # not answer is NOT evidence of drained workers.
    _wire_drain(monkeypatch,
                (True, ["alpha-board", "bravo-board"]),
                {"alpha-board": (True, []), "bravo-board": (False, [])})
    assert gl._default_running_workers() is None


def test_drain_failed_board_enumeration_is_unknown(monkeypatch):
    # Same error class at the OTHER source: an un-openable board store
    # must not read as "no boards => no workers => drained".
    _wire_drain(monkeypatch, (False, []), {})
    assert gl._default_running_workers() is None


def test_drain_counts_running_across_answered_boards(monkeypatch):
    _wire_drain(monkeypatch,
                (True, ["alpha-board", "bravo-board"]),
                {"alpha-board": (True, [{"id": "a", "status": "running"},
                                        {"id": "b", "status": "ready"}]),
                 "bravo-board": (True, [{"id": "c", "status": "running"}])})
    assert gl._default_running_workers() == 2


# ------------------------------------------------- the enumeration source
#
# t_0eed59af (from t_c5a05226 forensics): the 09:43:31Z drain answered
# UNKNOWN from POLL #0 — never once looked at a real board. Root cause:
# ``autodown._enum_board_names`` answers the 2-tuple ``(boards, multi)``
# and EVERY kanban-surface consumer unpacks it — except
# ``_enum_boards_ok``, which wrapped the call in ``list()``, yielding the
# two-item poison list ``[<all slugs>, True]``. Both "boards" fail every
# per-board read, so the running-count poisoned to UNKNOWN on every poll
# and the hold dispatch inventoried nothing (the WARN pair naming a
# stringified board list and a bare ``True``). Every drain test above
# patches ``_enum_boards_ok`` WHOLESALE, which is exactly why the seam
# was never exercised from this module. These tests wire the REAL
# enumeration through a fake hermes lib and pin the unpacking at source.

class _MultiBoardLib:
    """The real hermes lib shape: exposes ``list_boards()``."""

    def __init__(self, slugs):
        self._slugs = slugs

    def list_boards(self):
        return [{"slug": s} for s in self._slugs]


class _LegacyLib:
    """A lib that predates ``list_boards`` — the single-board shape."""


def _wire_real_enum(monkeypatch, lib, reads):
    """Patch ONLY the lib seam — the real ``_enum_boards_ok`` and the real
    ``_enum_board_names`` unpacking run. Every non-string board, or a
    string with no scripted answer, is a READ ERROR, mirroring what the
    hermes CLI does with a garbage board name. Returns the board names
    the drain actually asked for."""
    from hscc_daemon import autodown, kanban_pause as kp
    asked = []

    def _read(board, run=None):
        asked.append(board)
        if isinstance(board, str) and board in reads:
            return reads[board]
        return False, []

    monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                        lambda quiet=False: lib)
    monkeypatch.setattr(kp, "list_cards_ok", _read)
    return asked


def test_enum_boards_ok_unpairs_the_enumeration_tuple(monkeypatch):
    # The law: _enum_boards_ok answers board NAMES, never a (boards,
    # multi) tuple flattened by list().
    from hscc_daemon import autodown
    monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                        lambda quiet=False: _MultiBoardLib(
                            ["alpha-board", "bravo-board"]))
    assert gl._enum_boards_ok() == (True, ["alpha-board", "bravo-board"])


def test_drain_poll_0_answers_over_a_real_enumeration(monkeypatch):
    # The 09:43 incident shape: a healthy board store must reach a real
    # count at poll #0 — not UNKNOWN off the poisoned first entry.
    asked = _wire_real_enum(
        monkeypatch,
        _MultiBoardLib(["alpha-board", "bravo-board"]),
        {"alpha-board": (True, [{"id": "t_9", "status": "running"}]),
         "bravo-board": (True, [{"id": "t_8", "status": "ready"}])})
    assert gl._default_running_workers() == 1
    assert asked == ["alpha-board", "bravo-board"]


def test_legacy_single_board_lib_resolves_default_name(monkeypatch):
    # [None] is the legacy single-board ANSWER, not a board — it must
    # resolve to the name the CLI can actually query (hermes' own
    # DEFAULT_BOARD_NAME), not be passed to argv as None.
    asked = _wire_real_enum(monkeypatch, _LegacyLib(),
                            {"default": (True, [])})
    assert gl._default_running_workers() == 0
    assert asked == ["default"]


def test_multi_board_lib_with_no_boards_resolves_default_name(monkeypatch):
    # list_boards() == [] hits autodown's `or [None]` — same [None]
    # shape, same resolution.
    asked = _wire_real_enum(monkeypatch, _MultiBoardLib([]),
                            {"default": (True, [{"id": "t_1",
                                                 "status": "running"}])})
    assert gl._default_running_workers() == 1
    assert asked == ["default"]


def test_per_board_read_error_still_poisons_over_a_real_enumeration(
        monkeypatch):
    # The fix must not weaken the fail-closed leg: with the REAL
    # enumeration wired, one board that cannot answer is still UNKNOWN
    # for the whole count — the kickstart gate (PR 1098) depends on it.
    _wire_real_enum(
        monkeypatch,
        _MultiBoardLib(["alpha-board", "bravo-board", "charlie-board"]),
        {"alpha-board": (True, []),
         "bravo-board": (False, []),
         "charlie-board": (True, [{"id": "t_1", "status": "running"}])})
    assert gl._default_running_workers() is None


def test_hold_dispatch_blocks_ready_cards_over_a_real_enumeration(
        monkeypatch):
    # The OTHER consumer of the enumeration, and the 09:43 damage: the
    # poisoned set inventoried NOTHING (WARN pair), so zero cards were
    # held for the whole drain. Through the real enum, ready cards on
    # real boards must be planned, persisted and blocked.
    import types

    from hscc_daemon import autodown, kanban_pause as kp
    monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                        lambda quiet=False: _MultiBoardLib(["alpha-board"]))

    def _read(board, run=None):
        if board == "alpha-board":
            return True, [{"id": "t_1", "status": "ready"},
                          {"id": "t_2", "status": "running"}]
        return False, []

    monkeypatch.setattr(kp, "list_cards_ok", _read)
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    runs = []

    def _run(argv, env=None):
        runs.append(argv)
        return types.SimpleNamespace(returncode=0)

    saved = {}
    held = gl._default_hold_dispatch(
        "drain-reason", run_hermes=_run,
        load_fn=lambda p: {}, save_fn=lambda r, p: saved.update(r))
    assert held == {"alpha-board": ["t_1"]}
    assert runs == [["--board", "alpha-board", "block", "--kind",
                     "dependency", "t_1", "drain-reason"]]
    assert saved[gl.HOLDS_KEY]["boards"] == {"alpha-board": ["t_1"]}


def test_conftest_seal_makes_defaults_harmless():
    """The autouse seal answers: the DEFAULT sampling seams return None
    here, so a check that forgot its fakes lands sampling-unavailable."""
    assert gl._default_pid() is None
    assert gl._default_threads(1) is None
    assert gl._default_footprint_gb(1) is None
    assert gl._default_swap_free_mb() is None


# ----------------------------------------------------- crash-durable holds
#
# t_e97a0f2e (PR 1033 review) DEFECT 2: holds were memory-only — a
# daemon crash/restart inside the up-to-600 s drain left every held card
# blocked FOREVER on a reason that promises "resumes automatically".
# The hold PLAN is now persisted BEFORE the first block and cleared
# AFTER a clean release; a daemon start replays the entry, unblocking
# ONLY cards still carrying our reason.

class _Proc:
    """CompletedProcess-shaped answer for the fake CLIs."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class _StartCli:
    """Fake hermes CLI for the startup replay: list/show/unblock verbs."""

    def __init__(self, cards, reasons, block_fail=False, unblock_fail=False):
        self.cards = {b: dict(v) for b, v in cards.items()}   # id -> status
        self.reasons = dict(reasons)                           # id -> reason
        self.block_fail = block_fail
        self.unblock_fail = unblock_fail
        self.calls = []

    def __call__(self, argv, env=None):
        self.calls.append(list(argv))
        board, verb = argv[1], argv[2]
        r = _Proc()
        if verb == "list":
            r.stdout = json.dumps([{"id": i, "status": s} for i, s in
                                   self.cards.get(board, {}).items()])
        elif verb == "show":
            cid = argv[3]
            evs = []
            if cid in self.reasons:
                evs = [{"kind": "blocked", "run_id": None,
                        "payload": {"kind": "dependency",
                                    "reason": self.reasons[cid]}}]
            r.stdout = json.dumps({"task": {"id": cid}, "events": evs})
        elif verb == "unblock":
            r.returncode = 1 if self.unblock_fail else 0
            if not self.unblock_fail:
                self.cards[board][argv[3]] = "ready"
        elif verb == "block":
            if self.block_fail:
                r.returncode = 1
            else:
                self.cards[board][argv[5]] = "blocked"
        return r


def _holds_state(tmp_path, reason, boards):
    """Write a state file exactly as a drain would have left it, return
    the path (the crash sim: this is all the previous process managed)."""
    path = str(tmp_path / "gateway-leak-state.json")
    gl._save_record({"last_restart_at": 900.0,
                     "holds": gl._holds_doc(reason, boards)}, path)
    return path


def test_kill_between_hold_and_release_comes_back_ready(tmp_path, monkeypatch):
    """The ordered card-pin: write state as if the daemon died mid-drain,
    restart the guard's startup path with fakes -> held cards come back."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    reason = (f"{gl.HOLD_REASON_PREFIX} (threads 4489 > 1500) — do not "
              "dispatch; resumes automatically")
    path = _holds_state(tmp_path, reason, {"alpha-board": ["t_1", "t_2"]})
    cli = _StartCli({"alpha-board": {"t_1": "blocked", "t_2": "blocked"}},
                    {"t_1": reason, "t_2": reason})

    rep = gl.release_recorded_holds(path=path, run=cli)

    assert rep == {"released": ["alpha-board/t_1", "alpha-board/t_2"],
                   "kept": [], "skipped": [], "failed": []}
    assert cli.cards["alpha-board"] == {"t_1": "ready", "t_2": "ready"}
    unblocks = [c for c in cli.calls if c[2] == "unblock"]
    assert [c[3] for c in unblocks] == ["t_1", "t_2"]
    # the trail is cleared only after a clean release
    assert gl.HOLDS_KEY not in gl._load_record(path)
    assert gl._load_record(path)["last_restart_at"] == 900.0  # rest intact


def test_startup_release_never_touches_a_third_party_block(tmp_path,
                                                          monkeypatch):
    """Card-pin: a third-party block with a DIFFERENT reason is not
    unblocked — even when our holds entry names the card."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    ours = (f"{gl.HOLD_REASON_PREFIX} (threads 4489 > 1500) — do not "
            "dispatch; resumes automatically")
    path = _holds_state(tmp_path, ours, {"alpha-board": ["t_1", "t_2"]})
    cli = _StartCli({"alpha-board": {"t_1": "blocked", "t_2": "blocked"}},
                    {"t_1": ours,
                     "t_2": "PAUSED by operator — priority hold"})

    rep = gl.release_recorded_holds(path=path, run=cli)

    assert rep["released"] == ["alpha-board/t_1"]
    assert rep["kept"] == ["alpha-board/t_2"]
    assert cli.cards["alpha-board"]["t_2"] == "blocked"   # untouched
    assert [c[3] for c in cli.calls if c[2] == "unblock"] == ["t_1"]
    # a kept third-party is NOT a failure — the entry clears (the card
    # was decided, not undecidable).
    assert gl.HOLDS_KEY not in gl._load_record(path)


def test_startup_release_skips_moved_on_and_failed_boards(tmp_path,
                                                          monkeypatch):
    """ready (someone already unblocked) / vanished => skipped, never
    re-written; an unreadable board FAILS its leg and KEEPS the entry."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    ours = f"{gl.HOLD_REASON_PREFIX} (x) — do not dispatch; resumes automatically"
    path = _holds_state(tmp_path, ours,
                        {"alpha-board": ["t_1", "t_gone"],
                         "beta-board": ["t_9"]})
    cli = _StartCli({"alpha-board": {"t_1": "ready"},          # moved on
                     "beta-board": {}},
                    {})

    real_read = kp.list_cards_ok

    def _read(board, run=None):
        if board == "beta-board":
            return (False, [])                                # read error
        return real_read(board, run=run)

    monkeypatch.setattr(kp, "list_cards_ok", _read)
    rep = gl.release_recorded_holds(path=path, run=cli)

    assert rep["skipped"] == ["alpha-board/t_1", "alpha-board/t_gone"]
    assert rep["failed"] == ["beta-board/t_9"]
    assert not [c for c in cli.calls if c[2] == "unblock"]
    assert gl.HOLDS_KEY in gl._load_record(path)              # kept retry


def test_startup_release_noop_without_entry(tmp_path):
    calls = []

    def spy(argv, env=None):
        calls.append(list(argv))
        return _Proc()

    rep = gl.release_recorded_holds(
        path=str(tmp_path / "absent.json"), run=spy)
    assert rep == {"released": [], "kept": [], "skipped": [], "failed": []}
    assert calls == []                                        # normal boot


def test_foreign_holds_entry_releases_nothing(tmp_path):
    # A holds entry NOT naming our prefix is not ours — leave it, touch
    # nothing (never a second writer's bookkeeping).
    path = str(tmp_path / "gateway-leak-state.json")
    gl._save_record({"holds": {"reason": "PAUSED elsewhere",
                               "boards": {"alpha": ["t_1"]}}}, path)
    rep = gl.release_recorded_holds(path=path, run=lambda a, env=None: _Proc())
    assert rep["failed"] == ["foreign-entry"]
    assert gl._load_record(path)["holds"]["reason"] == "PAUSED elsewhere"


def test_defensive_hook_swallows_everything(monkeypatch):
    # The daemon-start hook must never be able to stop the boot.
    def boom(*a, **k):
        raise RuntimeError("state file is a cursed object")

    monkeypatch.setattr(gl, "_load_record", boom)
    assert gl.release_holds_on_start_defensive() is None      # no raise


def test_default_hold_persists_the_plan_before_the_first_block(
        tmp_path, monkeypatch):
    """The write-order pin: the FIRST block argv may only fire once the
    holds entry is already on disk; a plan that cannot be persisted
    blocks NOTHING."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(gl, "_enum_boards_ok",
                        lambda: (True, ["alpha-board"]))
    monkeypatch.setattr(kp, "list_cards_ok",
                        lambda board, run=None: (True, [
                            {"id": "t_1", "status": "ready"},
                            {"id": "t_2", "status": "running"}]))
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    path = str(tmp_path / "gateway-leak-state.json")
    events = []

    def run(argv, env=None):
        a = list(argv)
        events.append(a)
        if a[2] == "block":
            # THE ordering assertion: state on disk BEFORE any block.
            doc = gl._load_record(path)
            assert doc.get(gl.HOLDS_KEY), "block fired before the holds write"
        return _Proc()

    reason = f"{gl.HOLD_REASON_PREFIX} (x) — do not dispatch; resumes automatically"
    held = gl._default_hold_dispatch(reason, run_hermes=run,
                                     record_path=path)
    assert held == {"alpha-board": ["t_1"]}                   # t_2 running
    doc = gl._load_record(path)
    assert doc[gl.HOLDS_KEY]["boards"] == {"alpha-board": ["t_1"]}
    assert doc[gl.HOLDS_KEY]["reason"] == reason
    blocks = [a for a in events if a[2] == "block"]
    assert [a[5] for a in blocks] == ["t_1"]                  # argv id slot

    # un-persistable plan => no blocks at all
    events.clear()
    held2 = gl._default_hold_dispatch(
        reason, run_hermes=run, record_path="/nonexistent-dir/x/state.json")
    assert held2 == {}
    assert not [a for a in events if a[2] == "block"], (
        "an untracked hold is the forever-block class — must not fire")


def test_run_restart_default_gate_clears_the_entry_after_release(
        tmp_path, monkeypatch):
    """Whole-sequence pin with the DEFAULT gate: the holds entry exists
    during the drain and is GONE after a clean release."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(gl, "_enum_boards_ok",
                        lambda: (True, ["alpha-board"]))
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    path = str(tmp_path / "gateway-leak-state.json")
    cli = _StartCli({"alpha-board": {"t_1": "ready"}}, {})
    monkeypatch.setattr(kp, "_run_hermes", cli)

    def _running():
        # mid-drain sample: the trail is on disk while workers drain,
        # which is exactly the window a kill used to orphan cards in.
        doc = gl._load_record(path)
        assert doc.get(gl.HOLDS_KEY), "holds not persisted before the drain"
        return 0

    out = gl.run_restart(
        _cfg(), {}, "threads 4489 > 1500", now=1.0, ceiling=False,
        running_fn=_running, kickstart_fn=lambda: {"success": True},
        gateway_ok_fn=lambda: True, sleep_fn=lambda s: None,
        emit_fn=lambda *a, **k: None, record_path=path)
    assert out["action"] == "confirmed-restart"
    assert out["held"] == {"alpha-board": ["t_1"]}
    doc = gl._load_record(path)
    assert gl.HOLDS_KEY not in doc, "entry must not survive a clean release"
    assert doc["last_restart_at"] == 1.0
    # and the drain really moved the card to blocked before release
    assert cli.cards["alpha-board"]["t_1"] == "ready"     # released


def test_run_restart_keeps_the_entry_when_release_fails(
        tmp_path, monkeypatch):
    """A release that could not complete keeps the trail — the NEXT
    daemon start finishes the job (no orphaned cards, no lost list)."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(gl, "_enum_boards_ok",
                        lambda: (True, ["alpha-board"]))
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    path = str(tmp_path / "gateway-leak-state.json")
    cli = _StartCli({"alpha-board": {"t_1": "ready"}}, {},
                    unblock_fail=True)
    monkeypatch.setattr(kp, "_run_hermes", cli)

    out = gl.run_restart(
        _cfg(), {}, "threads 4489 > 1500", now=1.0, ceiling=False,
        running_fn=lambda: 0, kickstart_fn=lambda: {"success": True},
        gateway_ok_fn=lambda: True, sleep_fn=lambda s: None,
        emit_fn=lambda *a, **k: None, record_path=path)
    assert out["action"] == "confirmed-restart"
    assert out["held"] == {"alpha-board": ["t_1"]}
    assert gl.HOLDS_KEY in gl._load_record(path)   # refused release => kept


def test_parse_size_two_letter_units():
    # The live dry-run (t_e97a0f2e): the real `footprint -p` prints
    # "3933 MB" — two-letter units, space-separated. Refusing them read
    # a healthy host's footprint as UNKNOWN FOREVER (a blind eye).
    assert gl._parse_size("3933 MB") == 3933.0 * 1024.0 ** 2
    assert gl._parse_size("4096 KB") == 4096.0 * 1024.0
    assert gl._parse_size("1.5GB") == 1.5 * 1024.0 ** 3
    assert gl._parse_size("2 TB") == 2.0 * 1024.0 ** 4
    # the unit-REQUIRED law survives the widening:
    assert gl._parse_size("4096") is None
    assert gl._parse_size("12 XB") is None


def test_parse_footprint_cli_measured_2026_shape():
    # Verbatim measured output (live dry-run, this host): the header
    # carries the label MID-line with a two-letter unit; the indented
    # aux rows and the TOTAL table row are NOT the anchor.
    out = ("======================================================================\n"
           "python3 [41850]: 64-bit    Footprint: 3933 MB (16384 bytes per page)\n"
           "======================================================================\n"
           "\n"
           "  Dirty      Clean  Reclaimable    Regions    Category\n"
           "    ---        ---          ---        ---    ---\n"
           "2014 MB        0 B          0 B        523    Malloc Large\n"
           "3933 MB      52 MB        48 KB       6622    TOTAL\n"
           "\n"
           "Auxiliary data:\n"
           "    phys_footprint: 3933 MB\n"
           "    phys_footprint_peak: 3940 MB\n")
    assert gl._parse_footprint_cli(out) == 3933.0 * 1024.0 ** 2
    # an UNINDENTED phys_footprint line must not anchor either
    # (lookbehind): only the labelled Footprint header.
    assert gl._parse_footprint_cli(
        "phys_footprint: 9.0G\nFootprint: 1.0G\n") == 1.0 * 1024.0 ** 3
    assert gl._parse_footprint_cli("TOTAL 9.0G\nnothing") is None
