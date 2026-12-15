"""_repair_drifted_backends must not kill a still-loading unit in a loop.

WHY THIS EXISTS (t_46f124bb, measured live 2026-12-15)
------------------------------------------------------
A drift verdict ("the router points at a backend that stopped answering") is
raised by a backend that is merely still LOADING exactly as surely as by one
that is dead. ``_repair_drifted_backends`` issued a per-unit stop+recreate on
every ``WORKER_AUTOHEAL_COOLDOWN_MINUTES`` tick WITHOUT the F1 load grace that
``check_workers``' auto-heal applies — so a unit needing more than a cooldown
to load (weights alone > the cooldown over a slow link, then compile/
cudagraphs) was destroyed at cooldown 1, its replacement at cooldown 2, and
so on: 44 "recreating ONLY this unit" events over ~8 h, worker never up.

The F5 breaker saw none of it, and this is arithmetic, not an oversight:
heal_breaker is NODE-keyed with a 900 s window and a cap of 6, while the loop
struck at ~600 s cadence — at most 2-3 strikes ever fit inside a 900 s
window, so the count never even got close. A windowed breaker cannot bound a
loop whose cadence is >= its own strike budget × interval; the right
instrument is the per-unit NEVER-SERVED CAP, keyed on the durable
"has this unit ever served since its current container was created" fact.

WHAT THIS FILE PINS
-------------------
1. THE REPRODUCTION — drive the exact pre-fix cadence (ticks at exactly the
   600 s cooldown) with a fake clock and a fake container age that RESETS on
   every recreate (each issue births a fresh container). Pre-fix this looped:
   every tick passed the cooldown gate and recreated. Post-fix: the ticks at
   container-age 600 skip on the load grace, and the loop terminates at
   ``DRIFT_REPAIR_MAX_NEVER_SERVED`` with ONE operator alert — never more.
2. THE GRACE SKIP IS FREE — a skipped tick strikes nothing: no cooldown
   stamp, no F5 ``_note_heal_action`` call, no recreate.
3. THE CAP RE-ARMS ON RECOVERY — a unit that answers /health since the last
   recreate gets a fresh budget (the durable ``has_served`` fact).
4. THE CONTROLS — an OLD never-served container under the cap still heals
   (tick 1 issues), so pins 1-3 cannot be passed by a repair that never
   fires.

SAFETY (the no-live rule)
-------------------------
Every host is TEST-NET-1 (RFC 5737), never this fleet. The whole test is
in-process against fakes: the clock is the function's own ``now=`` parameter,
the container-age signal (``_worker_container_created_ts``) and the heal
ACTION (``_autoheal_worker_fn``) are monkeypatched, the in-memory ledgers are
rebound to fresh containers, ``_save_worker_container_state`` is a no-op and
notify/emit are recorders. No sparkrun, no fleet, no ``~/.hscc`` write.
"""

import pytest

from hscc_daemon import health

NODE = "192.0.2.47"          # TEST-NET-1 — never a real fleet host
PORT = 8001
LABEL = "family-test-unit-47-8001"
HP = f"{NODE}:{PORT}"
KEY = (NODE, PORT)

T0 = 1_800_000_000.0         # arbitrary fake wall clock
COOLDOWN_S = 600.0           # WORKER_AUTOHEAL_COOLDOWN_MINUTES default (10)
GRACE_S = 1200.0             # WORKER_AUTOHEAL_LOAD_GRACE default


@pytest.fixture(autouse=True)
def _no_live_state(monkeypatch):
    """Fresh in-memory ledgers + no disk, no notify, no event, no log."""
    monkeypatch.setattr(health, "_drift_last_scoped_repair", {})
    monkeypatch.setattr(health, "_drift_repair_never_served", {})
    monkeypatch.setattr(health, "_drift_repair_cap_alerted", set())
    monkeypatch.setattr(health, "_worker_container_state", {})
    monkeypatch.setattr(health, "_save_worker_container_state", lambda: None)
    # Pin the two documented defaults so the tick math below is not
    # environment-sensitive on a host that exports the knobs.
    monkeypatch.setattr(health, "WORKER_AUTOHEAL_COOLDOWN_MINUTES",
                        int(COOLDOWN_S // 60))
    monkeypatch.setattr(health, "WORKER_AUTOHEAL_LOAD_GRACE", int(GRACE_S))
    monkeypatch.setattr(health, "DRIFT_REPAIR_MAX_NEVER_SERVED", 3)


@pytest.fixture
def rig(monkeypatch):
    """Fake registry/clock/heal for one unit; returns the recorder bundle."""
    seen = {"issued": [], "strikes": [], "notify": [], "events": [], "logs": []}
    # The fake container's creation epoch. An OLD container to start, so the
    # first tick is a legitimate repair (the control); every ISSUE below
    # REPLACES it — a recreate always births a fresh container.
    seen["live_created_ts"] = T0 - 5 * 3600.0

    monkeypatch.setattr(
        health, "_drift_repair_unit",
        lambda hp: {"node": NODE, "port": PORT, "id": LABEL,
                    "recipe": "/fake/recipe.yaml", "nodes": [NODE]}
        if hp == HP else None)
    monkeypatch.setattr(
        health, "_worker_container_created_ts",
        lambda node, port: seen["live_created_ts"])

    def fake_heal(key, label, node, port):
        seen["issued"].append(label)
        # A recreate DETACHED-launches a NEW container — the age signal
        # resets, which is exactly what arms the grace for the next tick.
        seen["live_created_ts"] = seen["tick_now"]
        return {"ok": True, "status": "recreating"}

    monkeypatch.setattr(health, "_autoheal_worker_fn", fake_heal)
    monkeypatch.setattr(
        health, "_note_heal_action",
        lambda node, port, actor, label, pause_directory=None: (
            seen["strikes"].append((node, actor)) or (True, "")))
    monkeypatch.setattr(
        health, "send_macos_notification",
        lambda title, msg, priority="normal": seen["notify"].append(title))
    monkeypatch.setattr(
        health, "emit_event",
        lambda name, data, source=None: seen["events"].append(name))

    def _capture(msg, level="INFO"):
        seen["logs"].append((level, msg))

    monkeypatch.setattr(health, "log", _capture)
    return seen


def run_ticks(rig, n, step=COOLDOWN_S, start=T0):
    """The tick loop as the proxy stream runs it: ticks one cooldown apart.

    Pre-fix this was the incident: every tick cleared the cooldown gate and
    recreated the still-loading unit. Post-fix the grace absorbs half the
    ticks and the cap stops the rest.
    """
    out = []
    for i in range(n):
        now = start + i * step
        rig["tick_now"] = now
        handled, detail = health._repair_drifted_backends([HP], now=now)
        out.append((now, handled, detail))
    return out


def test_control_a_genuinely_dead_unit_still_gets_repaired(rig):
    """The non-vacuity control: an OLD container, never served, under the
    cap, is a real repair — issued, struck once, cooldown-stamped."""
    handled, detail = run_ticks(rig, 1)[0][1:]
    assert handled is True
    assert len(rig["issued"]) == 1
    assert rig["strikes"] == [(NODE, "worker-relaunch")]
    assert KEY in health._drift_last_scoped_repair
    assert LABEL in detail


def test_still_loading_tick_skips_and_counts_nothing(rig):
    """A YOUNG never-served container is skipped under the F1 grace, and a
    skip is free: no heal, no cooldown stamp, no breaker strike. Pre-fix this
    tick recreated the loading unit (and struck F5 doing it)."""
    rig["live_created_ts"] = T0 - 60.0
    now, handled, detail = run_ticks(rig, 1)[0]
    assert handled is True
    assert "load grace" in detail
    assert rig["issued"] == []
    assert rig["strikes"] == []
    assert health._drift_last_scoped_repair == {}
    assert any("still loading" in m for _lvl, m in rig["logs"])


def test_ten_minute_cadence_on_a_loading_unit_terminates(rig):
    """THE REPRODUCTION + the stop, one loop.

    Eight ticks at exactly the 600 s cooldown; each issued recreate births a
    fresh container under the 1200 s grace. PRE-FIX: 8 recreates, an 8-hour
    destroy-the-load loop, zero breaker involvement. POST-FIX: the
    grace-absorbed ticks skip, three recreates get out (container at full
    grace each time), then the per-unit never-served cap refuses — ONE alert,
    ever (latched), and the loop never touches the unit again this daemon
    life.
    """
    results = run_ticks(rig, 8)

    # The pre-fix loop's fingerprint would be len(issued) == 8. Post-fix it
    # is exactly the cap — no grace-tick may issue, no refused tick may.
    assert len(rig["issued"]) == 3, (
        "drift repair looped on a still-loading unit: "
        f"{[d for _n, _h, d in results]}")

    # Grace-skipped ticks are visible in the per-tick notes.
    assert results[1][2].endswith(f"{LABEL}: load grace")
    assert results[3][2].endswith(f"{LABEL}: load grace")
    # The capped ticks refuse, and the first one is the loud one.
    assert results[6][2].endswith(f"{LABEL}: never-served cap (3)")
    assert results[7][2].endswith(f"{LABEL}: never-served cap (3)")
    errors = [m for lvl, m in rig["logs"] if lvl == "ERROR"]
    assert len(errors) == 1 and "Stopped drift repair" in errors[0]
    assert len(rig["notify"]) == 1           # latch-once, heal_breaker law
    assert rig["events"] == ["drift_repair.capped"]

    # And the refusal is not a no-op-with-honesty only on this tick: the
    # grace has since expired too, so without the cap a 4th recreate WOULD
    # have cleared — the cap is the only thing that stopped it.
    assert rig["live_created_ts"] == T0 + 4 * COOLDOWN_S  # 4th never issued


def test_cap_rearms_when_the_unit_serves(rig):
    """A recovery is the end of the incident, not a held grudge: after the
    cap bites, a unit that answers /health (durable has_served) gets a fresh
    full budget on the next eligible tick."""
    run_ticks(rig, 8)
    assert len(rig["issued"]) == 3

    # The unit came up and served — the fact _record_container_served would
    # stamp, on the CURRENT (last-issued) container.
    health._worker_container_state[KEY] = {
        "created_ts": rig["live_created_ts"], "has_served": True}

    # A later tick, past the grace for that (never-recreated-again)
    # container: eligible again. Pre-cap-clearing this state was a permanent
    # refusal for a unit that had demonstrably recovered.
    _n, _h, detail = run_ticks(rig, 1, start=T0 + 10 * GRACE_S)[0]
    assert len(rig["issued"]) == 4
    assert health._drift_repair_never_served[KEY] == 1   # fresh budget
    assert KEY not in health._drift_repair_cap_alerted
    assert "recreating" in detail                         # issued, not refused
    assert len(rig["notify"]) == 1                       # no second alert
