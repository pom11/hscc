"""AUDIT t_c8abf13d repro: the recovery streak counts recovery TICKS, not
fresh probe detections.

Call law (SAFETY DIRECTIVE 12:5x): every actor here is an injected fake;
nothing in this file shells out. subprocess.Popen/run are additionally
globally blocked and the block is ASSERTED to have been reachable — no argv
ever reaches a real binary. HSCC_STATE_DIR is redirected by the runner.

Claim under test (read code, recover.py:377-417): ``recover_engine_wedge``
consumes the latest ``engine_wedge`` stream and increments
``_recover_units[key]["wedge_streak"]`` for every unit in ``wedged`` on EVERY
call — there is no comparison of the stream's ``last_check`` stamp against the
previous consumed one. The N-consecutive guard (RECOVER_CONSECUTIVE_WEDGES=3,
recover.py:49-54) therefore debounces on recovery-loop ticks, not on distinct
probe verdicts: the SAME stream, byte-identical, advanced three times, fires
a container stop.
"""

import subprocess

import pytest

from hscc_daemon import recover


# ── global process-spawn guard: NOTHING may fork/exec here ────────────────
_spawn_calls = []


class _NoSpawn:
    def __init__(self, *a, **k):
        _spawn_calls.append(("Popen", a))
        raise AssertionError(f"real spawn attempted: {a!r}")


def test_stale_stream_replay_advances_the_streak_once_per_read(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "Popen", _NoSpawn)
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: _spawn_calls.append(("run", a)) or pytest.fail(
                            f"real subprocess.run attempted: {a!r}"))

    recover._recover_units.clear()
    state_file = str(tmp_path / "recover.json")

    # One probe detection of one wedged unit. Deliberately NO new stream
    # between recovery calls — identical dict object replayed 3x, exactly
    # what the production loop reads from disk when the probe thread has
    # not written a fresh verdict.
    stream = {
        "ok": False,
        "last_check": "2026-12-21T12:00:00+02:00",
        "wedged": [{"unit": "worker-a", "node": "192.0.2.10", "port": 8001}],
        "ok_units": [], "loading": [], "down": [],
    }

    stops, ups, locks = [], [], []

    def status_fn():
        return {"identity": [{"container_id": "cid-a",
                              "hosts": ["192.0.2.10"], "port": 8001}]}

    # Pin the identity seam so _resolve_container_id resolves without any
    # real cluster read (identity_fn is only defaulted on the production
    # path; we inject status/stop/up so we MUST pass identity_fn too).
    def identity_fn():
        return status_fn()["identity"]

    res = []
    for _ in range(3):
        res.append(recover.recover_engine_wedge(
            stream_state=stream,
            status_fn=status_fn,
            stop_fn=lambda cid: stops.append(cid) or {"ok": True, "output": ""},
            up_fn=lambda: ups.append(True) or {"ok": True, "output": ""},
            identity_fn=identity_fn,
            lock_acquire=lambda now=None: (locks.append("acquire"), True)[1],
            lock_release=lambda: locks.append("release"),
            intentional_fn=lambda: False,
            now=1_800_000_000.0,
            state_file=state_file,
        ))

    # ONE unchanged probe verdict, consumed three times, produced a STOP:
    assert stops == ["cid-a"], f"expected the stale replay to fire, got {res[-1]}"
    assert recover._recover_units["worker-a"]["wedge_streak"] == 3
    # And no real binary was ever reached — the guard was armed, and the
    # fact that we got here at all proves no argv escaped.
    assert _spawn_calls == []


def test_no_freshness_gate_exists_in_the_consumer():
    """Structure pin: the consumer never reads the stream's stamp."""
    import inspect
    src = inspect.getsource(recover.recover_engine_wedge)
    assert "last_check" not in src, (
        "the streak-consumption guard now compares stream freshness; "
        "this audit pin can retire")
