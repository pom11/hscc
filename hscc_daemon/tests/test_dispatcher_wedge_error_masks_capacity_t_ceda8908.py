"""AUDIT-REPRO t_ceda8908 (AUDIT-kanban-dispatch finding A) — NOT a fix.

Business logic (what SHOULD happen): hermes enforces kanban.max_in_progress
FLEET-wide, so the wedge detector must never call a board roomy while the
fleet is (possibly) at capacity. A board whose rows cannot be READ has an
UNKNOWN running count — treating it as zero is asserting "the fleet has
free slots" from missing data. The same module already fail-SAFEs (green,
no detection) when the kanban lib is wholesale unreachable
(dispatcher_wedge.py:1064-1074); a per-board read error must not flip that
posture to fail-CRITICAL.

Repro (fakes only — in-memory sqlite, no subprocess, no live state):
two boards, global cap 2, fleet genuinely AT capacity (board-a holds the
2 running tasks); board-b holds spawnable ready work. While a reads
clean, the fleet is judged at_capacity and no stall accumulates. Drop
board-a's tasks table (a per-board read error — WAL busy, mid-archival,
backup, permissions all do this in production) and the SAME physical
state (2 workers still running) now declares a GENUINE STALL, the state
that drives gateway-restart recovery.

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


def test_unreadable_board_masks_fleet_capacity_and_declares_stall(monkeypatch):
    monkeypatch.setattr(dw, "DISPATCHER_DETECT_TICKS", 2)
    fake = FakeKanban({
        "a": [("running", "x"), ("running", "x")],   # fleet fills the cap here
        "b": [("ready", "y")],                       # spawnable work lives here
    })

    # Tick 1 — everything readable, fleet genuinely AT capacity.
    cap1 = _capture(fake)
    st = {}
    dw.evaluate_stall_tick(cap1, st, 1000, hold_info=None)
    assert cap1["total_running"] == 2
    assert cap1["global_at_capacity"] is True
    assert cap1["roomy_spawnable"] == []
    assert st["stall_ticks"] == 0, "healthy-throttled fleet must not tick"

    # Production fault: board a becomes unreadable mid-run (busy/locked).
    fake._conns["a"].execute("DROP TABLE tasks")

    # Ticks 2..3 — NOTHING ELSE CHANGED (both workers still running), yet:
    cap2 = _capture(fake)
    assert cap2["errors"], "the read error is captured on the board"
    change1, _ = dw.evaluate_stall_tick(cap2, st, 1060, hold_info=None)
    change2, stall = dw.evaluate_stall_tick(cap2, st, 1120, hold_info=None)

    # The failing expectation = the defect: a stall is DECLARED on a fleet
    # whose capacity state is unknowable, purely because the errored board's
    # 2 running tasks vanished from the fleet total.
    assert cap2["total_running"] == 0
    assert stall is True
    assert change2 == 1
    assert cap2["roomy_spawnable"] == ["b"]


def test_capture_exposes_errors_but_predicate_never_reads_them():
    """Companion pin: `errors` reaches the stream, but grep-visible proof it
    is absent from every gate of evaluate_stall_tick / the roomy decision."""
    import inspect
    src_eval = inspect.getsource(dw.evaluate_stall_tick)
    src_cap = inspect.getsource(dw._capture_kanban)
    assert '"errors"' in src_cap          # captured
    assert "errors" not in src_eval       # ...and never consulted by the gate
