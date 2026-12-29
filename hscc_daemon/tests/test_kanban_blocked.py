"""Tests for hscc_daemon.kanban_blocked — SHOW why a card is blocked + recover it.

Card t_ab177036. Hermes' ``reclaim_task`` cannot recover a ``blocked`` card —
its early guard returns False for a non-running task with no ``claim_lock``
(the guard is quoted in the module docstring as CODE; line numbers went stale
once already, t_365fcf3d) — so this module provides a working recovery path
(blocked → ready) plus a SHOW-why listing. These tests use a
fake kanban lib backed by in-memory sqlite boards (never the operator's live
~/.hermes), mirroring the pattern in test_autodown.py::_FakeKb but with the
richer task schema this feature reads/writes.

Important: recovery is never automatic and never bulk. Every test here uses an
EXPLICIT task id; there is no path that flips a card without one.
"""

import contextlib
import datetime
import inspect
import json
import re
import sqlite3
import time

import pytest

from hscc_daemon import kanban_blocked as kbx
from hscc_daemon import autodown
from hscc_daemon.tests import door_sandbox


_TASK_COLS = (
    "id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT, "
    "created_at INTEGER, block_kind TEXT, last_failure_error TEXT, "
    "consecutive_failures INTEGER, claim_lock TEXT, claim_expires INTEGER, "
    "worker_pid INTEGER"
)


class _FakeKb:
    """Fake Hermes kanban library backed by real in-memory sqlite boards.

    Supports a ``{slug: [task_dicts...]}`` shape (each task dict may carry any
    of the task columns; defaults applied) so tests can build blocked and
    non-blocked cards across multiple boards. Exposes ``list_boards()`` +
    ``connect_closing(board=...)`` exactly like autodown's enumeration seam.
    """

    def __init__(self, boards=None):
        self._conns = {}
        self.opened = []
        if boards is None:
            boards = {"default": []}
        for slug, tasks in boards.items():
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.execute(f"CREATE TABLE tasks ({_TASK_COLS})")
            conn.execute(
                "CREATE TABLE task_comments (id INTEGER PRIMARY KEY "
                "AUTOINCREMENT, task_id TEXT, author TEXT, body TEXT, "
                "created_at INTEGER)"
            )
            conn.execute(
                "CREATE TABLE task_events (id INTEGER PRIMARY KEY "
                "AUTOINCREMENT, task_id TEXT, run_id INTEGER, kind TEXT, "
                "payload TEXT, created_at INTEGER)"
            )
            for i, spec in enumerate(tasks):
                defaults = {
                    "title": "",
                    "assignee": None,
                    "status": "blocked",
                    "created_at": int(time.time()),
                    "block_kind": None,
                    "last_failure_error": None,
                    "consecutive_failures": 0,
                }
                defaults.update(spec)
                tid = defaults["id"] or f"{slug}-{i}"
                conn.execute(
                    "INSERT INTO tasks (id, title, assignee, status, "
                    "created_at, block_kind, last_failure_error, "
                    "consecutive_failures, claim_lock, claim_expires, "
                    "worker_pid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, defaults["title"], defaults["assignee"],
                     defaults["status"], defaults["created_at"],
                     defaults["block_kind"], defaults["last_failure_error"],
                     defaults["consecutive_failures"], None, None, None),
                )
            conn.commit()
            self._conns[slug] = conn

    def list_boards(self):
        return [{"slug": slug} for slug in self._conns]

    @contextlib.contextmanager
    def connect_closing(self, board=None):
        self.opened.append(board)
        conn = self._conns.get(board) or self._conns.get("default")
        yield conn


class _UnreachableKb:
    """kanban lib whose connect raises — exercises the fail-safe error path."""

    @contextlib.contextmanager
    def connect_closing(self, board=None):
        raise RuntimeError("DB unreachable")


def _old_ts(days_ago):
    return int(time.time()) - days_ago * 86400


def _assert_recovery_leaves_trail(kb, board, tid, reason):
    conn = kb._conns[board]
    events = conn.execute(
        "SELECT kind FROM task_events WHERE task_id=?", (tid,)).fetchall()
    assert any(e["kind"] == "recovered" for e in events)
    comments = conn.execute(
        "SELECT author, body FROM task_comments WHERE task_id=?", (tid,)).fetchall()
    assert any(c["author"] == "hscc-recover" for c in comments)
    if reason:
        assert any(reason in c["body"] for c in comments)


# ---------------------------------------------------------------------------
# list_blocked_tasks — SHOW why
# ---------------------------------------------------------------------------

class TestListBlocked:
    def test_list_only_blocked_across_multiple_boards(self):
        kb = _FakeKb({
            "hscc": [
                {"id": "b1", "status": "blocked", "block_kind": "capability",
                 "last_failure_error": "worker died loading model",
                 "created_at": _old_ts(3)},
                {"id": "r1", "status": "running"},
                {"id": "d1", "status": "done"},
            ],
            "ios-app": [
                {"id": "b2", "status": "blocked", "created_at": _old_ts(1)},
            ],
        })
        res = kbx.list_blocked_tasks(kb)
        ids = [t["id"] for t in res["tasks"]]
        assert "b1" in ids and "b2" in ids
        assert "r1" not in ids and "d1" not in ids
        for t in res["tasks"]:
            assert t["status"] == "blocked"

    def test_why_carries_block_kind_and_error(self):
        kb = _FakeKb({
            "default": [{
                "id": "x", "block_kind": "needs_input",
                "last_failure_error": "need the API key",
                "consecutive_failures": 3,
            }],
        })
        res = kbx.list_blocked_tasks(kb)
        t = res["tasks"][0]
        assert t["block_kind"] == "needs_input"
        assert "needs_input" in t["why"]
        assert "API key" in t["why"]
        assert "3 consecutive" in t["why"]

    def test_oldest_first(self):
        kb = _FakeKb({
            "default": [
                {"id": "new", "created_at": _old_ts(1)},
                {"id": "old", "created_at": _old_ts(30)},
            ],
        })
        ids = [t["id"] for t in kbx.list_blocked_tasks(kb)["tasks"]]
        assert ids == ["old", "new"]

    def test_aggregates_board_count(self):
        kb = _FakeKb({"a": [{"id": "1"}], "b": [{"id": "2"}]})
        assert kbx.list_blocked_tasks(kb)["boards"] == 2

    def test_unreadable_board_reported_not_crash(self):
        kb = _FakeKb({"ok": [{"id": "g", "status": "blocked"}]})
        # Break the second board by adding it after construction with no conn.
        kb._conns["broken"] = _BrokenConn()
        res = kbx.list_blocked_tasks(kb)
        assert any("unreadable" in e for e in res["errors"])
        assert [t["id"] for t in res["tasks"]] == ["g"]

    def test_kanban_unreachable_returns_error(self):
        res = kbx.list_blocked_tasks(_UnreachableKb())
        assert any("unreadable" in e for e in res["errors"])

    def test_reflects_why_no_reason_recorded(self):
        kb = _FakeKb({"default": [{"id": "z"}]})
        t = kbx.list_blocked_tasks(kb)["tasks"][0]
        assert "no block reason" in t["why"]


class _BrokenConn:
    def execute(self, *a, **k):
        raise RuntimeError("boom")

    def close(self):
        pass


# ---------------------------------------------------------------------------
# recover_blocked_task — working recovery path
# ---------------------------------------------------------------------------

class TestRecoverBlocked:
    def test_recovers_blocked_to_ready(self):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        label, ok = kbx.recover_blocked_task("c1", reason="verified done", kanban_db=kb)
        assert ok is True and label == "default"
        status = kb._conns["default"].execute(
            "SELECT status FROM tasks WHERE id='c1'").fetchone()["status"]
        assert status == "ready"

    def test_recovery_leaves_durable_trail(self):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        kbx.recover_blocked_task("c1", reason="operator verified", kanban_db=kb)
        _assert_recovery_leaves_trail(kb, "default", "c1", "operator verified")

    def test_unknown_id_returns_false(self):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        label, ok = kbx.recover_blocked_task("nope", kanban_db=kb)
        assert ok is False and label is None
        # untouched
        status = kb._conns["default"].execute(
            "SELECT status FROM tasks WHERE id='c1'").fetchone()["status"]
        assert status == "blocked"

    def test_never_mutates_non_blocked(self):
        kb = _FakeKb({"default": [{"id": "run", "status": "running"},
                                  {"id": "done", "status": "done"}]})
        label, ok = kbx.recover_blocked_task("run", kanban_db=kb)
        assert ok is False
        assert kb._conns["default"].execute(
            "SELECT status FROM tasks WHERE id='run'").fetchone()["status"] == "running"
        label2, ok2 = kbx.recover_blocked_task("done", kanban_db=kb)
        assert ok2 is False
        assert kb._conns["default"].execute(
            "SELECT status FROM tasks WHERE id='done'").fetchone()["status"] == "done"

    def test_scans_all_boards_finds_target(self):
        kb = _FakeKb({
            "a": [{"id": "other", "status": "done"}],
            "b": [{"id": "target", "status": "blocked"}],
        })
        label, ok = kbx.recover_blocked_task("target", kanban_db=kb)
        assert ok is True and label == "b"

    def test_unreachable_kanban_fails_cleanly(self):
        label, ok = kbx.recover_blocked_task("x", kanban_db=_UnreachableKb())
        assert ok is False and label is None

    def test_resets_failure_counter(self):
        kb = _FakeKb({"default": [{
            "id": "c1", "status": "blocked", "consecutive_failures": 9,
        }]})
        kbx.recover_blocked_task("c1", kanban_db=kb)
        assert kb._conns["default"].execute(
            "SELECT consecutive_failures FROM tasks WHERE id='c1'"
        ).fetchone()["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# CLI wiring (cmd_blocked)
# ---------------------------------------------------------------------------

class TestCmdBlocked:
    """CLI wiring for ``cmd_blocked``. Uses monkeypatch so the default
    kanban-lib loader (autodown._load_kanban_db_or_default) is redirected to a
    fake for the duration of each test — the same trick tests use for every
    daemon-side default; never touches the real ~/.hermes."""

    def test_list_json_is_valid(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked",
                                   "title": "Ship feature"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        monkeypatch.setattr(autodown, "registered_board_names",
                            lambda registry_path=None: ({"default"}, None))
        rc = kbx.cmd_blocked([], True)
        out = capsys.readouterr().out
        data = json.loads(out)
        assert rc == 0
        assert data["tasks"][0]["id"] == "c1"
        assert data["tasks"][0]["title"] == "Ship feature"

    def test_recover_cli(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        rc = kbx.cmd_blocked(["--recover", "c1", "--reason", "done"], True)
        out = capsys.readouterr().out
        data = json.loads(out)
        assert rc == 0 and data["recovered"] == "c1"
        _assert_recovery_leaves_trail(kb, "default", "c1", "done")

    def test_recover_unknown_id_error(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        rc = kbx.cmd_blocked(["--recover", "nope"], False)
        err = capsys.readouterr().err
        assert rc == 1 and "not found" in err

    def test_recover_requires_one_id(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        rc = kbx.cmd_blocked(["--recover"], False)
        err = capsys.readouterr().err
        assert rc == 1 and "requires a task id" in err

    def test_no_blocked_message(self, capsys, monkeypatch):
        kb = _FakeKb({"default": []})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        rc = kbx.cmd_blocked([], False)
        out = capsys.readouterr().out
        assert rc == 0 and "no blocked cards" in out


# ---------------------------------------------------------------------------
# cmd_kanban — group dispatcher
# ---------------------------------------------------------------------------

class TestCmdKanban:
    """``hscc kanban`` group routing: ``blocked`` locally, ``stale`` delegated
    to t_e751e652's kanban_cli when present, unknown subcommands rejected."""

    def test_help(self, capsys):
        rc = kbx.cmd_kanban(["--help"])
        out = capsys.readouterr().out
        assert rc == 0 and "blocked" in out and "--recover" in out

    def test_no_args_shows_help(self, capsys):
        rc = kbx.cmd_kanban([])
        assert rc == 0

    def test_routes_blocked(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        monkeypatch.setattr(autodown, "registered_board_names",
                            lambda registry_path=None: ({"default"}, None))
        rc = kbx.cmd_kanban(["blocked"])
        out = capsys.readouterr().out
        assert rc == 0 and "c1" in out and "no block reason" in out

    def test_routes_blocked_recover(self, capsys, monkeypatch):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        rc = kbx.cmd_kanban(["blocked", "--recover", "c1", "--reason", "ok"])
        out = capsys.readouterr().out
        assert rc == 0 and "recovered c1" in out

    def test_unknown_subcommand_rejected(self, capsys):
        rc = kbx.cmd_kanban(["bogus"])
        err = capsys.readouterr().err
        assert rc == 1 and "unknown kanban subcommand" in err


# ---------------------------------------------------------------------------
# GAP-C-2 — board enumeration is ONE seam, never a second copy
# ---------------------------------------------------------------------------

class TestBoardEnumerationSeam:
    """``_board_names`` must FORWARD to autodown._enum_board_names.

    Audit C GAP-C-2: the function carried a verbatim copy of the helper's body
    as a "helper not merged yet" fallback. Card t_e751e652 merged, so the copy
    was unreachable dead code — and a second copy of board enumeration is
    precisely the divergence this module's own docstring forbids (the boards
    "that block autodown" must be EXACTLY the boards "that blocked lists").
    These tests pin the seam structurally so the copy cannot come back.
    """

    def test_forwards_to_the_canonical_seam(self, monkeypatch):
        calls = []
        # An object the dead fallback could NOT consume (no board-listing
        # attribute at all): if the copy ever comes back, it resolves this to
        # the single default board instead of forwarding, and BOTH this test
        # and the source guard below fire.
        kb = object()

        def _sentinel(kanban_db, registered_only=False):
            calls.append(kanban_db)
            return (["alpha", "beta"], True)

        monkeypatch.setattr(autodown, "_enum_board_names", _sentinel)
        assert kbx._board_names(kb) == (["alpha", "beta"], True)
        assert calls == [kb]

    def test_no_inline_enumeration_left_in_the_source(self):
        """No ``list_boards`` logic may survive in the forwarding function."""
        src = inspect.getsource(kbx._board_names)
        assert "list_boards" not in src, (
            "GAP-C-2 regression: board enumeration duplicated in "
            "kanban_blocked instead of forwarded to autodown._enum_board_names")
        assert "_enum_board_names" in src

    def test_backcompat_shape_comes_from_the_seam(self):
        """A lib without ``list_boards`` still resolves to the single default
        board — but via the seam, so the rule lives in exactly one place."""
        class _NoListBoards:
            @contextlib.contextmanager
            def connect_closing(self, board=None):
                raise AssertionError("not reached")

        assert kbx._board_names(_NoListBoards()) == ([None], False)

    def test_enumeration_failure_propagates(self):
        """The seam's raise-on-failure contract is not swallowed here: the
        caller decides how to fail (same as autodown / kanban_live)."""
        class _Boom:
            def list_boards(self):
                raise RuntimeError("enumeration exploded")

        with pytest.raises(RuntimeError, match="enumeration exploded"):
            kbx._board_names(_Boom())

    def test_verbs_consume_the_seam_end_to_end(self, monkeypatch):
        """list_blocked_tasks / recover_blocked_task read boards through
        _board_names, so pinning the seam pins the verbs too."""
        kb = _FakeKb({"alpha": [{"id": "a1", "status": "blocked"}],
                      "beta": [{"id": "b1", "status": "blocked"}]})
        monkeypatch.setattr(autodown, "_load_kanban_db_or_default",
                            lambda: kb, raising=False)
        out = kbx.list_blocked_tasks()
        assert out["boards"] == 2
        assert {t["board"] for t in out["tasks"]} == {"alpha", "beta"}
        assert kb.opened == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# Listings use the read-only door (brew venv has no hermes_state)
# ---------------------------------------------------------------------------

class _FileKb:
    """A kanban lib whose boards are real sqlite FILES and whose write door
    FAILS — the listing must survive that, because hermes' write door
    (``connect_closing`` -> ``connect()``) is a write path that can fail for
    runtime reasons a SELECT never needs. The door raises
    ``No module named 'hermes_state'``, the historical shape of that failure.
    """

    def __init__(self, tmp_path, boards):
        self._paths = {}
        for slug, tasks in boards.items():
            path = tmp_path / f"{slug}.db"
            conn = sqlite3.connect(path)
            conn.execute(f"CREATE TABLE tasks ({_TASK_COLS})")
            conn.execute(
                "CREATE TABLE task_comments (id INTEGER PRIMARY KEY "
                "AUTOINCREMENT, task_id TEXT, author TEXT, body TEXT, "
                "created_at INTEGER)")
            for t in tasks:
                conn.execute(
                    "INSERT INTO tasks (id, title, status, created_at) "
                    "VALUES (?,?,?,?)",
                    (t["id"], t.get("title", ""), t.get("status", "blocked"),
                     t.get("created_at", _old_ts(10))))
                for body in t.get("comments", []):
                    conn.execute(
                        "INSERT INTO task_comments (task_id, author, body, "
                        "created_at) VALUES (?,?,?,?)",
                        (t["id"], "orch", body, int(time.time())))
            conn.commit()
            conn.close()
            self._paths[slug] = path

    def list_boards(self):
        return [{"slug": slug} for slug in self._paths]

    def kanban_db_path(self, board=None):
        return self._paths[board]

    @contextlib.contextmanager
    def connect_closing(self, board=None):
        raise ModuleNotFoundError("No module named 'hermes_state'")
        yield  # pragma: no cover


class TestListingsReadOnlyDoor:
    def test_blocked_listing_reads_without_the_write_door(self, tmp_path,
                                                          monkeypatch):
        monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
        kb = _FileKb(tmp_path, {
            "a": [{"id": "t_1", "comments": ["waiting on operator"]}],
            "b": [{"id": "t_2"}, {"id": "t_3", "status": "running"}],
        })
        out = kbx.list_blocked_tasks(kanban_db=kb)
        assert out["errors"] == []
        assert sorted(t["id"] for t in out["tasks"]) == ["t_1", "t_2"]
        t1 = next(t for t in out["tasks"] if t["id"] == "t_1")
        assert t1["comments"] == ["waiting on operator"]

    def test_stale_listing_reads_without_the_write_door(self, tmp_path,
                                                        monkeypatch):
        monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
        kb = _FileKb(tmp_path, {
            "a": [{"id": "t_old", "status": "todo",
                   "created_at": _old_ts(30)}],
        })
        out = autodown.list_stale_tasks(kanban_db=kb)
        assert not [e for e in out["errors"] if "hermes_state" in e]
        assert "a" in out["boards"]
        assert [t["id"] for t in out["tasks"]] == ["t_old"]


# ---------------------------------------------------------------------------
# t_365fcf3d — recovery trail rides the PUBLIC add_comment verb when present
# ---------------------------------------------------------------------------

class TestRecoveryPublicVerb:
    """The recovery comment goes through the loaded lib's public add_comment
    when it has one (1.0.2's kanban_db.add_comment); stubs without it keep the
    direct insert. Boards are the same in-memory fakes — no live board, ever.
    """

    def test_recovers_via_public_add_comment(self):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})
        calls = []

        def add_comment(conn, task_id, author, body):
            calls.append((task_id, author))
            # 1.0.2's verb: insert + paired event + its own commit.
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, "
                "created_at) VALUES (?,?,?,?)",
                (task_id, author, body, int(time.time())))
            conn.commit()

        setattr(kb, "add_comment", add_comment)
        label, ok = kbx.recover_blocked_task("c1", reason="ladder",
                                             kanban_db=kb)
        assert ok is True
        assert calls == [("c1", "hscc-recover")]
        _assert_recovery_leaves_trail(kb, "default", "c1", "ladder")

    def test_failing_public_verb_degrades_to_direct_insert(self):
        kb = _FakeKb({"default": [{"id": "c1", "status": "blocked"}]})

        def add_comment(conn, task_id, author, body):
            raise RuntimeError("verb exploded")

        setattr(kb, "add_comment", add_comment)
        label, ok = kbx.recover_blocked_task("c1", reason="degraded",
                                             kanban_db=kb)
        assert ok is True
        # The direct-insert fallback still leaves the full trail.
        _assert_recovery_leaves_trail(kb, "default", "c1", "degraded")

    def test_module_source_carries_no_hermes_internals_hooks(self):
        """t_365fcf3d: the module was ported off pre-1.0.2 Hermes-internals
        citations. It imports no Hermes module, names no hermes_state/
        SessionDB symbol, and cites hermes only by FUNCTION name — a
        file:line citation into hermes_cli rots (it did: :4491-4493 and
        :7789-7809 both died in the 1.0.2 restructure).
        """
        src = inspect.getsource(kbx)
        assert "hermes_state" not in src
        assert "SessionDB" not in src
        assert not re.search(r"hermes_cli[^ ]*:\d+", src), \
            "line-number citation into hermes_cli came back"
        assert not re.search(r"\bimport hermes_|from hermes_", src), \
            "kanban_blocked must never import a Hermes module directly"
# t_4564c680 — `hscc kanban blocked` is a list verb: it writes no daemon.log
# ---------------------------------------------------------------------------

class TestTheListingWritesNoDaemonLog:
    """``hscc kanban blocked --json`` must not create ``$HSCC_HOME/daemon.log``.

    ``kanban_blocked`` is sold as "List every BLOCKED task across ALL boards"
    (SUBCOMMAND_HELP, and the group help), and ``--json`` is a machine channel.
    It borrows autodown's board enumeration, including
    ``autodown._load_kanban_db_or_default`` at ``kanban_blocked.py:199``, whose
    failure branch appends one WARN through ``daemon_ops.log`` — measured in
    docs/audits/read-surface-logging_t_88abe739.md §2. The door now borrows the
    logger for that ONE call (``autodown.silent_read``); this guard is the
    surface's own so the invariant cannot be moved by another file (#704).
    """

    @pytest.fixture()
    def seal(self, tmp_path, monkeypatch):
        return door_sandbox.seal(tmp_path, monkeypatch)

    def test_blocked_json_creates_no_daemon_log(self, seal):
        door_sandbox.the_seal_actually_took()
        before = door_sandbox.snapshot(seal.hscc)
        proc = door_sandbox.run_read(seal, ["kanban", "blocked", "--json"])
        assert proc.returncode == 0, (
            f"kanban blocked --json exited {proc.returncode}\n"
            f"stdout: {proc.stdout[:800]}\nstderr: {proc.stderr[:800]}")
        payload = json.loads(proc.stdout)
        # The unreachable-library branch — the only one that reaches the WARN
        # leaf. Under the operator's live HOME the library IS importable and
        # ``errors`` would be empty, so this assert doubles as proof the child
        # read the sandbox rather than the live tree.
        # FIX-NOTE (port of 769 onto main): main's payload gained the
        # ``holds`` field and a second leaf reporting the same unreachable
        # reason — the shape is main's, the LAW (every error names the
        # branch, no log is written) is pinned here as written.
        assert payload["boards"] == 0 and payload["tasks"] == []
        assert set(payload["errors"]) == {"kanban lib unreachable"}, payload
        log = seal.hscc / "daemon.log"
        assert not log.exists(), (
            f"`hscc kanban blocked --json` created {log} — a list verb wrote "
            f"the daemon's log:\n{log.read_text()}")
        after = door_sandbox.snapshot(seal.hscc)
        assert after == before, (
            f"a read wrote HSCC state: {sorted(set(after) ^ set(before))}")
        # Control: the snapshot sees a write, so the asserts above are not
        # vacuous.
        (seal.hscc / "canary.json").write_text("{}", encoding="utf-8")
        assert door_sandbox.snapshot(seal.hscc) != before, (
            "the snapshot cannot see a write — the read-only assertion proves "
            "nothing")
