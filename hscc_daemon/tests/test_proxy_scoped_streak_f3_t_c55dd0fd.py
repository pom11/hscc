"""A handled SCOPED drift-repair tick never touches the global replay streak
(AUDIT-proxy-watchdog F3).

WHY THIS EXISTS
---------------
`relaunch_streak` has exactly three jobs — bound the detached-REPLAY loop
(t_e2f9a9ad), arm escalation, raise the stall alarm — and its docstring
says "Consecutive FAILED RELAUNCH attempts". The scoped dead-only drift
branch (t_b5d3583d) recreates ONE backend unit and restarts no gateway;
its row says ``ok: True``. Yet it ran inside the big attempt branch, so
the streak rule's ``attempted`` was True and every such tick INCREMENTED
the global counter while ``not ok`` was never once true (the scoped tick
stays silent at :4564's gate). Measured precedent t_46f124bb: a drift
episode rides its per-unit cooldown for dozens of recreates; the GLOBAL
streak rides to PROXY_RELAUNCH_MAX_CONSECUTIVE with nothing ever having
FAILED, and the NEXT genuine dead-:4000 tick is ``replay_capped`` from
its very first attempt — the watchdog pages instead of replaying.

THE LAW PINNED (design call taken by the fix card, minimal half of the
audit's LEFT-3): a handled scoped tick leaves the global streak EXACTLY
as it found it — not incremented (not a relaunch), not cleared (the
gateway was never proven restored, so a prior replay failure keeps its
armament; per-path streak splitting stays a named future design).
"""

import json

import pytest

from hscc_daemon import health
from hscc_daemon import serving
from hscc_daemon import state as state_mod


@pytest.fixture
def rig(tmp_hfcc_dir, monkeypatch):
    """check_proxy over a proxy that serves fine but routes to ONE dead unit.

    live router: 192.0.2.9:8001 (unit NOT healthy) — dead-only drift, nothing
    missing. The per-backend repair is stubbed HANDLED (the audit's own rig
    shape: the scoped branch issues no gateway command at all). Same stub
    surface as TestCheckProxy._setup's defaults: no probe in this file ever
    touches the live :4000, the operator's serving.json, or a real command.
    """
    state_dir = tmp_hfcc_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(health, "log", lambda *a, **kw: None)
    monkeypatch.setattr(serving, "KEEPALIVE_NODES", {"192.0.2.2"})
    monkeypatch.setattr(serving, "load_serving",
                        lambda *a, **k: {"version": 2, "units": []})
    monkeypatch.setattr(health, "_proxy_listener",
                        lambda: (4242, "litellm --config /tmp/stub.yaml"))
    monkeypatch.setattr(health, "_proxy_tracked_pid", lambda: 4242)
    monkeypatch.setattr(health, "_proxy_models_probe",
                        lambda url, timeout=5:
                        {"ok": True, "models": ["worker-model"], "error": ""})
    monkeypatch.setattr(health, "_proxy_backend_probe",
                        lambda url=None, timeout=5:
                        {"ok": True, "backends": {"192.0.2.9:8001"},
                         "error": ""})
    monkeypatch.setattr(health, "_proxy_completion_probe",
                        lambda url=None, model=None, timeout=None:
                        {"ok": True, "status": None, "skipped": True,
                         "error": ""}, raising=False)
    monkeypatch.setattr(health, "_router_drift_probe",
                        lambda: {"status": "skip", "warn": False,
                                 "detail": "stubbed"})
    monkeypatch.setattr(health, "_unit_alias_check_fn",
                        lambda serving_data=None:
                        {"ok": True, "findings": [], "unverified": [],
                         "message": "stubbed"}, raising=False)
    monkeypatch.setattr(health, "_fleet_unit_backends",
                        lambda serving_data=None, probe=None:
                        (set(), {"192.0.2.9:8001"}))
    monkeypatch.setattr(health, "send_macos_notification",
                        lambda *a, **kw: True)
    monkeypatch.setattr(health, "emit_event", lambda *a, **kw: True)
    scoped = []

    def fake_repair(dead_hp):
        scoped.append(sorted(dead_hp))
        return True, "stubbed per-backend recreate"

    monkeypatch.setattr(health, "_repair_drifted_backends", fake_repair)
    calls = []
    monkeypatch.setattr(health, "run_cmd",
                        lambda a, **k: calls.append(list(a)) or {"ok": True})
    health._calls = calls
    health._scoped = scoped
    health._state_dir = state_dir
    return health


def _row(h):
    return json.loads((h._state_dir / "proxy.json").read_text())


def test_scoped_handled_tick_does_not_inflate_the_streak(rig):
    assert rig.check_proxy() is True
    assert rig._scoped == [["192.0.2.9:8001"]], "the scoped branch did not run"
    st = _row(rig)
    assert st["ok"] is True
    # THE F3 REPRO, inverted: pre-fix this read 1 ("RETURN: True | ok row:
    # True | relaunch_streak: 1" — a success tick feeding the FAILED-RELAUNCH
    # counter). Post-fix the key is absent entirely (0 is never written).
    assert "relaunch_streak" not in st, \
        f"a handled scoped tick inflated the replay streak: {st.get('relaunch_streak')}"
    # And no gateway command was issued — the scoped repair touches no proxy.
    assert not [c for c in rig._calls if "start" in c]


def test_prior_streak_survives_a_scoped_tick_unarmed(rig):
    # The other half of the law: a genuine prior replay failure KEEPS its
    # count across scoped ticks (neither inflated nor laundered), so the
    # replay cap still arms on real failures only.
    from hscc_daemon import state as state_mod
    state_mod.write_state("proxy", {"relaunch_streak": 2})
    assert rig.check_proxy() is True
    st = _row(rig)
    assert st["ok"] is True
    assert st["relaunch_streak"] == 2, \
        "a scoped tick must leave a prior FAILED replay count exactly as found"
