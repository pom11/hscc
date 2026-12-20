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


def test_config_override_and_clamp(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text(json.dumps({
        "threads_threshold": 999,        # legal (> floor 100)
        "footprint_gb_threshold": 0.5,   # below floor 1.0 -> default
        "rate_limit_s": "six hours",     # wrong type -> default
        "unrelated_key": "ignored",
    }))
    cfg = gl.load_config(path=str(f))
    assert cfg["threads_threshold"] == 999
    assert cfg["footprint_gb_threshold"] == 8.0   # clamped to default
    assert cfg["rate_limit_s"] == 21600.0         # junk -> default
    assert "unrelated_key" not in cfg


def test_config_corrupt_is_defaults(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text("{not json")
    assert gl.load_config(path=str(f)) == gl.CONFIG_DEFAULTS


# ---------------------------------------------------------------- verdict

def test_evaluate_healthy():
    ev = gl.evaluate_sample(40, 0.85, 12000.0, _cfg())
    assert ev == {"sampling_ok": True, "breach": False, "ceiling": False,
                  "reasons": []}


def test_evaluate_threads_breach():
    ev = gl.evaluate_sample(4489, 0.9, 12000.0, _cfg())
    assert ev["breach"] and not ev["ceiling"]
    assert "4489" in ev["reasons"][0]


def test_evaluate_footprint_breach():
    ev = gl.evaluate_sample(10, 34.0, 12000.0, _cfg())
    assert ev["breach"]
    assert "34.0 GB > 8.0 GB" in ev["reasons"][0]


def test_evaluate_ceiling_under_swap_floor():
    ev = gl.evaluate_sample(20, 1.0, 400.0, _cfg())
    assert ev["ceiling"] and not ev["breach"]


def test_evaluate_unknowns_never_breach():
    ev = gl.evaluate_sample(None, None, None, _cfg())
    assert not ev["sampling_ok"] and not ev["breach"] and not ev["ceiling"]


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


# ---------------------------------------------------------------- restart

def _restart(tmp_path, rec, now=1000.0, ceiling=False, cfg=None, **over):
    r = over.pop("r", None) or Recorder(**over)
    saved = []
    out = gl.run_restart(
        cfg or _cfg(), rec, "threads 4489 > 1500", now=now, ceiling=ceiling,
        hold_fn=r.hold, running_fn=r.running, release_fn=r.release,
        kickstart_fn=r.kickstart, gateway_ok_fn=r.green, sleep_fn=r.sleep,
        emit_fn=lambda *a, **k: None,
        save_fn=lambda rec_, path=None: saved.append(dict(rec_)),
    )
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


def test_drain_timeout_is_bounded_and_restarts_anyway():
    # 3 running FOREVER, drain_timeout 30 / poll 10 -> 3 polls, then restart
    out, r, _ = _restart(None, {}, running_seq=[3], cfg=_cfg(
        drain_timeout_s=30.0, drain_poll_s=10.0))
    sleeps = [c for c in r.calls if c.startswith("sleep")]
    assert len(sleeps) == 3 and out["drain"] == "timeout"
    assert "kickstart" in r.calls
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


def test_conftest_seal_makes_defaults_harmless():
    """The autouse seal answers: the DEFAULT sampling seams return None
    here, so a check that forgot its fakes lands sampling-unavailable."""
    assert gl._default_pid() is None
    assert gl._default_threads(1) is None
    assert gl._default_footprint_gb(1) is None
    assert gl._default_swap_free_mb() is None
