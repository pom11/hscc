"""AUDIT-REPRO t_ceda8908 (AUDIT-kanban-dispatch finding A) — NOT a fix.

Convention (reviewer 18:53): these tests assert the CORRECT behaviour and
carry @pytest.mark.xfail(strict=True) — they are RED-BY-CONTRACT (reported as
xfail) until a fix PR lands, and that fix PR deletes the marker. Weakening or
inverting an assertion back to "assert the bug" is a send-back.

Business logic (what SHOULD happen): hermes enforces kanban.max_in_progress
FLEET-wide, so the wedge detector must never call a board roomy while the
fleet is (possibly) at capacity. A board whose rows cannot be READ has an
UNKNOWN running count — treating it as zero is asserting "the fleet has
free slots" from missing data. The same module already fail-SAFEs (green,
no detection) when the kanban lib is wholesale unreachable
(dispatcher_wedge.py:1064-1074); a per-board read error must not flip that
posture to fail-CRITICAL.

Scenario (fakes only — in-memory sqlite, no subprocess, no live state):
two boards, global cap 2, fleet genuinely AT capacity (board-a holds the
2 running tasks); board-b holds spawnable ready work. While a reads
clean, the fleet is judged at_capacity and no stall accumulates. Drop
board-a's tasks table (a per-board read error — WAL busy, mid-archival,
backup, permissions all do this in production) and the SAME physical
state (2 workers still running) must stay fail-safe: an unknowable
capacity state is NOT a GENUINE STALL.

Run:
  HSCC_STATE_DIR=$(mktemp -d) python -m pytest -q \
    hscc_daemon/tests/test_dispatcher_wedge_error_masks_capacity_t_ceda8908.py
"""
import sqlite3
from contextlib import contextmanager

import pytest

from hscc_daemon import dispatcher_wedge as dw


class FakeKanban:
    """Two-board hermes-shaped fake (same shape as test_dispatcher_wedge)."""

    def __init__(self, boards):
        self._conns = {}
        for slug, rows in boards.items():
            conn = sqlite3.connect(":memory:")
            conn.execute(
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, "
                "assignee TEXT, claim_lock TEXT)"
            )
            for i, (status, assignee) in enumerate(rows):
                conn.execute(
                    "INSERT INTO tasks VALUES (?,?,?,?)",
                    (f"{slug}-{i}", status, assignee, None))
            conn.commit()
            self._conns[slug] = conn

    def list_boards(self):
        return [{"slug": s} for s in self._conns]

    @contextmanager
    def connect_closing(self, board=None):
        yield self._conns.get(board) or self._conns.get("default")

    def has_spawnable_ready(self, conn):
        return bool(conn.execute(
            "SELECT 1 FROM tasks WHERE status='ready' AND assignee IS NOT "
            "NULL AND claim_lock IS NULL LIMIT 1").fetchone())

    def has_spawnable_review(self, conn):
        return bool(conn.execute(
            "SELECT 1 FROM tasks WHERE status='review' AND assignee IS NOT "
            "NULL AND claim_lock IS NULL LIMIT 1").fetchone())


def _capture(fake):
    return dw._capture_kanban(kanban_db=fake, max_in_progress=2,
                              max_per_profile=None, review_capable=False)


@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_ceda8908 F1: per-board read error drops that board's running "
    "tasks from the fleet total and a false GENUINE STALL is declared"))
def test_unreadable_board_must_not_declare_a_stall(monkeypatch):
    monkeypatch.setattr(dw, "DISPATCHER_DETECT_TICKS", 2)
    fake = FakeKanban({
        "a": [("running", "x"), ("running", "x")],   # fleet fills the cap here
        "b": [("ready", "y")],                       # spawnable work lives here
    })

    # Tick 1 — everything readable, fleet genuinely AT capacity. These are
    # the healthy-throttled expectations; correct and green today.
    cap1 = _capture(fake)
    st = {}
    dw.evaluate_stall_tick(cap1, st, 1000, hold_info=None)
    assert cap1["total_running"] == 2
    assert cap1["global_at_capacity"] is True
    assert cap1["roomy_spawnable"] == []
    assert st["stall_ticks"] == 0, "healthy-throttled fleet must not tick"

    # Production fault: board a becomes unreadable mid-run (busy/locked).
    fake._conns["a"].execute("DROP TABLE tasks")

    # Ticks 2..3 — NOTHING ELSE CHANGED (both workers still running).
    cap2 = _capture(fake)
    assert cap2["errors"], "the read error is captured on the board"
    dw.evaluate_stall_tick(cap2, st, 1060, hold_info=None)
    change2, stall = dw.evaluate_stall_tick(cap2, st, 1120, hold_info=None)

    # Correct behaviour: board a's running count is UNKNOWN, so the fleet
    # capacity state is unknowable — the detector must fail SAFE exactly as
    # it does for a wholesale-unreachable kanban lib: the unknowable ticks
    # do not count, and NO stall is declared on a fleet that is (possibly)
    # legitimately at capacity.
    assert st["stall_ticks"] == 0, (
        "a tick whose capacity state is unknowable must not count toward "
        "the stall streak")
    assert change2 == 0, "nothing may be newly DECLARED off an errored read"
    assert stall is False, (
        "false GENUINE STALL declared while an errored board's 2 running "
        "tasks silently left the fleet total")
    assert st["declared"] is False


@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_ceda8908 F1: the stall gate never consults capture['errors']"))
def test_read_errors_must_be_consulted_by_the_stall_gate():
    """Companion pin: `errors` reaches the stream AND the stall gate must
    read it — a per-board read error is exactly the state the fail-safe
    posture exists for."""
    import inspect
    src_eval = inspect.getsource(dw.evaluate_stall_tick)
    src_cap = inspect.getsource(dw._capture_kanban)
    assert '"errors"' in src_cap          # captured (green today)
    assert "errors" in src_eval           # consulted by the gate (red today)
