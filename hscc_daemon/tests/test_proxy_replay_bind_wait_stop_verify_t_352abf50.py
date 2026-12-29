"""The replay bind-wait matches the measured start; a lying stop is verified.

WHY THIS EXISTS (t_352abf50, two measured proxy-watchdog defects)
-----------------------------------------------------------------
(a) The detached replay after a dead :4000 waited only 20 s
    (``PROXY_REPAIR_VERIFY_WAIT_S``) for the port to bind, but
    ``sparkrun proxy start`` — fleet discovery, then ``uv tool uvx litellm``
    cold-start — measures ~40-60 s on this fleet. Every replay therefore
    logged FAILED while the proxy was ACTUALLY STILL COMING UP, the durable
    streak climbed (96 attempts logged), and :4000 stayed dead behind only a
    stall alarm. The replay deadline is now ``PROXY_REPLAY_BIND_WAIT_S``
    (a generous envelope over the measured start): a replay that binds at
    ANY point before it resolves as success with no streak increment, and
    only a deadline-exceeded replay is a failure. The in-flight window —
    while an alive replay child shields a second spawn — follows the same
    deadline, so a still-starting replay is never judged mid-flight.

(b) ``sparkrun proxy stop`` printed 'Proxy stopped' and left BOTH recorded
    litellm PIDs alive with :4000 answering nothing — every later start was
    refused "already running". ``_proxy_stop_and_verify`` now owns the
    repair path's stop leg: the recorded PIDs must MEASURE gone, the port is
    re-read, and a lying stop escalates TERM -> KILL on EXACTLY the
    recorded set — never a broad pkill, never a PID outside the snapshot.

WHAT EACH PIN IS
----------------
(a1) the default replay deadline is the pinned 120 s envelope;
(a2) a fake start that binds at t+50 s: the OLD 20 s window reddens it,
     the default resolves it verified/success (and a success row is what
     clears the streak — the streak-clearing code path is the existing
     t_e2f9a9ad pin, exercised here as verified-true at (a2));
(a3) a never-binder fails ONLY at the deadline, and the poll is bounded;
(a4) an alive replay child 70 s after issue (past the old 60 s
     down-window, inside the replay deadline) stays IN FLIGHT — observed,
     not re-spawned, not struck; a past-deadline row releases; a dead
     child releases at once.
(b1) a stop that really stopped signals NOTHING (the control);
(b2) a lying stop leaves the two recorded PIDs live → TERM then KILL, on
     exactly {wrapper, child}, in that order, and reports free;
(b3) a PID outside the recorded set is never signalled, and a port owner
     outside the set is reported, not touched;
(b4) a survivor of both signals surfaces as ok=False — no false 'stopped';
(b5) the recorded snapshot = tracked + proven-descendant litellm listener,
     and nothing else (foreign listener excluded, hollow record empty);
(b6) the integration: inside ``_proxy_repair_orphan``, a lying
     ``sparkrun proxy stop`` is escalated and the repair continues.

SAFETY (the no-live rule)
-------------------------
No sparkrun, no lsof, no real PID table, no :4000, no os.kill: every
external touch (Popen, listener probe, liveness, signal, clock, sleep,
run_cmd) is an injected fake or a monkeypatched module seam. State goes to
a tmp ``STATE_DIR``. ``send_macos_notification``/``emit_event`` are
autouse-stubbed.
"""

import datetime
import signal

import pytest

from hscc_daemon import health
from hscc_daemon import state as state_mod

WRAPPER = 4101      # sparkrun's tracked uvx-wrapper PID (the record)
CHILD = 4102        # its litellm child holding :4000 (the other one)
FOREIGN = 31337     # a listener NOT in the recorded set
GATEWAY_CMD = "litellm --config /tmp/fake-litellm_config.yaml --port 4000"


@pytest.fixture(autouse=True)
def no_operator_noise(monkeypatch):
    monkeypatch.setattr(
        health, "send_macos_notification",
        lambda *a, **k: True)
    monkeypatch.setattr(
        health, "emit_event", lambda *a, **k: True)


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_DIR", str(tmp_path / "state"))
    state_mod.ensure_state_dir()
    return tmp_path / "state"


class _Spawned:
    pid = 9100


def _no_deadlock():
    """Neutral deadlock leg.

    t_352abf50 pins replay TIMING/stop-verification only; the
    stale-state-break behaviour (dead tracked pid -> `proxy stop` first)
    is pinned in test_proxy_replay_stale_state_t_9c8528df.py. Left to its
    default the t_9c8528df leg would run the real _proxy_tracked_pid
    (a sparkrun-shaped run_cmd) in THIS no-subprocess suite.
    """
    return {"attempted": False, "cleared": False}


@pytest.fixture
def fake_spawn(monkeypatch, tmp_state):
    """Detach seam: no child is ever created; the log dir exists.

    t_c55dd0fd (F1): verification now proves IDENTITY — the owner's chain
    must reach the spawn PID. These rigs are 4101/4102-style numbers that
    are not real processes, so the ancestry table is a rig too: the CHILD
    that binds :4000 is a depth-1 descendant of the fake replay child.
    """
    monkeypatch.setattr(health, "_proxy_launch_env", lambda: {})
    monkeypatch.setattr(health, "_proxy_popen",
                        lambda argv, **k: _Spawned())
    monkeypatch.setattr(health, "_proc_ppid",
                        lambda pid: _Spawned.pid if pid == CHILD else None)
    return _Spawned


class _Clock:
    """Manual monotonic clock: tests push time forward between polls."""

    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def advance(self, dt):
        self.t += dt


# ── (a) the replay bind deadline ────────────────────────────────────────────

def test_a1_default_replay_deadline_is_the_pinned_envelope():
    # Fleet-measured start 40-60 s; the window carries a ~2x envelope and
    # the incident's 20 s value is GONE from this path.
    assert health.PROXY_REPLAY_BIND_WAIT_S == 120.0
    assert health.PROXY_REPLAY_BIND_WAIT_S >= 2 * 60


def test_a2_binder_at_t_plus_50s_old_window_reddens_default_succeeds(
        fake_spawn):
    clock = _Clock()
    start = clock.t

    def listener():
        # The fleet-measured shape: binds at t+50 s, nothing before.
        if clock.now() - start >= 50:
            return CHILD, GATEWAY_CMD
        return None, None

    # PRE-FIX BEHAVIOUR, encoded: the same scenario under the old 20 s
    # window is a FAILED verdict over a proxy that was still coming up.
    pre = health._proxy_replay_and_verify(
        ["sparkrun", "proxy", "start"], wait_s=20, listener_fn=listener,
        sleep_fn=clock.advance, time_fn=clock.now, deadlock_fn=_no_deadlock)
    assert pre["verified"] is False and pre["ok"] is False
    assert clock.now() - start == 20  # the old window gave up at 20 s, at t+50 still fine

    # POST-FIX: default wait, identical scenario — resolves as SUCCESS.
    clock2 = _Clock()
    start2 = clock2.t

    def listener2():
        if clock2.now() - start2 >= 50:
            return CHILD, GATEWAY_CMD
        return None, None

    res = health._proxy_replay_and_verify(
        ["sparkrun", "proxy", "start"], listener_fn=listener2,
        sleep_fn=clock2.advance, time_fn=clock2.now,
        deadlock_fn=_no_deadlock)
    assert res["verified"] is True and res["ok"] is True
    assert res["proxy_down"] is False
    # (a2 cont.) a verified replay row is the row that zeroes the streak —
    # check_proxy clears it only through verified+ok (t_e2f9a9ad pin); this
    # is the outcome that path consumes: no failure was produced to strike.
    assert clock2.now() - start2 < 120, "resolved before the deadline"


def test_a3_never_binder_fails_only_at_the_deadline_and_stays_bounded(
        fake_spawn):
    clock = _Clock()
    start = clock.t
    res = health._proxy_replay_and_verify(
        ["sparkrun", "proxy", "start"], listener_fn=lambda: (None, None),
        sleep_fn=clock.advance, time_fn=clock.now, deadlock_fn=_no_deadlock)
    assert res["verified"] is False and res["ok"] is False
    assert res["proxy_down"] is True
    # BOUNDED poll: gave up AT the deadline, not before (pre-fix: 20 s) and
    # never open-ended.
    assert clock.now() - start == 120
    assert "deadline exceeded" in res["output"]


# ── (a4) the in-flight window tracks the replay deadline ───────────────────

def _seed_issued_row(age_s, pid=9100):
    issued = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(seconds=age_s)).isoformat()
    state_mod.write_state("proxy", {
        "restart_state": "issued", "restart_issued_at": issued,
        "restart_pid": pid, "restart_argv": ["sparkrun", "proxy", "start"],
    })


def test_a4_alive_child_past_down_window_stays_in_flight(tmp_state,
                                                         monkeypatch):
    _seed_issued_row(70)
    monkeypatch.setattr(health, "_proxy_pid_alive", lambda pid: True)
    # 70 s: PAST the old 60 s down-window (pre-fix: released → next tick
    # re-spawned and re-struck a replay minutes from binding), INSIDE the
    # replay deadline → still in flight: observed only.
    assert health._proxy_restart_in_flight()["pid"] == 9100


def test_a4b_past_the_replay_deadline_the_row_releases(tmp_state,
                                                       monkeypatch):
    _seed_issued_row(130)
    monkeypatch.setattr(health, "_proxy_pid_alive", lambda pid: True)
    assert health._proxy_restart_in_flight() is None


def test_a4c_dead_child_releases_immediately(tmp_state, monkeypatch):
    _seed_issued_row(5)
    monkeypatch.setattr(health, "_proxy_pid_alive", lambda pid: False)
    assert health._proxy_restart_in_flight() is None


# ── (b) the verified stop ───────────────────────────────────────────────────

class _KillTable:
    """Liveness/signal fakes: a table of PIDs with the signals they obey."""

    def __init__(self, obey):
        # obey: {pid: signal or None that kills it} — None never dies.
        self.obey = dict(obey)
        self.alive = {p: True for p in self.obey}
        self.signals = []

    def alive_fn(self, pid):
        return bool(self.alive.get(int(pid)))

    def signal_fn(self, pid, sig):
        self.signals.append((int(pid), int(sig)))
        if self.obey.get(int(pid)) == sig:
            self.alive[int(pid)] = False
        return True


def _run(recorded, table, listener=(None, None), stop_output="Proxy stopped"):
    calls = {"stop": 0}

    def run_stop_fn():
        calls["stop"] += 1
        return {"ok": True, "output": stop_output}

    clock = _Clock()
    res = health._proxy_stop_and_verify(
        recorded, run_stop_fn=run_stop_fn,
        listener_fn=lambda: listener,
        alive_fn=table.alive_fn, signal_fn=table.signal_fn,
        sleep_fn=clock.advance, time_fn=clock.now,
        wait_s=5, kill_wait_s=2)
    return res, calls


def test_b1_honest_stop_never_signals():
    table = _KillTable({WRAPPER: signal.SIGTERM, CHILD: signal.SIGTERM})
    table.alive[WRAPPER] = False
    table.alive[CHILD] = False
    res, calls = _run([WRAPPER, CHILD], table)
    assert calls["stop"] == 1
    assert table.signals == [], "a stop that worked was still escalated"
    assert res["ok"] is True and res["escalated"] == []


def test_b2_lying_stop_escalates_term_then_kill_on_exactly_the_recorded():
    table = _KillTable({WRAPPER: signal.SIGTERM,   # dies on TERM
                        CHILD: signal.SIGKILL})   # ignores TERM, dies on KILL
    res, _ = _run([WRAPPER, CHILD], table)
    assert table.signals == [
        (WRAPPER, int(signal.SIGTERM)),
        (CHILD, int(signal.SIGTERM)),
        (CHILD, int(signal.SIGKILL)),
    ]
    assert res["escalated"] == [WRAPPER, CHILD]
    assert res["killed"] == [CHILD]
    assert res["still_alive"] == [] and res["recorded_gone"] is True
    assert res["ok"] is True
    assert res["port_owner"] is None, "reports the port free, honestly"


def test_b3_pid_outside_the_recorded_set_is_never_signalled():
    # 9999 lives but is NOT recorded; FOREIGN holds the port after stop.
    table = _KillTable({WRAPPER: signal.SIGTERM, 9999: None})
    res, _ = _run([WRAPPER], table, listener=(FOREIGN, GATEWAY_CMD))
    assert [pid for pid, _sig in table.signals] == [WRAPPER], \
        "escalation touched a PID outside the recorded set"
    # The foreign owner is SURFACED, not touched — it is the reap's domain.
    assert res["port_owner"] == FOREIGN
    assert res["recorded_gone"] is True


def test_b4_survivor_of_both_signals_surfaces_as_not_ok():
    table = _KillTable({WRAPPER: None})   # ignores TERM and KILL
    res, _ = _run([WRAPPER], table)
    assert table.signals == [(WRAPPER, int(signal.SIGTERM)),
                             (WRAPPER, int(signal.SIGKILL))]
    assert res["ok"] is False and res["recorded_gone"] is False
    assert res["still_alive"] == [WRAPPER], \
        "a survivor must be surfaced, never reported as stopped"


def test_b5_recorded_snapshot_is_tracked_plus_proven_child(tmp_state,
                                                           monkeypatch):
    monkeypatch.setattr(health, "_proxy_tracked_pid", lambda: WRAPPER)
    monkeypatch.setattr(health, "_proxy_listener",
                        lambda: (CHILD, GATEWAY_CMD))
    monkeypatch.setattr(health, "_pid_is_tracked_or_descendant",
                        lambda pid, tracked, max_hops=None:
                        pid == CHILD and tracked == WRAPPER)
    assert health._proxy_recorded_gateway_pids() == [WRAPPER, CHILD]

    # A listener NOT proven descended is foreign: never in the set.
    monkeypatch.setattr(health, "_pid_is_tracked_or_descendant",
                        lambda pid, tracked, max_hops=None: False)
    assert health._proxy_recorded_gateway_pids() == [WRAPPER]

    # Hollow record: nothing is recorded, this path signals nothing.
    monkeypatch.setattr(health, "_proxy_tracked_pid", lambda: None)
    assert health._proxy_recorded_gateway_pids() == []


def test_b6_repair_orphan_escalates_a_lying_stop_and_continues(tmp_state,
                                                               monkeypatch):
    """The repair path end-to-end: lying stop → recorded-only escalation →
    reap → start → verified. No real signal, CLI, port or PID table is
    touched; the escalation proof is the recorded signal sequence."""
    table = _KillTable({WRAPPER: signal.SIGTERM, CHILD: signal.SIGKILL})
    monkeypatch.setattr(health, "PROXY_STOP_VERIFY_WAIT_S", 0.0)
    monkeypatch.setattr(health, "PROXY_STOP_KILL_WAIT_S", 0.0)
    monkeypatch.setattr(health, "PROXY_REPAIR_VERIFY_WAIT_S", 0.0)
    monkeypatch.setattr(health, "_proxy_launch_env", lambda: {})
    monkeypatch.setattr(health, "_archive_proxy_log_before_restart",
                        lambda reason: None)
    monkeypatch.setattr(health, "_proxy_signal", table.signal_fn)

    stopped = {"value": False}

    def listener():
        if stopped["value"]:
            # after the repair's start, the NEW wrapper's child serves
            return (CHILD + 20000, GATEWAY_CMD)
        return (CHILD, GATEWAY_CMD)

    monkeypatch.setattr(health, "_proxy_listener", listener)
    monkeypatch.setattr(health, "_proxy_tracked_pid",
                        lambda: 4242 if stopped["value"] else WRAPPER)
    monkeypatch.setattr(health, "_proc_alive", table.alive_fn)
    monkeypatch.setattr(health, "_pid_is_tracked_or_descendant",
                        lambda pid, tracked, max_hops=None: True)
    monkeypatch.setattr(health, "_pid_ancestry_walk",
                        lambda owner, tracked, max_hops=None: (True, 1))

    issued = []

    def fake_run_cmd(argv, **kw):
        issued.append(list(argv))
        if argv[1:3] == ["proxy", "stop"]:
            stopped["value"] = True
            return {"ok": True, "rc": 0, "output": "Proxy stopped"}
        return {"ok": True, "rc": 0, "output": "started"}

    monkeypatch.setattr(health, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(health.sparkrun_bin, "exec_argv",
                        lambda argv: list(argv))

    res = health._proxy_repair_orphan(["192.0.2.30"])

    assert [a[1:3] for a in issued] == [["proxy", "stop"], ["proxy", "start"]]
    assert table.signals == [
        (WRAPPER, int(signal.SIGTERM)),
        (CHILD, int(signal.SIGTERM)),
        (CHILD, int(signal.SIGKILL)),
    ], "lying stop must escalate on the recorded PIDs only"
    assert res["ok"] is True and res["verified"] is True, res
