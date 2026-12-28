"""Laws for hscc_daemon.gate_holds — NESTED 07 (hold reasons in status,
kanban blocked, and the 6-hour alert).

Design (docs/design/2026-12-24-nested-projects.md): a gate-held card stays
``ready`` and "the reason is shown in ``hscc status``, ``hscc kanban blocked``
and the effort status... a card held for more than 6 hours raises one alert."

The carrier 0021 books every refusal as a ``dispatch_gated`` event, deduped
per CHANGE of reason (not per tick). This module is the ONE reader of that
plane for all three surfaces — no second store.

Fake-kb harness mirrors test_kanban_blocked.py (real sqlite boards in memory,
never the operator's ~/.hermes).
"""

import contextlib
import time

from hscc_daemon import gate_holds as gh

_TASK_COLS = (
    "id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT, "
    "created_at INTEGER"
)


class _FakeKb:
    """Fake kanban lib over in-memory boards: tasks + task_events."""

    def __init__(self, boards):
        self._conns = {}
        for slug, spec in boards.items():
            conn = _mk_board(slug)
            self._conns[slug] = conn
        self._ready = True

    def list_boards(self):
        return [{"slug": s} for s in self._conns]

    @contextlib.contextmanager
    def connect_closing(self, board=None):
        yield self._conns[board]


class _DeadKb:
    def list_boards(self):
        return [{"slug": "x"}]

    @contextlib.contextmanager
    def connect_closing(self, board=None):
        raise RuntimeError("DB unreachable")


def _mk_board(slug):
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE tasks ({_TASK_COLS})")
    conn.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY "
                 "AUTOINCREMENT, task_id TEXT, kind TEXT, payload TEXT, "
                 "created_at INTEGER)")
    return conn


def _task(conn, tid, status="ready", title="t"):
    conn.execute("INSERT INTO tasks (id, title, assignee, status, created_at) "
                 "VALUES (?,?,?,?,?)", (tid, title, None, status, 100))


def _event(conn, tid, kind, payload=None, ts=200):
    conn.execute("INSERT INTO task_events (task_id, kind, payload, "
                 "created_at) VALUES (?,?,?,?)", (tid, kind, payload, ts))


def _gate(conn, tid, reason, ts):
    import json
    _event(conn, tid, "dispatch_gated", json.dumps({"reason": reason}), ts)


NOW = 1_000_000


def _holds(kb):
    return gh.collect_holds(kanban_db=kb, now=NOW)


# ---------------------------------------------------------------------------
# collect_holds — the ONE reader of the dispatch_gated plane
# ---------------------------------------------------------------------------

class TestCollect:
    def test_ready_card_with_current_gate_refusal_is_a_named_hold(self):
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "resource 'staging' is written by other/t9", 300)
        out = _holds(kb)
        assert out["errors"] == []
        assert len(out["holds"]) == 1
        h = out["holds"][0]
        assert h["board"] == "b1" and h["id"] == "t1"
        # NEVER a silent not-started: the reason text is verbatim 0021's.
        assert h["reason"] == "resource 'staging' is written by other/t9"
        assert h["status"] == "ready"
        assert h["held_since"] == 300 and h["held_s"] == NOW - 300

    def test_card_that_claimed_after_the_last_refusal_is_not_held(self):
        # A hold CLEARS when the card moves: a later clear-kind event
        # (claimed/completed/…) older-trumps the gate event.
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "resource busy", 300)
        _event(c, "t1", "claimed", ts=400)
        assert _holds(kb)["holds"] == []

    def test_non_ready_cards_are_not_holds(self):
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "done1", status="done")
        _gate(c, "done1", "old refusal", 300)
        _task(c, "run1", status="running")
        _gate(c, "run1", "never happens", 300)
        assert _holds(kb)["holds"] == []

    def test_reason_change_keeps_latest_reason_and_first_hold(self):
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "first reason", 250)
        _gate(c, "t1", "second reason", 320)
        h = _holds(kb)["holds"][0]
        assert h["reason"] == "second reason"       # the CURRENT hold
        assert h["held_since"] == 320               # this reason's age
        assert h["first_held"] == 250               # the hold's true age

    def test_clear_between_two_refusals_restarts_the_hold(self):
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "old hold", 200)
        _event(c, "t1", "claimed", ts=250)
        _gate(c, "t1", "new hold", 350)
        h = _holds(kb)["holds"][0]
        assert h["reason"] == "new hold"
        assert h["first_held"] == 350               # the old run is history

    def test_unreadable_board_is_named_not_zero(self):
        out = gh.collect_holds(kanban_db=_DeadKb(), now=NOW)
        assert out["holds"] == []
        assert len(out["errors"]) == 1
        assert "DB unreachable" in out["errors"][0]

    def test_holds_sorted_longest_held_first(self):
        kb = _FakeKb({"b1": [], "b2": []})
        _task(kb._conns["b1"], "old")
        _gate(kb._conns["b1"], "old", "r", 100)
        _task(kb._conns["b2"], "new")
        _gate(kb._conns["b2"], "new", "r", 500)
        ids = [h["id"] for h in _holds(kb)["holds"]]
        assert ids == ["old", "new"]


# ---------------------------------------------------------------------------
# hold_alerts — one alert per card held past 6 h, keyed for dedupe
# ---------------------------------------------------------------------------

class TestAlerts:
    def test_hold_past_six_hours_alerts_once_with_named_reason(self):
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "held: waiting on other/t7", NOW - 7 * 3600)
        posts = []
        out = gh.hold_alerts(kanban_db=kb, now=NOW, alert_fn=posts.append)
        assert len(posts) == 1
        p = posts[0]
        assert p["key"] == "gate-hold:b1/t1"          # dedupe key per card
        assert "other/t7" in p["body"]                # the NAMED reason
        assert p["level"] == "action"
        assert out == posts

    def test_fresh_hold_never_alerts(self):
        kb = _FakeKb({"b1": []})
        _task(kb._conns["b1"], "t1")
        _gate(kb._conns["b1"], "t1", "r", NOW - 3600)
        posts = []
        gh.hold_alerts(kanban_db=kb, now=NOW, alert_fn=posts.append)
        assert posts == []

    def test_alert_body_is_stable_so_dedupe_holds(self):
        # alerts.py rule 1 dedupes SAME content per key. An age that ticks
        # every scan would re-alert forever — the body must not carry live
        # age; it names the hold's start instead.
        kb = _FakeKb({"b1": []})
        c = kb._conns["b1"]
        _task(c, "t1")
        _gate(c, "t1", "held reason", NOW - 7 * 3600)
        posts = []
        gh.hold_alerts(kanban_db=kb, now=NOW, alert_fn=posts.append)
        gh.hold_alerts(kanban_db=kb, now=NOW + 600, alert_fn=posts.append)
        assert len(posts) == 2
        assert posts[0]["body"] == posts[1]["body"]   # same content -> one alert


# ---------------------------------------------------------------------------
# render — the shared text the surfaces print
# ---------------------------------------------------------------------------

class TestRender:
    def test_render_names_board_id_reason_age(self):
        lines = gh.render_holds([{
            "board": "b1", "id": "t1", "title": "fix", "status": "ready",
            "reason": "resource 'x' held by operator: mine",
            "held_since": NOW - 7200, "first_held": NOW - 7200,
            "held_s": 7200,
        }])
        assert len(lines) == 1
        line = lines[0]
        assert "b1/t1" in line
        assert "resource 'x' held by operator: mine" in line
        assert "2h" in line

    def test_render_error_row_is_honest(self):
        lines = gh.render_holds([], errors=["board 'z' unreadable: boom"])
        assert lines and "z" in lines[0] and "boom" in lines[0]

    def test_render_empty_says_so(self):
        assert gh.render_holds([]) == []
