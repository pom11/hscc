"""t_2ce24614 (C3): the env_republish stream — one named alert per managed-env
selection transition, hermetic (fake home, fake probes, fake notify).

The incident this stream exists for: a plugin auto-apply republished the shared
facts.json selection three times in 31 s, silently dropping the memori package
set; the fleet only noticed at the next gateway restart. These tests pin the
alert law: baseline silence, one alert per transition naming old -> new and the
probe verdicts, a DEAD verdict naming the heal, a NAMED fault when the
selection cannot be read, and never a raise.
"""

import json
import subprocess
from types import SimpleNamespace

import pytest

from hscc_daemon import env_republish as er
from hscc_daemon import state as st


def _seed(home, env_id="a0ab16ed0000", stamp="st-1"):
    """Write a facts.json the runtime install would own, at the correct install_key."""
    key = er.install_key(home / "hermes-agent")
    facts_dir = home / "installs" / key
    facts_dir.mkdir(parents=True, exist_ok=True)
    (home / "hermes-agent").mkdir(exist_ok=True)
    facts = facts_dir / "facts.json"
    facts.write_text(json.dumps({"packages": {"venv": {
        "environment": str(home / "installs" / key / "environments" / env_id / "venv"),
        "stamp": stamp}}}), encoding="utf-8")
    return facts


def _move(facts, env_id):
    data = json.loads(facts.read_text(encoding="utf-8"))
    data["packages"]["venv"]["environment"] = str(
        facts.parent / "environments" / env_id / "venv")
    facts.write_text(json.dumps(data), encoding="utf-8")


def _run_factory(rc_by_program):
    calls = []

    def run(argv):
        calls.append(argv)
        return SimpleNamespace(returncode=rc_by_program)
    run.calls = calls
    return run


@pytest.fixture
def sealed(tmp_path, monkeypatch):
    """Everything HOME-derived pointed at tmp: the state funnel included."""
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setattr(st, "STATE_DIR", str(tmp_path / "hscc" / "state"))
    return home


def _notify_recorder():
    notes = []
    return notes, lambda title, body: notes.append((title, body))


def test_baseline_is_silent(sealed):
    _seed(sealed)
    notes, notify = _notify_recorder()
    out = er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0))
    assert out["stream_ok"] is True and notes == []
    assert "memories" not in str(out)  # the stamp names the env, nothing else


def test_transition_alerts_once_naming_old_new_and_verdicts(sealed):
    facts = _seed(sealed, env_id="oldgen1111")
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    _move(facts, "newgen2222")
    notes, notify = _notify_recorder()
    out = er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0))
    assert len(notes) == 1
    title, body = notes[0]
    assert title == er.ALERT_TITLE
    assert "oldgen1111 -> newgen2222" in body
    assert "memori=ok" in body and "orchpad=ok" in body
    assert "HEAL" not in body  # survivors -> no heal nag
    assert out["changed_from"] and out["probe"] == {"memori": "ok", "orchpad": "ok"}
    assert "newgen2222" in out["alerted_transition"]


def test_dead_probe_names_the_heal_and_uses_both_witnesses(sealed):
    facts = _seed(sealed)
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    _move(facts, "newgen3333")
    run = _run_factory(1)  # every probe exits non-zero: the memory-dead env
    notes, notify = _notify_recorder()
    er.tick(hermes_home=sealed, notify=notify, run=run)
    assert len(notes) == 1
    body = notes[0][1]
    assert "memori=dead" in body and "orchpad=dead" in body
    assert "ensure_memori_sdk.py --apply" in body
    # 1116 alert-text law: an operator reading this alert must learn the
    # daemon repairs it THEMSELVES within 15 min (1115 repairs, 1116
    # reports) — the manual command alone left the auto-heal invisible.
    assert "automatic" in body and "within 15 min" in body
    probed = [call[-1] for call in run.calls]
    assert probed == ["import memori.embeddings", "import orchpad"]


def test_no_second_alert_while_the_selection_stands(sealed):
    facts = _seed(sealed)
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    _move(facts, "newgen4444")
    notes, notify = _notify_recorder()
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0))
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0))
    assert len(notes) == 1


def test_each_new_transition_alerts_even_after_a_dead_one(sealed):
    """A→B alerts; B→C alerts too — an unhealed previous wound never mutes a new
    transition (the repair lane needs the new env id, not the old verdict)."""
    facts = _seed(sealed)
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    notes, notify = _notify_recorder()
    _move(facts, "genB")
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(1), now=100.0)
    _move(facts, "genC")
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(1), now=110.0)
    assert len(notes) == 2
    assert "genB -> genC" in notes[1][1]


def test_identical_transition_within_cooldown_is_throttled(sealed):
    """The throttle is the crash-retry guard: notify landed, stamp was lost — the
    SAME old->new key again before the cooldown must not double-alert."""
    facts = _seed(sealed)
    old_env = er.live_selection(sealed)["env"]
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    _move(facts, "genB2")
    notes, notify = _notify_recorder()
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0), now=1_000.0)
    assert len(notes) == 1
    # The retry posture: stamp reverted to pre-transition, but carries the alert
    # it had just published (notify before stamp is the crash window).
    key = er._transition_key(old_env, er.live_selection(sealed)["env"])
    st.write_state(er.STREAM_NAME, {"stream_ok": True, "env": old_env,
                                    "alerted_transition": key, "alerted_ts": 1_000.0})
    notes2, notify2 = _notify_recorder()
    er.tick(hermes_home=sealed, notify=notify2, run=_run_factory(0), now=1_010.0)
    assert notes2 == []
    # Past the cooldown the SAME lost-stamp retry re-alerts (a still-unhealed env is
    # news again — fail-open: a duplicate alert beats a lost one).
    st.write_state(er.STREAM_NAME, {"stream_ok": True, "env": old_env,
                                    "alerted_transition": key, "alerted_ts": 1_000.0})
    er.tick(hermes_home=sealed, notify=notify2, run=_run_factory(0),
            now=1_000.0 + er.REALERT_COOLDOWN_S + 1)
    assert len(notes2) == 1


def test_unreadable_selection_is_a_named_fault_never_a_raise_or_alert(sealed):
    notes, notify = _notify_recorder()
    out = er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0))
    assert out["stream_ok"] is False
    assert "selection unreadable" in out["fault"]
    assert notes == []


def test_probe_that_raises_is_dead(sealed):
    facts = _seed(sealed)
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0))
    _move(facts, "genR")

    def run(argv):
        raise subprocess.TimeoutExpired(argv, 60)
    notes, notify = _notify_recorder()
    out = er.tick(hermes_home=sealed, notify=notify, run=run)
    assert out["probe"] == {"memori": "dead", "orchpad": "dead"}
    assert len(notes) == 1


def test_fault_tick_carries_state_and_a_move_during_the_fault_still_alerts(sealed):
    """Reviewer 18:50 regression (t_fefd4bdb): the fault stamp used to drop the
    baseline, so a re-sync that briefly left facts.json unreadable silenced the
    next move. Sequence: A->B alerts, one unreadable tick, then the re-sync
    lands B->C during the fault window — the move must STILL alert."""
    facts = _seed(sealed)
    er.tick(hermes_home=sealed, notify=lambda *_: None, run=_run_factory(0), now=100.0)
    _move(facts, "genB")
    notes, notify = _notify_recorder()
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0), now=110.0)
    assert len(notes) == 1  # A -> B alerted

    # A re-sync mid-write: facts.json is unreadable for exactly one tick.
    facts.write_text("{truncated by an interrupted re-sync", encoding="utf-8")
    out = er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0), now=120.0)
    assert out["stream_ok"] is False and len(notes) == 1  # a NAMED fault, no alert
    assert out["env"]  # the baseline must SURVIVE the fault stamp
    assert "genB" in out["env"]
    assert out["alerted_transition"] and out["alerted_ts"] == 110.0

    # The re-sync completes: facts.json readable again, selection moved B -> C.
    _seed(sealed, env_id="genC")
    er.tick(hermes_home=sealed, notify=notify, run=_run_factory(0), now=130.0)
    assert len(notes) == 2  # B -> C must alert, not re-baseline into silence
    assert "genB -> genC" in notes[1][1]


def test_check_wrapper_reports_stream_ok(sealed):
    _seed(sealed)
    import hscc_daemon.env_republish as mod
    real = mod.tick
    mod.tick = lambda **kw: {"stream_ok": True}
    try:
        assert mod.check_env_republish() is True
    finally:
        mod.tick = real
    # baseline ran for real on the way here? no — ensure real tick is healthy too:
    assert real(hermes_home=sealed, notify=lambda *_: None,
                run=_run_factory(0))["stream_ok"] is True
