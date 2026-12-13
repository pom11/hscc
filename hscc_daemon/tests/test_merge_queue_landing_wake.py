"""A merge-queue landing must append a ``queue_landed`` board event (t_afcf8501).

The defect (measured 2026-12-12/13): the queue's squash-merge wrote only its
JSON ledger. The orchestrator's only wake surface is the ``task_events`` scan
in ``orch_waker``, so a landing never woke anyone and every gate re-check
needed a human message.

These tests are fully offline: a throwaway bare origin + clone (the
``test_merge_queue`` harness), an injected ``gh`` runner, and a fake hermes
board library over a ``tmp_path`` DB — no LIVE queue, board, or network is
ever touched (card GATE).
"""

import contextlib
import json
import sqlite3
import subprocess

from hscc_daemon import merge_queue as mq
from hscc_daemon.tests.test_merge_queue import (
    FakeGh,
    _repo_pair,
    _state,
)

# hermes' task_events DDL (hermes_cli/kanban_db.py:900), verbatim columns —
# a fixture narrower than the table it imitates is the blind spot no
# assertion can see (task_id is NOT NULL: the no-card skip is structural).
SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, assignee TEXT, body TEXT, status TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);
"""


def _registry_with_board(tmp_path, repo, board):
    path = tmp_path / "registry-board.yaml"
    path.write_text(
        "projects:\n"
        "- name: alpha\n"
        f"  repo: {repo}\n"
        f"  board: {board}\n"
        "  merge_queue:\n"
        "    enabled: true\n"
        "    gates: [\"true\"]\n"
    )
    return str(path)


def make_board(tmp_path, cards):
    """A board DB at ``tmp_path/kanban.db`` holding ``cards`` (ids)."""
    path = tmp_path / "kanban.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for card in cards:
        conn.execute("INSERT INTO tasks VALUES (?, 'worker', '', "
                     "'completed')", (card,))
    conn.commit()
    conn.close()
    return path


def _fake_lib(path, calls=None):
    """A kanban_db lib faking ``connect_closing`` over the board file.

    ``calls`` counts opens: a skip that never reaches the DB must be
    indistinguishable from a skip that raised — pin the count, not the log.
    """

    class FakeKanban:
        def connect_closing(self, db_path=None, board=None):
            if calls is not None:
                calls.append(board)
            conn = sqlite3.connect(str(path))
            conn.row_factory = sqlite3.Row
            return contextlib.closing(conn)

    return FakeKanban()


def _board_seam(monkeypatch, kb, boards=("alpha",)):
    from hscc_daemon import autodown
    monkeypatch.setattr(autodown, "_load_kanban_db_or_default", lambda: kb)
    monkeypatch.setattr(autodown, "_enum_board_names",
                        lambda *a, **k: (list(boards), False))


def _landing_events(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT task_id, kind, payload, created_at FROM task_events "
            "ORDER BY id").fetchall()]
    finally:
        conn.close()


# ── the full landing leg: a green tick writes the board row ────────────────

def test_landing_appends_queue_landed_event_to_the_board(tmp_path,
                                                         monkeypatch):
    """The regression pin proper: a clean green landing produces exactly one
    ``queue_landed`` row for the card, carrying the PR number and merge sha."""
    pair = _repo_pair(tmp_path)
    registry = _registry_with_board(tmp_path, pair["repo"], "alpha")
    board = make_board(tmp_path, ["t_card"])
    _board_seam(monkeypatch, _fake_lib(board))
    gh = FakeGh({7: {"headRefName": pair["branch"],
                     "headRefOid": pair["head"]}})
    mq.add_to_queue("alpha", 7, card="t_card", assignee="worker",
                    path=_state(tmp_path))

    result = mq.tick(state_path=_state(tmp_path),
                     root=str(tmp_path / "queue"),
                     registry_path=registry, gh_runner=gh,
                     git_runner=subprocess.run)

    assert result["processed"][0]["result"] == "merged", result
    rows = _landing_events(board)
    assert len(rows) == 1, rows
    assert rows[0]["task_id"] == "t_card"
    assert rows[0]["kind"] == mq.LANDING_EVENT_KIND == "queue_landed"
    payload = json.loads(rows[0]["payload"])
    assert payload["pr"] == 7
    assert payload["sha"] == "squash-7"
    assert payload["via"] == "hscc merge-queue"
    assert isinstance(rows[0]["created_at"], int)


# ── the emit seam: fail-safe, never a second driver ─────────────────────────

def _tickless_emit(tmp_path, monkeypatch, *, cfg, entry, kb=None,
                   boards=("alpha",)):
    logs = []
    if kb is not None:
        _board_seam(monkeypatch, kb, boards=boards)
    mq._emit_landing_wake("alpha", cfg, entry, "abc123def456", log=lambda m,
                          lvl="INFO": logs.append((lvl, m)))
    return logs


def test_no_board_configured_never_opens_the_db(tmp_path, monkeypatch):
    opens = []
    board = make_board(tmp_path, ["t_card"])
    _board_seam(monkeypatch, _fake_lib(board, calls=opens))
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "repo": "r"},
                          entry={"pr": 7, "card": "t_card"})
    assert logs == []
    assert opens == []                       # not even a connection
    assert _landing_events(board) == []


def test_unregistered_board_is_skipped_and_loud(tmp_path, monkeypatch):
    opens = []
    board = make_board(tmp_path, ["t_card"])
    _board_seam(monkeypatch, _fake_lib(board, calls=opens),
                boards=("beta",))
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "board": "alpha"},
                          entry={"pr": 7, "card": "t_card"})
    assert [lvl for lvl, _ in logs] == ["WARN"]
    assert "not registered" in logs[0][1]
    assert opens == []
    assert _landing_events(board) == []


def test_card_missing_from_board_is_skipped_and_loud(tmp_path, monkeypatch):
    board = make_board(tmp_path, ["t_other"])
    _board_seam(monkeypatch, _fake_lib(board))
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "board": "alpha"},
                          entry={"pr": 7, "branch": "wt/t_card"})
    assert [lvl for lvl, _ in logs] == ["WARN"]
    assert "not on board" in logs[0][1]
    assert _landing_events(board) == []


def test_no_card_and_no_card_branch_says_so(tmp_path, monkeypatch):
    opens = []
    board = make_board(tmp_path, [])
    _board_seam(monkeypatch, _fake_lib(board, calls=opens))
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "board": "alpha"},
                          entry={"pr": 7, "branch": "manual-fix"})
    assert [lvl for lvl, _ in logs] == ["WARN"]
    assert "no card" in logs[0][1]
    assert opens == []


def test_broken_board_fails_safe_not_fatal(tmp_path, monkeypatch):
    class Exploding:
        def connect_closing(self, db_path=None, board=None):
            raise sqlite3.OperationalError("database is locked")

    _board_seam(monkeypatch, Exploding())
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "board": "alpha"},
                          entry={"pr": 7, "card": "t_card"})
    assert [lvl for lvl, _ in logs] == ["WARN"]        # no raise
    assert "locked" in logs[0][1]


def test_hermes_absent_is_a_silent_no_op(tmp_path, monkeypatch):
    """``_load_kanban_db_or_default`` answering None (no hermes importable)
    is a legitimate state on a headless queue host — silent, not loud."""
    from hscc_daemon import autodown
    monkeypatch.setattr(autodown, "_load_kanban_db_or_default", lambda: None)
    logs = _tickless_emit(tmp_path, monkeypatch,
                          cfg={"name": "alpha", "board": "alpha"},
                          entry={"pr": 7, "card": "t_card"})
    assert logs == []
