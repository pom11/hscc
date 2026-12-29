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


# ---------------------------------------------------------------------------
# NESTED 11b point 4 — a held REVIEW card is a hold too
#
# The 0021 carrier as merged (PR 1154) also vets a dispatch of a card in
# ``review`` whose lease was lost (a fresh lease of a review card is live
# too) — so a ``dispatch_gated`` row can sit on a review card. collect_holds
# read only ``ready`` and hard-coded the row's status; the surface and the
# alert now show the REAL status of the held card.
# ---------------------------------------------------------------------------

class TestReviewHolds:
    def test_review_card_with_gate_event_is_a_hold(self):
        import sqlite3
        kb = _FakeKb({})
        conn = _mk_board("b1")
        kb._conns["b1"] = conn
        _task(conn, "t1", status="review")
        _gate(conn, "t1", "resource 'x' claimed by other card (other/b2)", 300)
        out = _holds(kb)
        assert [h["id"] for h in out["holds"]] == ["t1"]
        h = out["holds"][0]
        assert h["status"] == "review"          # the REAL status, shown
        assert "other/b2" in h["reason"]

    def test_ready_and_review_holds_both_listed(self):
        kb = _FakeKb({})
        conn = _mk_board("b1")
        kb._conns["b1"] = conn
        _task(conn, "t1", status="ready")
        _task(conn, "t2", status="review")
        _gate(conn, "t1", "ready-hold", 300)
        _gate(conn, "t2", "review-hold", 310)
        got = {h["id"]: h for h in _holds(kb)["holds"]}
        assert set(got) == {"t1", "t2"}
        assert got["t1"]["status"] == "ready" and got["t2"]["status"] == "review"

    def test_a_clearing_event_still_clears_a_review_hold(self):
        # 'claimed' etc. remain the clear side — a review card whose gate row
        # predates a later transition is NOT held.
        kb = _FakeKb({})
        conn = _mk_board("b1")
        kb._conns["b1"] = conn
        _task(conn, "t1", status="review")
        _gate(conn, "t1", "old veto", 250)
        _event(conn, "t1", "review", None, 280)   # entered review AFTER the veto
        assert _holds(kb)["holds"] == []

    def test_alert_body_names_the_real_status(self):
        kb = _FakeKb({})
        conn = _mk_board("b1")
        kb._conns["b1"] = conn
        _task(conn, "t1", status="review")
        _gate(conn, "t1", "resource 'x' claimed by other card (other/b2)",
              NOW - 7 * 3600)
        posts = []
        gh.hold_alerts(kanban_db=kb, now=NOW, alert_fn=posts.append,
                       recheck=False)             # liveness is point 5's law
        assert len(posts) == 1
        assert "review" in posts[0]["body"]
        assert not posts[0]["body"].startswith("ready")


# ---------------------------------------------------------------------------
# _task/_mk_board gain a body column (the re-ask needs the card body).
# Existing 5-value inserts are unaffected.
# ---------------------------------------------------------------------------

def _task_body(conn, tid, body, status="ready"):
    conn.execute("INSERT INTO tasks (id, title, assignee, status, created_at,"
                 " body) VALUES (?,?,?,?,?,?)",
                 (tid, "t", None, status, 100, body))


def _mk_board_with_body(slug):
    """_mk_board + the body column the re-ask reads."""
    conn = _mk_board(slug)
    conn.execute("ALTER TABLE tasks ADD COLUMN body TEXT")
    return conn


# ---------------------------------------------------------------------------
# NESTED 11b point 5 — a HOLD THAT ENDED must not still show
#
# The gate said yes (card may start) but no worker slot freed, so the last
# dispatch_gated event is still the newest row and the card LISTED as held.
# Before listing or alerting, the gate is asked again in its dry-run form:
#   answer None            -> the row is DROPPED (the hold ended),
#   answer a reason        -> kept, rechecked True,
#   gate cannot be asked   -> kept and MARKED not re-checked (never dropped
#                             on a fault — a silent not-started is banned).
# ---------------------------------------------------------------------------

class TestRecheck:
    def _board(self, kb_slug="b1"):
        kb = _FakeKb({})
        conn = _mk_board_with_body(kb_slug)
        kb._conns[kb_slug] = conn
        _task_body(conn, "t1", "Effort: e\nUses: x (write)")
        _gate(conn, "t1", "resource 'x' claimed by other card (o/b2)", 300)
        return kb

    def test_gate_answer_none_drops_the_row(self):
        out = gh.collect_holds(kanban_db=self._board(), now=NOW,
                               recheck=lambda *a: None)
        assert out["holds"] == []

    def test_gate_answer_reason_keeps_row_rechecked(self):
        out = gh.collect_holds(
            kanban_db=self._board(), now=NOW,
            recheck=lambda board, tid, body, status: "still held by o/b2")
        assert len(out["holds"]) == 1
        h = out["holds"][0]
        assert h["rechecked"] is True
        # The RECORDED reason stays verbatim — the re-ask is a liveness
        # question, not a licence to restate the hold.
        assert "claimed by other card" in h["reason"]
        assert gh.render_holds([h]) == [
            "b1/t1 — resource 'x' claimed by other card (o/b2) (held 11d13h)"]

    def test_unaskable_gate_keeps_the_row_marked_not_rechecked(self):
        def dead_gate(*a):
            raise ImportError("no flightdeck on this host")
        out = gh.collect_holds(kanban_db=self._board(), now=NOW,
                               recheck=dead_gate)
        assert len(out["holds"]) == 1
        h = out["holds"][0]
        assert h["rechecked"] is False
        line = gh.render_holds([h])[0]
        assert "NOT re-checked" in line            # the surface SAYS so

    def test_gate_error_answer_counts_as_unaskable(self):
        # gate.hook() never raises — a fault arrives as a 'gate error: ...'
        # STRING. Listing a row on a fault is honest ONLY if it says it was
        # not re-checked; treating the fault as a fresh reason would hide it.
        out = gh.collect_holds(
            kanban_db=self._board(), now=NOW,
            recheck=lambda *a: "gate error: RuntimeError: board gone")
        assert out["holds"][0]["rechecked"] is False

    def test_alerts_ask_the_gate_too(self):
        kb = self._board()
        conn = kb._conns["b1"]
        conn.execute("UPDATE tasks SET created_at = ?", (NOW - 8 * 3600,))
        conn.execute("UPDATE task_events SET created_at = ?",
                     (NOW - 8 * 3600,))
        posts = []
        gh.hold_alerts(kanban_db=kb, now=NOW, alert_fn=posts.append,
                       recheck=lambda *a: None)
        assert posts == []                       # the gate says it can start

    def test_recheck_gets_the_board_and_body(self):
        seen = []
        gh.collect_holds(
            kanban_db=self._board(), now=NOW,
            recheck=lambda board, tid, body, status: (
                seen.append((board, tid, body, status)) or "held"))
        assert seen == [("b1", "t1", "Effort: e\nUses: x (write)", "ready")]

    def test_no_recheck_kwarg_asks_the_real_gate_by_default(self, monkeypatch):
        """The surfaces (status / kanban blocked / effort status) get the
        re-ask WITHOUT wiring anything: the default is the gate hook path.
        When the gate cannot be reached the row survives, marked — the
        fault is a named state, never a silent drop."""
        def unavailable():
            raise ImportError("flightdeck is not installed")
        monkeypatch.setattr(gh, "_gate_hook", unavailable)
        out = gh.collect_holds(kanban_db=self._board(), now=NOW)
        assert len(out["holds"]) == 1
        assert out["holds"][0]["rechecked"] is False

    def test_default_path_drops_on_a_clean_gate_answer(self, monkeypatch):
        monkeypatch.setattr(gh, "_gate_hook",
                            lambda: (lambda *a: None))
        out = gh.collect_holds(kanban_db=self._board(), now=NOW)
        assert out["holds"] == []
