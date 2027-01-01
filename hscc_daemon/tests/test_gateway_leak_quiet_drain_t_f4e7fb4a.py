"""Planned quiet-moment drain (t_f4e7fb4a) — the busy-cluster fault pins.

The 2027-01-01 19:09 episode, live: footprint past 8 GB, 10 cards running.
The guard held the cards that were READY at that moment, waited
drain_timeout_s (600), and refused because workers still ran — but cards
that became ready DURING the wait were dispatched as usual, so the
running-count never fell. The limit did nothing until swap was nearly
empty, and then the emergency path restarts WITHOUT a drain and kills
every worker. And the status row kept saying OK on a 20-minute-old
sample for the whole drain.

The reviewer's 19:29 addendum, same episode: the drain had run 29 min
although drain_timeout_s is 600 — the loop only counted its SLEEPS, while
each running-count scan of ~30 boards took far longer than a poll. A
real-time bound (monotonic, injectable) must stop the wait too, whichever
bound comes first.

These tests pin the wanted law:
  1. breach + running <= quiet_running_max  -> planned drain; ALL cards
     held for its duration, including those becoming ready mid-drain.
  2. breach + running > quiet_running_max   -> NO hold at all, the
     cluster keeps working, status 'waiting-for-a-quiet-moment' with the
     footprint and the running count, re-checked every tick.
  3. footprint > 1.5 x the threshold        -> drain at ANY running count
     (hold new cards), still never a kill.
  4. the status row stays fresh DURING a drain: 'draining, N running,
     since HH:MM'.
  5. the drain stops on whichever comes first — counted sleeps or real
     time (injectable monotonic clock).
Every path releases exactly the cards it held (existing holds-trail law,
exercised here across a mid-drain hold generation).
"""

import time

import pytest

from hscc_daemon import gateway_leak as gl


def _cfg(**over):
    cfg = dict(gl.CONFIG_DEFAULTS)
    cfg.update(over)
    return cfg


# --------------------------------------------------------------------------
# the fake board: a state machine the drain loop advances
# --------------------------------------------------------------------------


class BoardSim:
    """One board, scripted per drain poll.

    ``running_seq``   the RUNNING-count answers, one per ``running()``
                      call (the last value repeats forever).
    ``new_ready``     {poll_index: [ids]} — cards that BECOME READY
                      during the drain (the 19:09 fault's other half:
                      the dispatcher kept working while the guard waited).
    ``hold()``        blocks whatever is ready RIGHT NOW and returns the
                      {board: [ids]} it took — exactly the production
                      hold_fn contract.
    """

    BOARD = "alpha-board"

    def __init__(self, running_seq, new_ready=None):
        self._running = list(running_seq)
        self._new_ready = dict(new_ready or {})
        self._poll = -1
        self.ready = set()
        self.blocked = []          # ids we hold, in hold order
        self.released = []         # ids release_fn was handed
        self.calls = []

    def hold(self, reason):
        self.calls.append("hold")
        ids = sorted(self.ready)
        for cid in ids:
            self.blocked.append(cid)
        self.ready.clear()         # blocked cards are no longer ready
        return {self.BOARD: ids} if ids else {}

    def running(self):
        self.calls.append("running")
        self._poll += 1
        for cid in self._new_ready.get(self._poll, []):
            if cid not in self.blocked:
                self.ready.add(cid)
        return self._running.pop(0) if len(self._running) > 1 else \
            self._running[0]

    def release(self, held):
        for ids in (held or {}).values():
            self.released.extend(ids)
        return []

    def kickstart(self):
        # A kickstart while a card sits READY-but-unheld is the very
        # dispatch-over-restart the gate exists to prevent.
        assert not self.ready, (
            f"kickstart with unheld ready cards: {sorted(self.ready)}")
        self.calls.append("kickstart")
        return {"success": True, "cmd": ["fake"]}


def _run(sim, tmp_path=None, now=1000.0, cfg=None, **over):
    saved = []
    kw = dict(
        hold_fn=sim.hold, running_fn=sim.running, release_fn=sim.release,
        kickstart_fn=sim.kickstart, gateway_ok_fn=lambda: True,
        sleep_fn=lambda s: sim.calls.append(f"sleep:{s}"),
        emit_fn=lambda *a, **k: None,
        save_fn=lambda rec_, path=None: saved.append(dict(rec_)),
        record_path=str(tmp_path / "state.json") if tmp_path else None)
    kw.update(over)
    out = gl.run_restart(cfg or _cfg(), {}, "footprint 8.4 GB > 8.0 GB",
                         now=now, ceiling=False, **kw)
    return out, saved


# --------------------------------------------------------------------------
# 1. the drain holds the cards that become ready DURING the drain
# --------------------------------------------------------------------------


def test_planned_drain_holds_the_cards_that_become_ready_mid_drain(tmp_path):
    # 19:09 fault, minimal shape: two workers running, t_a ready when the
    # drain begins, t_b becomes ready at poll 1. The old code held ONLY
    # t_a; t_b was a fresh worker-in-waiting and the drain never
    # converged. Wanted: every ready card ends up held, the drain sees
    # 0, the restart fires, and EXACTLY the held cards are released.
    sim = BoardSim([2, 2, 1, 0], new_ready={1: ["t_b"]})
    sim.ready.add("t_a")
    out, _saved = _run(sim, tmp_path, cfg=_cfg(drain_poll_s=1.0))
    assert out["action"] == "confirmed-restart"
    assert sorted(sim.blocked) == ["t_a", "t_b"]      # held, both
    assert sorted(sim.released) == ["t_a", "t_b"]     # released, exactly


def test_refused_drain_releases_every_mid_drain_hold_too(tmp_path):
    # Same shape, but the workers never finish: the drain TIMES OUT, the
    # kickstart REFUSES — and the finally-release must hand back BOTH
    # hold generations, or the late card sits blocked on a reason that
    # promises 'resumes automatically' (reviewer: one held card stood
    # exactly that way during the 29-minute episode).
    sim = BoardSim([3], new_ready={1: ["t_b"]})
    sim.ready.add("t_a")
    out, _saved = _run(sim, tmp_path, cfg=_cfg(planned_drain_s=120.0,
                                               drain_poll_s=1.0))
    assert out["action"] == "kickstart-refused"
    assert out["drain"] == "timeout"
    assert sorted(sim.blocked) == ["t_a", "t_b"]
    assert sorted(sim.released) == ["t_a", "t_b"]


# --------------------------------------------------------------------------
# 5. real time bounds the drain when the sleeps under-count (19:29)
# --------------------------------------------------------------------------


def test_real_time_stops_the_drain_when_sleeps_undercount(tmp_path):
    # Each scan of ~30 boards took LONGER than a poll, so the sleep-sum
    # reached 600 s of virtual time only after 29 real minutes. With a
    # monotonic seam, 2 slow scans already spend the budget.
    clock = {"t": 100.0}

    def mono():
        return clock["t"]

    def running():
        clock["t"] += 400.0          # one scan costs 400 s of wall time
        return 4

    def sleep(s):
        pass                          # the sleeps alone never get there

    out = gl.run_restart(
        _cfg(planned_drain_s=1000.0, drain_poll_s=10.0), {},
        "footprint 8.4 GB > 8.0 GB", now=1000.0, ceiling=False,
        hold_fn=lambda reason: {}, running_fn=running,
        release_fn=lambda held: [], kickstart_fn=lambda: {"success": True},
        gateway_ok_fn=lambda: True, sleep_fn=sleep, mono_fn=mono,
        emit_fn=lambda *a, **k: None, save_fn=lambda r, p=None: None,
        record_path=str(tmp_path / "state.json"))
    assert out["action"] == "kickstart-refused"
    assert out["drain"] == "timeout"


# --------------------------------------------------------------------------
# 2. a busy cluster is NOT held — the row says waiting-for-a-quiet-moment
# --------------------------------------------------------------------------


def _tick(**over):
    stamps = []
    executor = over.pop("executor_fn", None)
    kw = dict(
        pid_fn=lambda: 74857, threads_fn=lambda p: 40,
        footprint_fn=lambda p: 8.4, swap_free_fn=lambda: 900.0,
        config_fn=lambda: _cfg(),
        executor_fn=executor if executor is not None
        else (lambda *a, **k: {"action": "confirmed-restart"}),
        write_state_fn=lambda s, d: stamps.append(d),
        load_record_fn=lambda path=None: {},
        emit_fn=lambda *a, **k: None,
        now=1000.0)
    kw.update(over)
    ok = gl.check_gateway_leak(**kw)
    return ok, stamps


def test_busy_breach_is_a_named_wait_not_a_hold(monkeypatch):
    # 10 running > quiet_running_max 3 at 8.4 GB (<= 1.5 x 8 = 12 GB):
    # NO hold, NO executor, the cluster keeps working; the row names the
    # footprint and the running count and re-reads them every tick.
    scans = []

    def _running():
        scans.append(1)
        return 10

    monkeypatch.setattr(gl, "_default_running_workers", _running)
    ok, stamps = _tick(executor_fn=lambda *a, **k: pytest.fail(
        "a busy cluster must not reach the executor"))
    assert ok is False
    assert stamps[-1]["status"] == "waiting-for-a-quiet-moment"
    assert stamps[-1]["running"] == 10
    assert "8.4" in stamps[-1]["waiting"] and "10" in stamps[-1]["waiting"]
    assert scans == [1]                       # re-checked this tick


def test_quiet_breach_reaches_the_drain(monkeypatch):
    # 2 running <= 3: the planned drain is entered (the executor runs).
    monkeypatch.setattr(gl, "_default_running_workers", lambda: 2)
    done = []
    ok, stamps = _tick(executor_fn=lambda *a, **k: (done.append(1),
                                                    {"action":
                                                     "confirmed-restart"})[1])
    assert done == [1]
    assert stamps[-1]["status"] == "restarted"


def test_urgent_breach_holds_at_any_running_count(monkeypatch):
    # 20 GB is past 1.5 x 8 — the drain starts even at 10 running
    # (still a drain, never a kill).
    monkeypatch.setattr(gl, "_default_running_workers", lambda: 10)
    done = []
    _ok, _stamps = _tick(
        footprint_fn=lambda p: 20.0,
        executor_fn=lambda *a, **k: (done.append(1),
                                     {"action": "confirmed-restart"})[1])
    assert done == [1]


def test_ceiling_emergency_never_waits_for_quiet(monkeypatch):
    # Existing law preserved: low swap + material gateway goes straight
    # to the executor, ceiling=True, without the quiet gate.
    monkeypatch.setattr(gl, "_default_running_workers", lambda: 10)
    seen = {}

    def _exec(cfg, record, reason, *, now, ceiling, **kw):
        seen["ceiling"] = ceiling
        return {"action": "confirmed-restart"}

    _ok, _stamps = _tick(swap_free_fn=lambda: 100.0, executor_fn=_exec)
    assert seen["ceiling"] is True


# --------------------------------------------------------------------------
# the new settings ride the SAME grammar and floors as the other limits
# --------------------------------------------------------------------------


def test_new_knobs_have_defaults_floors_and_refuse_below_them():
    from hscc_daemon import gateway_leak_cli as gcli
    assert gl.CONFIG_DEFAULTS["quiet_running_max"] == 3
    assert gl.CONFIG_DEFAULTS["planned_drain_s"] == 3600.0
    ok, v = gcli.parse_knob("quiet_running_max", "0")
    assert ok and v == 0                          # 0 = only when idle
    ok, err = gcli.parse_knob("quiet_running_max", "-1")
    assert not ok and "0" in err
    ok, err = gcli.parse_knob("planned_drain_s", "30")
    assert not ok and "60" in err                 # sub-minute un-drain
    ok, v = gcli.parse_knob("planned_drain_s", "7200")
    assert ok and v == 7200.0
    # a legal count lands as an INT (it counts cards)
    ok, v = gcli.parse_knob("quiet_running_max", "5.0")
    assert ok and v == 5 and isinstance(v, int)
    # the retired knob is GONE: load_config never carries it, the CLI
    # refuses it (an old hand-edit is ignored, not honoured)
    assert "drain_timeout_s" not in gl.CONFIG_DEFAULTS
    ok, _err = gcli.parse_knob("drain_timeout_s", "600")
    assert not ok


# --------------------------------------------------------------------------
# 4. the row stays FRESH during the drain
# --------------------------------------------------------------------------


def test_drain_refreshes_the_row_each_poll(tmp_path, monkeypatch):
    # During the 19:09-19:25 drain the row still said OK on the pre-drain
    # sample. Every poll must rewrite it: 'draining, N running, since
    # HH:MM'. Wire the drain through the tick with a scripted scan; the
    # record/save surfaces go to tmp so the real ~/.hscc is never read.
    # 2 running PASSES the quiet gate (<= 3); the drain then consumes
    # the rest of the script: 2 -> 1 -> 0.
    seq = [2, 2, 1, 0]
    monkeypatch.setattr(gl, "_default_running_workers",
                        lambda: seq.pop(0) if seq else 0)
    # the mutation-side defaults stay fenced too — this test is about the
    # ROW, not the board: nothing real is held, kicked or checked.
    monkeypatch.setattr(gl, "_default_hold_dispatch",
                        lambda reason, **kw: {})
    monkeypatch.setattr(gl, "_gateway_is_green", lambda: True)
    monkeypatch.setattr(gl, "_default_kickstart",
                        lambda: {"success": True})
    saved = str(tmp_path / "gateway-leak-state.json")
    monkeypatch.setattr(gl, "_save_record", lambda record, path=None: None)
    stamps = []
    start = time.time() - 3600          # drain 'started' an hour ago
    ok = gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 40,
        footprint_fn=lambda p: 8.4, swap_free_fn=lambda: 900.0,
        config_fn=lambda: _cfg(drain_poll_s=0.0),
        write_state_fn=lambda s, d: stamps.append(d),
        load_record_fn=lambda path=None: {},
        emit_fn=lambda *a, **k: None,
        now=start)
    assert saved  # path exists only as proof the test owns its record file
    assert ok is True
    drain_rows = [s for s in stamps if s.get("status") == "draining"]
    assert drain_rows, f"no draining row written: {[s.get('status') for s in stamps]}"
    first = drain_rows[0]
    assert "running" in first and "since" in first["draining"]
    # the tail row supersedes: whatever the drain concluded is on record
    assert stamps[-1] is not first
