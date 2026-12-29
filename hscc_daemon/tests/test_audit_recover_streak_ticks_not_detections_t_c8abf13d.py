"""AUDIT t_c8abf13d F1 repro: the recovery streak must count fresh probe
DETECTIONS, not recovery TICKS.

FIXED (AUDIT t_c8abf13d F1, 2026-12-24 fix PR): the consume-on-new-stamp gate
landed in ``recover_engine_wedge`` and the ``xfail(strict=True)`` markers came
off — these assertions are now the live law, not an expected failure. Do NOT
soften an assertion here — a weakened repro is how a defect gets re-introduced
green. (Convention for live repros: assert the CORRECT behaviour under
``xfail(strict=True)``; the marker gets deleted exactly when a fix flips the
case XPASS-red.)

The law being asserted (read code, recover.py:17, 49-54, 63-65):
``RECOVER_CONSECUTIVE_WEDGES`` means "fire only after N CONSECUTIVE **checks**
report the unit wedged", and a check is a PROBE check — the module itself says
the recovery interval "Must match the engine_wedge probe cadence so each
recovery 'check' corresponds to one probe check". So one probe verdict, however
many recovery ticks read it, is ONE detection, and nothing may be stopped until
three DISTINCT verdicts have arrived.

What the code used to do (pre-fix recover.py:377-381 consumption, :403-404
increment): every call re-read the latest ``engine_wedge`` stream and
incremented ``_recover_units[key]["wedge_streak"]`` for every wedged unit on
EVERY call, with no comparison of the stream's ``last_check`` stamp against
the last consumed one — so a byte-identical, never-refreshed stream advanced
the streak once per recovery-loop tick and fired a container stop off a
single detection. The fix made the consumer compare the stamp
(consume-on-new-stamp); these two cases pin both halves of that law.

Call law (SAFETY DIRECTIVE 12:5x): every actor here is an injected fake;
nothing in this file shells out. subprocess.Popen/run are additionally
globally blocked and the block is ASSERTED to have been reachable — no argv
ever reaches a real binary. HSCC_STATE_DIR is redirected by the runner.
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


def test_frozen_stream_replay_must_not_fire_a_stop(monkeypatch, tmp_path):
    """F1: one probe verdict replayed to three recovery ticks must stop nothing."""
    monkeypatch.setattr(subprocess, "Popen", _NoSpawn)
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: _spawn_calls.append(("run", a)) or pytest.fail(
                            f"real subprocess.run attempted: {a!r}"))

    recover._recover_units.clear()
    state_file = str(tmp_path / "recover.json")

    # ONE probe detection of one wedged unit. Deliberately NO new stream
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

    # ONE unchanged probe verdict is ONE detection: the
    # RECOVER_CONSECUTIVE_WEDGES=3 debounce is not crossed, so no container may
    # be stopped and no relaunch requested.
    assert stops == [], (
        f"one frozen verdict was counted as three checks and fired "
        f"{stops!r} — the streak must advance per fresh stamp, not per tick")
    assert ups == [], "a stop fired off a single detection; nothing may relaunch"
    assert res[-1]["result"] == "none-wedged", (
        f"expected the third tick to report 'none-wedged', got "
        f"{res[-1]['result']!r}")
    # And the streak itself must have advanced exactly ONCE for the one stamp.
    assert recover._recover_units["worker-a"]["wedge_streak"] == 1, (
        f"expected streak 1 for one fresh stamp, got "
        f"{recover._recover_units['worker-a']['wedge_streak']}")
    # No real binary was ever reached — the guard was armed, and the fact that
    # we got here at all proves no argv escaped.
    assert _spawn_calls == []


def test_consumer_compares_the_stream_stamp_before_counting():
    """F1 structure pin: the consumer must read the stream's stamp.

    Landed with the fix: the consume-on-new-stamp gate is in the consumer,
    the stamp comparison is visible in its source, and the xfail marker
    came off. This case keeps the gate from being dropped silently.
    """
    import inspect
    src = inspect.getsource(recover.recover_engine_wedge)
    assert "last_check" in src, (
        "the streak-consumption guard still counts every tick without "
        "comparing the stream's last_check stamp — a frozen stream is "
        "consumed indefinitely (AUDIT t_c8abf13d F1)")
