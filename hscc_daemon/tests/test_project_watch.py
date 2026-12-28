"""project_watch stream tests (NESTED 11b points 3 + 6).

The laws:
  3 — the 6 h gate-hold alert is called from the REAL tick function (never
      by calling hold_alerts directly), at most once a minute, and a fault
      in either pass is logged + stamped and never stops the tick.
  6 — the brief sweep runs from the tick, skipping boards whose cards have
      not changed since the last pass; a failed pass does NOT mark boards
      seen.
Plus the stream-registration law: 60 s in PERIODIC_INTERVALS and wired in
CHECKS (both are SOURCE reads — the loop's own comment demands the
intervals file stays the only source of truth).
"""
import re
from pathlib import Path

import pytest

from hscc_daemon import gate_holds
from hscc_daemon import project_watch as pw
from hscc_daemon import state  # conftest repoints state.STATE_DIR per-test


# --------------------------------------------------------------------------- #
# point 3 — the alert runs through the REAL tick, throttled, never fatal
# --------------------------------------------------------------------------- #

@pytest.fixture()
def _state_dir(tmp_hfcc_dir, monkeypatch):
    """The state funnel per-test (the conftest usage law: STATE_DIR is
    patched by the caller, never inherited)."""
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_hfcc_dir / "state"))
    state.ensure_state_dir()


def test_tick_calls_the_real_hold_alerts(_state_dir, monkeypatch):
    """NESTED 11b point 3's law: the caller is the tick, reached through
    the gate_holds module attribute (what the daemon resolves at call
    time) — not a test calling hold_alerts itself."""
    calls = []
    monkeypatch.setattr(
        gate_holds, "hold_alerts",
        lambda **k: calls.append(k) or [{"key": "k"}])
    monkeypatch.setattr(pw, "_default_brief_pass", lambda seen: ("ok", {}))
    stamp = pw.project_watch_tick(now=1_000.0)
    assert len(calls) == 1 and stamp["holds"] == 1
    assert stamp["ok"] is True
    # stamped through the funnel: readable back
    assert state.read_state("project_watch")["holds"] == 1


def test_hold_alerts_are_at_most_once_a_minute(_state_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(gate_holds, "hold_alerts",
                        lambda **k: calls.append(1) or [])
    monkeypatch.setattr(pw, "_default_brief_pass", lambda seen: ("ok", {}))
    pw.project_watch_tick(now=1_000.0)
    pw.project_watch_tick(now=1_030.0)             # 30 s later: throttled
    assert len(calls) == 1
    s = pw.project_watch_tick(now=1_030.0)
    assert s["holds"] == "throttled"
    # the throttle CARRIES last_hold through the fresh stamp, or the
    # 60 s gate would reopen on the next tick
    assert state.read_state("project_watch")["last_hold"] == 1_000.0
    pw.project_watch_tick(now=1_061.0)             # a minute on: it runs
    assert len(calls) == 2


def test_a_hold_fault_is_logged_named_and_never_stops_the_tick(_state_dir,
                                                               monkeypatch):
    logged = []
    monkeypatch.setattr(gate_holds, "hold_alerts",
                        lambda **k: (_ for _ in ()).throw(
                            RuntimeError("board unreadable")))
    brief_calls = []

    def brief_fn(seen):
        brief_calls.append(seen)
        return "ran", {"b1": 3}

    stamp = pw.project_watch_tick(now=1_000.0, brief_fn=brief_fn,
                                  log_fn=logged.append)
    assert stamp["ok"] is False
    assert "hold pass: RuntimeError: board unreadable" in stamp["faults"]
    assert logged                                   # NAMED to the log
    assert brief_calls == [{}]                      # the tick carried on


def test_a_failed_brief_pass_does_not_mark_boards_seen(_state_dir):
    state.write_state("project_watch", {"ok": True, "last_check": 900.0,
                                        "last_hold": 900.0,
                                        "watermarks": {"b1": 7}})

    def boom(seen):
        raise RuntimeError("flightdeck gone")

    stamp = pw.project_watch_tick(
        now=1_100.0, hold_fn=lambda now: 0, brief_fn=boom,
        log_fn=lambda m: None)
    assert stamp["briefs"] == "FAILED"
    assert stamp["watermarks"] == {"b1": 7}          # the OLD map survives
    assert "brief pass: RuntimeError: flightdeck gone" in stamp["faults"]


# --------------------------------------------------------------------------- #
# point 6 — the sweep's cheap board-skip (default pass, stubbed seams)
# --------------------------------------------------------------------------- #

class _StubBrief:
    def __init__(self):
        self.swept = []

    def sweep_effort(self, name, boards=None, registry_path=None):
        self.swept.append((name, boards))
        return {"rows": [{"verdict": "posted"}], "errors": []}


def _stub_flightdeck(monkeypatch, marks):
    stub = _StubBrief()
    from types import SimpleNamespace
    pw._flightdeck()                       # put flightdeck on sys.path
    import flightdeck.core.kanban as fkanban
    import flightdeck.core.registry as freg
    import flightdeck.core.tree as ftree

    monkeypatch.setattr(pw, "_flightdeck", lambda: stub)
    monkeypatch.setattr(freg, "load_registry",
                        lambda p: [SimpleNamespace(name="shop-api",
                                                   board="b1")])
    monkeypatch.setattr(ftree, "resolve_tree_path", lambda p=None: "tree")
    monkeypatch.setattr(
        ftree, "load_tree",
        lambda p, registry_names=None: SimpleNamespace(
            nodes=[SimpleNamespace(name="checkout", kind="effort",
                                   brief="~/br.md")]))
    monkeypatch.setattr(fkanban, "list_board_watermarks",
                        lambda *, _kdb=None, boards=None: dict(marks))
    return stub


def test_brief_sweep_skips_unchanged_boards(monkeypatch):
    stub = _stub_flightdeck(monkeypatch, {"b1": 7})
    summary, marks = pw._default_brief_pass({})
    assert summary == "1 posted" and marks == {"b1": 7}
    assert stub.swept == [("checkout", {"b1"})]

    stub.swept.clear()
    summary, marks = pw._default_brief_pass({"b1": 7})   # nothing changed
    assert summary == "no board changed"
    assert stub.swept == []                              # ZERO board reads


def test_brief_sweep_sweeps_only_changed_boards(monkeypatch):
    stub = _stub_flightdeck(monkeypatch, {"b1": 9})       # b1 moved
    summary, _ = pw._default_brief_pass({"b1": 7})
    assert summary == "1 posted"
    assert stub.swept == [("checkout", {"b1"})]


# --------------------------------------------------------------------------- #
# registration law (source-read: the loop comment demands ONE source of
# truth — the intervals dict — and CHECKS must name the stream)
# --------------------------------------------------------------------------- #

def test_stream_is_registered_with_the_loop():
    src = (Path(pw.__file__).parent / "daemon_ops.py").read_text(
        encoding="utf-8")
    assert re.search(r'"project_watch":\s*60', src), \
        "PERIODIC_INTERVALS must carry project_watch at 60"
    assert re.search(r'"project_watch":\s*\w+\.check_project_watch', src), \
        "CHECKS must wire project_watch -> check_project_watch"
