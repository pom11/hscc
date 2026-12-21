"""Replay deadlock break: dead state.yaml pid -> `sparkrun proxy stop` FIRST.

WHY THIS EXISTS (t_9c8528df, measured outage 2026-12-21)
--------------------------------------------------------
After the 05:08:58Z GREEN->UNHEALTHY verdict and a failed `--restart`,
THREE detached replays of ``sparkrun proxy start --port 4000 --cluster
hscc`` each died on ``Proxy is already running (PID 75257)`` —
sparkrun's proxy state still carried the DEAD pid 75257 with
``stop_requested: true``. THE DEADLOCK: after a failed restart, replay can
never succeed — stale state says "already running", reality says dead.
The reviewer recovered BY HAND: `sparkrun proxy stop` (cleared the stale
state) -> start -> 200 in 10s.

THE BREAK (health._proxy_clear_stale_state_before_replay, run at the top of
every `_proxy_replay_and_verify`): the tracked pid is read through
sparkrun's own CLI surface (`proxy status --json` via _proxy_tracked_pid —
no state.yaml parsing), LIVENESS of that pid decides (never
stop_requested), and a stale record is cleared via
``sparkrun proxy stop`` BEFORE the replay spawns.

WHAT EACH PIN IS
----------------
(s1) incident shape — dead tracked pid, no listener: the run_cmd seam sees
     `proxy stop` BEFORE the popen seam sees the replayed `proxy start`
     (the measured recovery order, machine-checked);
(s2) a LIVE tracked pid: no stop — a working proxy is never stopped;
(s3) dead tracked pid but a LIVE listener owns :4000: no stop — that is
     _proxy_repair_orphan's cmdline-vetted reap shape; a blind stop here
     would kill a serving proxy;
(s4) a FAILED stop does not abort the replay: attempting the replay is
     strictly better than stalling (a refusal just re-enters the capped
     streak — the incident path, no worse);
(s5) the whole check rides only sparkrun's CLI surface + the os-level
     liveness probe: the run_cmd fake must only EVER receive
     `proxy status` / `proxy stop` argv from this path.

SAFETY (the no-live rule): every external touch is a monkeypatched seam
(run_cmd, _proxy_tracked_pid, _proc_alive, _proxy_listener, _proxy_popen,
clocks/sleeps via args). Nothing here may spawn a real subprocess, read
the real ~/.cache/sparkrun state, or signal a real PID.
"""
import pytest

from hscc_daemon import health

DEAD_PID = 75257        # the incident's dead tracked PID
LISTENER = 4660         # a foreign live listener (s3)
REPLAY_ARGV = ["sparkrun", "proxy", "start", "--port", "4000",
               "--cluster", "hscc"]


class _Spawned:
    pid = 9100


@pytest.fixture
def fail_flag():
    """Shared switch: tests flip ["on"] to make the run seam fail."""
    return {"on": False}


@pytest.fixture
def seams(monkeypatch, tmp_path, fail_flag):
    """All four external touches faked; returns the call recorder."""
    calls = []
    fail = fail_flag

    def fake_run(argv, **kw):
        calls.append(("run", list(argv)))
        if fail["on"]:
            return {"ok": False,
                    "output": "Proxy is already running (PID 75257)",
                    "stderr": "stop refused"}
        return {"ok": True, "output": "Proxy stopped"}

    def fake_popen(argv, **kw):
        calls.append(("spawn", list(argv)))
        return _Spawned()

    monkeypatch.setattr(health, "run_cmd", fake_run)
    monkeypatch.setattr(health, "_proxy_popen", fake_popen)
    monkeypatch.setattr(health, "_proxy_launch_env", lambda: {})
    from hscc_daemon import state as state_mod
    monkeypatch.setattr(state_mod, "STATE_DIR", str(tmp_path / "state"))
    state_mod.ensure_state_dir()
    return calls


def _replay(listener_after="none"):
    """Drive one replay; the port never binds (verdict is s-t-352abf50's)."""
    return health._proxy_replay_and_verify(
        REPLAY_ARGV, wait_s=0,
        listener_fn=lambda: (None, None),
        sleep_fn=lambda s: None,
        time_fn=lambda: 0.0)


def _set_tracked(monkeypatch, pid, alive):
    monkeypatch.setattr(health, "_proxy_tracked_pid", lambda: pid)
    monkeypatch.setattr(health, "_proc_alive", lambda p: alive)


def test_s1_dead_tracked_pid_stops_before_the_replay(seams, monkeypatch):
    _set_tracked(monkeypatch, DEAD_PID, False)   # pid present, NOT alive
    monkeypatch.setattr(health, "_proxy_listener", lambda: (None, None))
    res = _replay()
    kinds = [(kind, argv) for kind, argv in seams]
    stops = [a for k, a in kinds if "stop" in a]
    starts = [a for k, a in kinds if "start" in a]
    assert stops, "dead tracked pid must be cleared via `proxy stop`"
    assert stops[0][:2] == ["sparkrun", "proxy"] or "proxy" in stops[0]
    assert "proxy" in stops[0] and "stop" in stops[0]
    assert starts, "the replay must still be issued"
    # ORDER IS THE ENTIRE FIX: stop strictly before the replayed start.
    # (identity, not value equality — equivalent lists on a recording
    # floor are never .index()-findable by value)
    i_stop = next(i for i, k in enumerate(kinds) if k[1] is stops[0])
    i_start = next(i for i, k in enumerate(kinds) if k[1] is starts[0])
    assert i_stop < i_start
    # The stop came through the run_cmd seam (bounded subprocess), the
    # start through the detached-spawn seam — the two documented paths.
    assert seams[i_stop][0] == "run"
    assert seams[i_start][0] == "spawn"
    assert res["spawn_pid"] == _Spawned.pid


def test_s2_live_tracked_pid_is_never_stopped(seams, monkeypatch):
    _set_tracked(monkeypatch, DEAD_PID, True)    # alive => not stale state
    monkeypatch.setattr(health, "_proxy_listener", lambda: (None, None))
    _replay()
    assert not [a for k, a in seams if "stop" in a], \
        "a live tracked proxy must never be `proxy stop`ped by this path"
    assert [a for k, a in seams if "start" in a], "replay still proceeds"


def test_s3_live_listener_owns_the_port_not_this_paths_stop(seams,
                                                            monkeypatch):
    # Dead record + LIVE foreign listener: the orphan-repair shape. A stop
    # here would take a serving :4000 down — worse than the outage.
    _set_tracked(monkeypatch, DEAD_PID, False)
    monkeypatch.setattr(health, "_proxy_listener",
                        lambda: (LISTENER, "litellm --config x --port 4000"))
    _replay()
    assert not [a for k, a in seams if "stop" in a]


def test_s4_failed_stop_still_proceeds_with_the_replay(seams, fail_flag,
                                                       monkeypatch):
    # The clear is best-effort: a failing `proxy stop` must not abort the
    # replay — the replay may still succeed (sparkrun may re-adopt), and a
    # refusal just spends one streak tick, exactly the incident's shape.
    fail_flag["on"] = True
    _set_tracked(monkeypatch, DEAD_PID, False)
    monkeypatch.setattr(health, "_proxy_listener", lambda: (None, None))
    _replay()
    assert [a for k, a in seams if "stop" in a], "stop attempted"
    assert [a for k, a in seams if "start" in a], \
        "a failed stale-state clear must not strand the replay"


def test_s5_only_sparkrun_cli_argv_crosses_the_run_seam(seams, monkeypatch):
    _set_tracked(monkeypatch, DEAD_PID, False)
    monkeypatch.setattr(health, "_proxy_listener", lambda: (None, None))
    _replay()
    for kind, argv in seams:
        if kind == "run":
            assert "proxy" in argv and any(
                a in ("stop", "status") for a in argv), \
                f"unexpected run_cmd argv from this path: {argv}"
