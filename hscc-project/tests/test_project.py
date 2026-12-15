"""Tests for `flightdeck project` (commands/project.py + core/project_lifecycle.py).

Every external effect is stubbed:

- ``FakeRun`` — a stateful subprocess runner for git + gh. It tracks whether
  the repo has been initialized and committed so idempotency is REAL: after
  ``git init`` succeeds, ``rev-parse --is-inside-work-tree`` returns 0.
- ``FakeTG``  — the telegram MCP client, same shape as core.telegram expects.
- ``FakeKanban`` — a stand-in for ``hermes_cli.kanban_db`` with the tiny
  surface lifecycle uses: ``board_exists`` + ``create_board`` (mkdir-p).

No test touches real git, the network, Telegram, or the live cluster. The
registry is written to a pytest tmp_path, never ~/.flightdeck.
"""

import argparse
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from flightdeck.commands import project as project_cmd
from flightdeck.core import project_lifecycle, registry, session_discovery

# reuse the sibling suite's writer-answer helper (precedent:
# test_project_runtime_delegation.py imports these fakes across files)
sys.path.insert(0, str(Path(__file__).parent))
from test_project_lifecycle import writer_success  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

class FakeRun:
    """A stateful (cmd_list, cwd) -> proc runner for git + gh.

    Tracks the repo lifecycle so idempotency is enforced, not assumed:
    ``git init`` flips ``is_repo`` on; ``git commit`` succeeds only after
    ``git add``; a second ``git init``/``commit`` is a no-op that errors
    ("already exists"/"nothing to commit"). Callers can also ``fail()`` an
    arbitrary command to exercise partial-failure paths deterministically.
    """

    def __init__(self, *, is_repo=False, committed=False, profiles=()):
        self.is_repo = is_repo
        self.committed = committed
        self.profiles = set(profiles)   # profiles `hermes profile list` reports
        self.created_profiles = []      # profiles actually created
        self.deleted_profiles = []      # profiles `profile delete` removed
        self.fail_cmd = None      # e.g. ("git", "init") fail next matching call
        self.fail_stderr = "boom"
        self.calls: list[list[str]] = []

    def fail_next(self, prefix: tuple, stderr: str = "boom"):
        """Make the next call whose cmd starts with ``prefix`` return rc 1."""
        self.fail_cmd = prefix
        self.fail_stderr = stderr

    def _proc(self, cmd, rc, stdout="", stderr=""):
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    def __call__(self, cmd, cwd):
        self.calls.append(list(cmd))
        if self.fail_cmd and cmd[: len(self.fail_cmd)] == list(self.fail_cmd):
            self.fail_cmd = None
            return self._proc(cmd, 1, "", self.fail_stderr)
        # Success-path writers get success reports (t_6232f75a): a failed
        # TEMPLATE now fails the profile step, so a green-path fake must not
        # answer the JSON-parsing writer callers with empty stdout.
        rep = writer_success(cmd)
        if rep is not None:
            return rep

        if cmd[0] == "hermes":
            if cmd[1] == "profile":
                if cmd[2] == "list":
                    return self._proc(cmd, 0, "\n".join(sorted(self.profiles)) + "\n")
                if cmd[2] == "create":
                    target = cmd[3]
                    self.created_profiles.append(target)
                    self.profiles.add(target)
                    return self._proc(cmd, 0)
                if cmd[2] == "delete":
                    # t_9a9aeab1 rollback path: `hermes profile delete <n> --yes`.
                    target = cmd[3]
                    self.deleted_profiles.append(target)
                    self.profiles.discard(target)
                    return self._proc(cmd, 0)
            raise AssertionError(f"FakeRun does not know this hermes command: {cmd!r}")

        if cmd[0] == "git":
            if cmd[1] == "rev-parse":
                # rev-parse --is-inside-work-tree / --verify HEAD
                if "--verify" in cmd:
                    return self._proc(
                        cmd, 0 if self.committed else 128,
                        "abc1234" if self.committed else "",
                    )
                return self._proc(cmd, 0 if self.is_repo else 128,
                                  "true" if self.is_repo else "")
            if cmd[1] == "init":
                if self.is_repo:
                    return self._proc(cmd, 1, "", "Reinitialized existing Git repository")
                self.is_repo = True
                return self._proc(cmd, 0, "Initialized empty Git repository")
            if cmd[1] == "add":
                return self._proc(cmd, 0, "")
            if cmd[1] == "commit":
                if self.committed:
                    return self._proc(cmd, 1, "", "nothing to commit, working tree clean")
                self.committed = True
                return self._proc(cmd, 0, "1 file changed")
        if cmd[0] == "gh":
            if cmd[1] == "repo":
                return self._proc(cmd, 0, "created repository")
        raise AssertionError(f"FakeRun does not know this command: {cmd!r}")


class FakeTG:
    """A (tool, args) -> str telegram client, same shape core.telegram uses."""

    def __init__(self, topics=None):
        self.state = dict(topics or {})   # id -> name
        self.calls = []

    def __call__(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if tool_name == "telegram_topic_status":
            return "\n".join(
                f"topic_id={tid} title={n}" for tid, n in sorted(self.state.items())
            )
        if tool_name == "telegram_topic_create":
            new_id = max(self.state) + 1 if self.state else 1
            self.state[new_id] = arguments["name"]
            return f"created topic_id={new_id} title={arguments['name']}"
        raise AssertionError(f"FakeTG does not know tool {tool_name!r}")


class FakeKanban:
    """A stand-in for hermes_cli.kanban_db: board_exists + create_board.

    ``create_board`` is mkdir-p (returns existing when present), mirroring the
    real Hermes semantics so idempotency is real.
    """

    def __init__(self, boards=()):
        self.boards = set(boards)
        self.created = []

    def board_exists(self, slug):
        return slug in self.boards

    def create_board(self, slug):
        if slug not in self.boards:
            self.boards.add(slug)
            self.created.append(slug)
        return {"slug": slug}


def _ns(**kw):
    defaults = dict(
        client=None, run=None, kanban=None, registry=None, json=False,
        apply=False, dry_run=False, name="", repo=None, github=False,
        private=False, project_cmd=None, session_db=None,
        default_db=_FakeDefaultDBProvider(),
        # Chat tests exercise the IN-PLACE exec (tmux_chat branch A); pin the
        # env so they are deterministic outside tmux too. Branch B/C have
        # their own tests in test_tmux_chat.py.
        chat_env={"TMUX": "1"},
    )
    defaults.update(kw)
    return argparse.Namespace(**defaults)


class FakeDefaultDB:
    """In-memory stand-in for the DEFAULT profile's state.db (telegram side).

    Mirrors the tiny slice of ``hermes_state.SessionDB`` the discovery path
    uses: ``list_sessions_rich(source='telegram')``. ``rows`` are raw row
    dicts (with ``thread_id``, ``id``, ``title``, ``message_count``,
    ``started_at``, ``last_active``) exactly as hermes returns them. This fake
    never touches a real file — no ``~/.hermes/state.db`` is ever opened in
    tests.
    """

    def __init__(self, rows=()):
        self._rows = list(rows)
        self.closed = False

    def list_sessions_rich(self, source, limit=5000):
        assert source == "telegram", f"unexpected source {source!r}"
        return list(self._rows)

    def close(self):
        self.closed = True


class _FakeDefaultDBProvider:
    """A ``default_db`` seam value: an opener returning a shared fake DB.

    Pass the SAME provider to the command under test so any read-only default
    open returns the configured telegram rows. The default in ``_ns`` is a
    fresh empty one, so existing chat tests never reach the real default
    profile's state.db (again: no test touches the operator's ~/.hermes DB).
    """

    def __init__(self, rows=()):
        self._db = FakeDefaultDB(rows)

    def __call__(self, profile):
        return self._db

    @property
    def db(self):
        return self._db


class FakeSessionDB:
    """In-memory stand-in for the session step's state.db (never real files).

    Mirrors ``hermes_state.SessionDB`` for the methods the lifecycle session
    step AND session discovery use: ``resolve_session_by_title``,
    ``get_session`` (id lookup), ``list_sessions_rich`` (title scan) and
    ``message_count`` (full-history count). ``_open()`` adapts it into the
    ``_session_db`` seam the command layer threads to ``create_project``.
    """

    def __init__(self, titled=()):
        self._rows = {
            sid: {"id": sid, "title": title, "message_count": 0,
                  "started_at": None, "last_active": None, "source": "cli"}
            for sid, title in titled
        }
        # Bookkeeping used by existing lifecycle-step tests (assert on the
        # fake's internals for created ids / titled names) — keep in step with
        # the row store so both views agree.
        self._ids = [sid for sid, _ in titled]
        self._titled = {t for _, t in titled}
        self.closed = False

    def resolve_session_by_title(self, title):
        return title in self._titled or (
            any(r["title"] == title for r in self._rows.values()))

    def create_session(self, sid, **kwargs):
        if sid not in self._rows:
            self._rows[sid] = {
                "id": sid, "title": "", "message_count": 0,
                "started_at": None, "last_active": None, "source": "cli",
            }
            self._ids.append(sid)

    def set_session_title(self, sid, title):
        if sid not in self._rows:
            self._rows[sid] = {
                "id": sid, "title": title, "message_count": 0,
                "started_at": None, "last_active": None, "source": "cli",
            }
            self._ids.append(sid)
        self._rows[sid]["title"] = title
        self._titled.add(title)

    def get_session(self, session_id):
        row = self._rows.get(session_id)
        return dict(row) if row else None

    def list_sessions_rich(self, limit=5000):
        return [dict(r) for r in self._rows.values()]

    def message_count(self, session_id):
        row = self._rows.get(session_id)
        return (row or {}).get("message_count") or 0

    def close(self):
        self.closed = True


def _db_session(name):
    """Adapt ``name``-scoped fakes into the ``session_db`` args seam value."""
    return _FakeSessionDBProvider(name)


class _FakeSessionDBProvider:
    """A ``session_db`` seam value: an opener keyed to one project's state.

    Tracks the titled sessions for the orchestrator profile of ``name``. Pass
    the SAME provider to a new-then-repair pair so the repair sees the session
    that `new` created (idempotency is real, not assumed).
    """

    def __init__(self, name):
        self._name = name
        self._db = FakeSessionDB()

    def __call__(self, profile):
        # The lifecycle resolves the "this project's session title" from `name`.
        return self._db

    @property
    def db(self):
        return self._db


def _reg(tmp_path):
    """A registry path inside a tmp_path."""
    return str(tmp_path / "registry.yaml")


def _assert_has(reg, name):
    """The registry contains a project named ``name``; return it."""
    return registry.get_project(name, path=reg)


# --------------------------------------------------------------------------- #
# new — dry-run touches nothing
# --------------------------------------------------------------------------- #

def test_new_dry_run_mutates_nothing(tmp_path, capsys):
    reg = _reg(tmp_path)
    run, tg, kb = FakeRun(), FakeTG(), FakeKanban()
    rc = project_cmd.cmd_new(_ns(
        name="zeta", repo=str(tmp_path / "zeta"), registry=reg,
        run=run, client=tg, kanban=kb, dry_run=True, apply=False,
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing performed" in out
    # nothing touched: no git, no telegram, no board, no roadmap, no registry
    assert run.calls == []
    assert tg.calls == []
    assert kb.created == []
    assert not (tmp_path / "zeta").exists()

    # A fresh run (not --dry-run but also not --apply) is the same: refused.
    rc2 = project_cmd.cmd_new(_ns(
        name="zeta", repo=str(tmp_path / "zeta"), registry=reg,
        run=run, client=tg, kanban=kb, apply=False,
    ))
    capsys.readouterr()
    assert rc2 == 0
    assert run.calls == [] and tg.calls == [] and kb.created == []
    assert not (tmp_path / "zeta").exists()


def test_new_apply_creates_everything_and_repairs(tmp_path, capsys):
    """Full happy path: apply creates repo+topic+board+roadmap+registry, and
    re-running with apply repairs (no duplication, nothing re-created)."""
    reg = _reg(tmp_path)
    run, tg, kb = FakeRun(), FakeTG(), FakeKanban()
    sdb = _db_session("zeta")
    repo = str(tmp_path / "zeta")

    rc = project_cmd.cmd_new(_ns(
        name="zeta", repo=repo, registry=reg, run=run, client=tg, kanban=kb,
        session_db=sdb, apply=True,
    ))
    capsys.readouterr()
    assert rc == 0

    # Registry entry bound to repo + board; the topic field is retained for
    # historical data only and is NOT set (Telegram surface removed).
    p = _assert_has(reg, "zeta")
    assert p.repo == repo
    assert p.board == "zeta"
    assert p.topic is None and tg.state == {}  # no telegram topic created
    assert p.topic_name is None

    # Repo inited + seeded ROADMAP.md.
    assert run.is_repo and run.committed
    assert (tmp_path / "zeta" / "ROADMAP.md").exists()

    # Board created once.
    assert kb.created == ["zeta"]

    # Orchestrator profile + chat session provisioned once.
    assert run.created_profiles == ["zeta-orch"]
    assert len(sdb.db._ids) == 1  # exactly one session created
    assert list(sdb.db._titled) == ["zeta"]

    # ---- re-run (repair) must not duplicate anything ----
    run2, tg2, kb2 = FakeRun(is_repo=True, committed=True, profiles={"zeta-orch"}), FakeTG(tg.state), FakeKanban(kb.boards)
    rc = project_cmd.cmd_new(_ns(
        name="zeta", repo=repo, registry=reg, run=run2, client=tg2, kanban=kb2,
        session_db=sdb, apply=True,
    ))
    capsys.readouterr()
    assert rc == 0
    # No second topic created, no second board created, no second commit.
    assert len(tg2.state) == len(tg.state)
    assert kb2.created == []
    # Profile + session not recreated on repair (idempotent).
    assert run2.created_profiles == []
    assert list(sdb.db._titled) == ["zeta"] and len(sdb.db._ids) == 1
    # Registry still one entry.
    assert len(registry.load_registry(reg)) == 1


def test_new_apply_prints_merge_queue_enable(tmp_path, capsys):
    """FIX W2-3: a created project's panel names its queue-enable command.

    The queue is default-OFF for a new project (no declared gates ->
    merge_queue.default_reason reports "no gates"), and a CLI enable override
    without gates buys nothing, so `project new` deliberately writes NO state
    entry — the pinned fix is the printed command, not a registration."""
    reg = _reg(tmp_path)
    run, tg, kb = FakeRun(), FakeTG(), FakeKanban()
    rc = project_cmd.cmd_new(_ns(
        name="zeta", repo=str(tmp_path / "zeta"), registry=reg,
        run=run, client=tg, kanban=kb, session_db=_db_session("zeta"),
        apply=True,
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert "next steps:" in out
    assert "hscc merge-queue enable zeta" in out


def test_new_apply_prints_operator_checklist(tmp_path, capsys):
    """FIX W2-4 (t_fa5c6ab5): the SUCCESS PANEL must name the two operator-
    only steps the W2 e2e found missing — the tmux pane for <name>-orch and
    the fleet-check cron note. A never-paned fresh orch is the exact state
    the orchpad no-pane wake-retry loop was BORN from (t_a5970748); the
    waker's first-run grace is a backstop, and this print is the fix proper.

    Measured shape pinned: on a GREEN run the words pane, orch, tmux,
    fleet-check and cron all reach the operator, not just a success count."""
    reg = _reg(tmp_path)
    run, tg, kb = FakeRun(), FakeTG(), FakeKanban()
    rc = project_cmd.cmd_new(_ns(
        name="zeta", repo=str(tmp_path / "zeta"), registry=reg,
        run=run, client=tg, kanban=kb, session_db=_db_session("zeta"),
        apply=True,
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert "created." in out                      # the old last line stays
    for token in ("pane", "tmux", "zeta-orch", "hscc project chat zeta",
                  "fleet-check", "cron"):
        assert token in out, f"checklist missing {token!r}"


# --------------------------------------------------------------------------- #
# idempotency of each step, run twice, in isolation
# --------------------------------------------------------------------------- #

def test_each_step_is_idempotent_when_run_twice(tmp_path):
    """Every lifecycle step run twice leaves no duplicates and no errors."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "alpha")

    # Step 1: git repo
    run = FakeRun()
    first = project_lifecycle.ensure_git_repo(repo, _run=run)
    assert first["status"] == "created"
    second = project_lifecycle.ensure_git_repo(repo, _run=FakeRun(is_repo=True, committed=True))
    assert second["status"] == "exists"
    assert run.calls.count(["git", "init"]) == 1

    # Step 2 (topic) is removed with the Telegram surface — see create_project.

    # Step 3: board
    kb = FakeKanban()
    project_lifecycle.ensure_board("alpha", _kanban=kb)
    project_lifecycle.ensure_board("alpha", _kanban=kb)
    assert kb.boards == {"alpha"} and kb.created == ["alpha"]

    # Step 4: roadmap
    project_lifecycle.ensure_roadmap(repo, _run=FakeRun(is_repo=True))
    project_lifecycle.ensure_roadmap(repo, _run=FakeRun(is_repo=True))
    roadmap_text = (tmp_path / "alpha" / "ROADMAP.md").read_text()
    assert "## Now" in roadmap_text and "## Next" in roadmap_text and "## Later" in roadmap_text

    # Step 5: registry (upsert twice -> one entry)
    project_lifecycle.upsert_project(reg, name="alpha", repo=repo)
    project_lifecycle.upsert_project(reg, name="alpha", repo=repo, board="alpha", topic=7)
    assert len(registry.load_registry(reg)) == 1
    assert registry.load_registry(reg)[0].board == "alpha"
    assert registry.load_registry(reg)[0].topic == 7


# --------------------------------------------------------------------------- #
# partial failure: what succeeded is recorded + the retry command is given
# --------------------------------------------------------------------------- #

def test_partial_failure_records_successes_and_reports_retry(tmp_path, capsys):
    """Board step fails after repo+topic+roadmap succeed: those are recorded in
    the registry, the failure is reported with the exact retry command, and a
    re-run repairs only the missing board."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "beta")
    run = FakeRun()
    tg = FakeTG()
    sdb = _db_session("beta")

    # Make the board step fail: board_exists raises.
    class FlakyKanban:
        def board_exists(self, slug):
            raise RuntimeError("network unreachable")
        def create_board(self, slug):
            raise RuntimeError("network unreachable")

    rc = project_cmd.cmd_new(_ns(
        name="beta", repo=repo, registry=reg, run=run, client=tg,
        kanban=FlakyKanban(), session_db=sdb, apply=True,
    ))
    out = capsys.readouterr().out
    assert rc == 1
    assert "partial failure" in out
    assert "retry command: flightdeck project new beta --repo" in out

    # Repo + roadmap succeeded and ARE recorded; board not recorded (failed)
    # and topic is left unset (Telegram surface removed -> step skipped).
    p = _assert_has(reg, "beta")
    assert p.repo == repo
    assert p.topic is None                # topic step skipped (Telegram removed)
    assert p.roadmap == "ROADMAP.md"      # roadmap succeeded -> recorded
    assert p.board is None                # board failed -> NOT recorded (unknown)
    assert p.topic_name is None
    assert (tmp_path / "beta" / "ROADMAP.md").exists()

    # Re-run with a healthy kanban provider repairs ONLY the board.
    run2 = FakeRun(is_repo=True, committed=True, profiles={"beta-orch"})
    tg2 = FakeTG(tg.state)
    kb2 = FakeKanban()
    rc = project_cmd.cmd_new(_ns(
        name="beta", repo=repo, registry=reg, run=run2, client=tg2,
        kanban=kb2, session_db=sdb, apply=True,
    ))
    capsys.readouterr()
    assert rc == 0
    # No new roadmap (exists), only the board created.
    assert kb2.created == ["beta"]
    assert len(tg2.state) == len(tg.state)
    assert run2.created_profiles == []  # profile not recreated on repair
    p = _assert_has(reg, "beta")
    assert p.board == "beta"              # now repaired
    assert len(registry.load_registry(reg)) == 1


# --------------------------------------------------------------------------- #
# W2-2: provider-unavailable is a REPORTED board-step failure, never a traceback
# --------------------------------------------------------------------------- #

def _force_w2_provider_state(monkeypatch, tmp_path):
    """Recreate the W2 isolated-home state: an in-process-capable runtime,
    but no Hermes agent source tree at HERMES_AGENT_PATH.

    ``_in_process_runtime`` is patched to report success so ``ensure_board``
    takes the in-process branch deterministically (on a test host that cannot
    import hermes_cli it would otherwise delegate to the hermes venv instead);
    HERMES_AGENT_PATH points at a missing dir so the REAL
    ``kanban._load_kanban_db`` raises the REAL KanbanError with the actionable
    "Set HERMES_AGENT_PATH if it lives elsewhere." wording.
    """
    monkeypatch.setattr(project_lifecycle, "_in_process_runtime",
                        lambda: (object(), object(), None))
    monkeypatch.setenv("HERMES_AGENT_PATH", str(tmp_path / "no-hermes-agent"))


def test_ensure_board_reports_unavailable_provider_not_raises(monkeypatch, tmp_path):
    """The exact W2 escape site: `_resolve_kanban` -> KanbanError must be
    converted to LifecycleError by ensure_board, message included, so
    create_project collects it as a step failure."""
    _force_w2_provider_state(monkeypatch, tmp_path)
    with pytest.raises(project_lifecycle.LifecycleError) as ei:
        project_lifecycle.ensure_board("alpha")
    assert "HERMES_AGENT_PATH" in str(ei.value)


def test_provider_unavailable_reports_board_step_not_traceback(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """W2-2 regression: `project new --apply` with no Hermes source at
    HERMES_AGENT_PATH exits 1 with a FAILED board row naming the fix — it must
    not abort with a KanbanError traceback."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "w2")
    run = FakeRun()
    sdb = _db_session("w2")
    _force_w2_provider_state(monkeypatch, tmp_path)

    rc = project_cmd.cmd_new(_ns(
        name="w2", repo=repo, registry=reg, run=run, client=FakeTG(),
        session_db=sdb, apply=True,
    ))
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL" in out and "board" in out
    assert "HERMES_AGENT_PATH" in out       # actionable KanbanError wording kept
    assert "partial failure" in out
    assert "retry command:" in out

    # Repo + roadmap succeeded and are recorded; the board is not (failed).
    p = _assert_has(reg, "w2")
    assert p.repo == repo
    assert p.board is None


def test_failed_repo_step_writes_no_registry(tmp_path, capsys):
    """The one guard: with no repo there is nothing valid to record."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "delta")

    run = FakeRun()
    run.fail_next(("git", "init"), stderr="permission denied")
    rc = project_cmd.cmd_new(_ns(
        name="delta", repo=repo, registry=reg, run=run, client=FakeTG(), kanban=FakeKanban(), apply=True,
    ))
    capsys.readouterr()
    assert rc == 1
    assert registry.load_registry(reg) == []  # nothing recorded


# --------------------------------------------------------------------------- #
# project list — read-only, never mutates
# --------------------------------------------------------------------------- #

def test_list_shows_columns_and_health(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "sigma")
    (tmp_path / "sigma").mkdir()
    kb = FakeKanban(boards={"sigma"})
    registry.add_project("sigma", repo=repo, board="sigma", topic=140, path=reg)

    rc = project_cmd.cmd_list(_ns(registry=reg, run=FakeRun(), kanban=kb))
    out = capsys.readouterr().out
    assert rc == 0
    assert "sigma" in out
    assert "HEALTH" in out
    assert "ok" in out

    # Read-only: nothing was created or mutated.
    assert kb.created == []


def test_list_json_shape(tmp_path, capsys):
    import json

    reg = _reg(tmp_path)
    repo = str(tmp_path / "tau")
    (tmp_path / "tau").mkdir()
    kb = FakeKanban()
    tg = FakeTG()
    registry.add_project("tau", repo=repo, path=reg)

    rc = project_cmd.cmd_list(_ns(registry=reg, run=FakeRun(), client=tg, kanban=kb, json=True))
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data == [{
        "name": "tau", "repo": repo, "board": "unknown",
        "topic": "unknown", "health": "ok",
    }]


# --------------------------------------------------------------------------- #
# project remove — registry entry only, NEVER the repo or the topic
# --------------------------------------------------------------------------- #

def test_remove_requires_apply(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta2")
    registry.add_project("zeta2", repo=repo, board="zeta2", topic=99, path=reg)
    (tmp_path / "zeta2").mkdir()
    run = FakeRun()

    rc = project_cmd.cmd_remove(_ns(name="zeta2", registry=reg, run=run, apply=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "does NOT delete the git repo" in out
    assert "Telegram is removed" in out
    assert "pass --apply" in out
    assert _assert_has(reg, "zeta2")  # still there

    # FakeRun tracks subprocesses; no git/gh/remove command was called at all.
    assert run.calls == []


def test_remove_with_apply_removes_entry_but_touches_no_repo_topic(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "eta")
    (tmp_path / "eta").mkdir()
    tg = FakeTG({50: "eta"})
    registry.add_project("eta", repo=repo, board="eta", topic=50, path=reg)

    rc = project_cmd.cmd_remove(_ns(name="eta", registry=reg, run=FakeRun(), apply=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "removed registry entry" in out
    # registry entry gone
    with pytest.raises(registry.ProjectNotFoundError):
        registry.get_project("eta", path=reg)
    # repo dir still exists, topic state untouched
    assert (tmp_path / "eta").exists()
    assert tg.state.get(50) == "eta"


# --------------------------------------------------------------------------- #
# project repair — same as re-running `new`, fills only what is missing
# --------------------------------------------------------------------------- #

def test_repair_requires_apply(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "iota")
    registry.add_project("iota", repo=repo, path=reg)

    rc = project_cmd.cmd_repair(_ns(name="iota", registry=reg, run=FakeRun(), apply=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "pass --apply" in out
    assert not (tmp_path / "iota").exists()  # nothing created
    assert registry.load_registry(reg)[0].board is None


def test_repair_fills_only_missing_pieces(tmp_path, capsys):
    """A project with repo+roadmap but no board: repair adds only the board
    (the topic step is removed with the Telegram surface)."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "kappa")
    (tmp_path / "kappa").mkdir()
    (tmp_path / "kappa" / "ROADMAP.md").write_text("## Now\n- [ ] x\n", encoding="utf-8")
    registry.add_project("kappa", repo=repo, roadmap="ROADMAP.md", path=reg)

    run = FakeRun(is_repo=True, committed=True)
    tg = FakeTG()
    kb = FakeKanban(boards={"kappa"})
    rc = project_cmd.cmd_repair(_ns(
        name="kappa", registry=reg, run=run, client=tg, kanban=kb,
        session_db=_db_session("kappa"), apply=True,
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert "repaired" in out

    p = _assert_has(reg, "kappa")
    assert p.board == "kappa"
    assert p.topic is None     # topic field unset (Telegram surface removed)
    assert p.topic_name is None
    # roadmap file untouched by repair (existed already)
    assert "## Now" in (tmp_path / "kappa" / "ROADMAP.md").read_text()

    # The pre-existing repo was NOT re-inited (run started as a valid repo).
    assert run.is_repo is True


def test_repair_requires_existing_project(tmp_path, capsys):
    reg = _reg(tmp_path)
    rc = project_cmd.cmd_repair(_ns(name="missing", registry=reg, run=FakeRun(), apply=True))
    err = capsys.readouterr().err
    assert rc == 2
    assert "no project named 'missing'" in err


# --------------------------------------------------------------------------- #
# GitHub remote — optional part of step 1
# --------------------------------------------------------------------------- #

def test_new_with_github_creates_remote(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "ghproj")
    run = FakeRun()  # gh succeeds
    rc = project_cmd.cmd_new(_ns(
        name="ghproj", repo=repo, registry=reg, run=run, client=FakeTG(),
        kanban=FakeKanban(), github=True, private=True,
        session_db=_db_session("ghproj"), apply=True,
    ))
    capsys.readouterr()
    assert rc == 0
    gh_calls = [c for c in run.calls if c[0] == "gh"]
    assert gh_calls and "--private" in gh_calls[0]
    assert "--push" in gh_calls[0]


def _gh_runner(*, committed):
    """Record calls; answer the HEAD probe and one successful `gh repo create`."""
    calls = []

    def run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            return subprocess.CompletedProcess(
                cmd, 0 if committed else 128,
                "abc1234" if committed else "", "")
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, "created repository", "")
        raise AssertionError(f"unexpected command: {cmd!r}")

    return run, calls


def _visibility_flags(gh_call):
    return [a for a in gh_call if a in ("--public", "--private")]


def test_ensure_github_passes_exactly_one_visibility_flag():
    """Non-interactive `gh repo create` requires an explicit visibility."""
    run, calls = _gh_runner(committed=True)
    assert project_lifecycle.ensure_github("/repo/x", _run=run) == "created"
    gh_call = [c for c in calls if c[0] == "gh"][0]
    assert _visibility_flags(gh_call) == ["--public"]
    assert "--push" in gh_call


def test_ensure_github_private_passes_only_private():
    run, calls = _gh_runner(committed=True)
    assert project_lifecycle.ensure_github(
        "/repo/x", _run=run, private=True) == "created"
    gh_call = [c for c in calls if c[0] == "gh"][0]
    assert _visibility_flags(gh_call) == ["--private"]


def test_ensure_github_on_unborn_head_skips_push():
    """An empty repo has no commit to push: create the remote, do not push."""
    run, calls = _gh_runner(committed=False)
    status = project_lifecycle.ensure_github("/repo/x", _run=run)
    assert status == "created, nothing to push"
    gh_call = [c for c in calls if c[0] == "gh"][0]
    assert "--push" not in gh_call
    assert _visibility_flags(gh_call) == ["--public"]


def test_ensure_github_is_idempotent_when_remote_exists():
    """gh reporting the remote already exists reads as `exists`, not a failure."""

    class AlreadyExists:
        def __call__(self, cmd, cwd):
            return subprocess.CompletedProcess(
                cmd, 1, "", "ERROR: Repository creation failed. A repository named 'x' already exists"
            )

    assert project_lifecycle.ensure_github("/repo/x", _run=AlreadyExists()) == "exists"


def test_ensure_github_failure_raises():
    """A gh failure that is NOT 'already exists' surfaces as a LifecycleError."""

    class OtherFailure:
        def __call__(self, cmd, cwd):
            return subprocess.CompletedProcess(cmd, 1, "", "gh not authenticated")

    with pytest.raises(project_lifecycle.LifecycleError):
        project_lifecycle.ensure_github("/repo/x", _run=OtherFailure())


# --------------------------------------------------------------------------- #
# CLI auto-discovery — `project` is picked up by cli.py without editing it
# --------------------------------------------------------------------------- #

def test_project_is_auto_discovered_by_cli():
    from flightdeck.cli import build_parser
    args = build_parser().parse_args(["project", "list"])
    assert args.command == "project"
    assert args.project_cmd == "list"


# --------------------------------------------------------------------------- #
# project pull — safe fetch + fast-forward-only pull
# --------------------------------------------------------------------------- #

class FakePullPush:
    """A deterministic runner simulating a git repo for pull/push.

    Knobs (all via kwargs): is_repo (True), default (\"main\"),
    branch (\"main\") — currently checked out, dirty (0) uncommitted change
    count, fetch_ok (True), pull_rc (0) exit of ``git pull --ff-only``,
    pull_moved (True) whether pull advances HEAD, revlist_count (2) the
    number returned by any ``git rev-list --count``, upstream
    (\"origin/main\"), has_upstream (True), push_rc (0) exit of ``git push``.

    Tracks ``mutations``: the list of mutating commands actually executed
    (``git pull`` / ``git push``), so tests assert the repo was NOT touched.
    """

    def __init__(self, **kw):
        self.is_repo = kw.get("is_repo", True)
        self.default = kw.get("default", "main")
        self.branch = kw.get("branch", "main")
        self.dirty = kw.get("dirty", 0)
        self.fetch_ok = kw.get("fetch_ok", True)
        self.pull_rc = kw.get("pull_rc", 0)
        self.pull_moved = kw.get("pull_moved", True)
        self.revlist_count = kw.get("revlist_count", 2)
        self.upstream = kw.get("upstream", "origin/main")
        self.has_upstream = kw.get("has_upstream", True)
        self.push_rc = kw.get("push_rc", 0)
        self.head = kw.get("head", "h_base")
        self.mutations: list[list[str]] = []

    def _proc(self, cmd, rc, stdout="", stderr=""):
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    def __call__(self, cmd, repo):
        sub = cmd[1]
        if sub == "rev-parse":
            if "--is-inside-work-tree" in cmd:
                return self._proc(cmd, 0 if self.is_repo else 128,
                                  "true" if self.is_repo else "")
            if "--abbrev-ref" in cmd:
                # git rev-parse --abbrev-ref <branch>@{upstream}
                if len(cmd) > 3 and cmd[3].endswith("@{upstream}"):
                    if not self.has_upstream:
                        return self._proc(cmd, 128, "",
                                          "fatal: no upstream configured for branch")
                    return self._proc(cmd, 0, self.upstream)
                # git rev-parse --abbrev-ref HEAD
                return self._proc(cmd, 0, self.branch)
            # git rev-parse HEAD
            return self._proc(cmd, 0, self.head)
        if sub == "symbolic-ref":
            # git symbolic-ref refs/remotes/origin/HEAD
            if not self.default:
                return self._proc(cmd, 1, "")
            return self._proc(cmd, 0, f"refs/remotes/origin/{self.default}")
        if sub == "status":
            return self._proc(cmd, 0, "\n".join([" M x.py"] * self.dirty))
        if sub == "fetch":
            if not self.fetch_ok:
                return self._proc(cmd, 128, "", "couldn't connect to host")
            self.head = "h_fetched"
            return self._proc(cmd, 0, "")
        if sub == "pull":
            self.mutations.append(list(cmd))
            if self.pull_rc != 0:
                return self._proc(cmd, self.pull_rc, "",
                                  "Not possible to fast-forward, aborting")
            if self.pull_moved:
                self.head = "h_pulled"
            return self._proc(cmd, 0, "Updating ...")
        if sub == "rev-list":
            # git rev-list --count <a>..<b>
            return self._proc(cmd, 0, str(self.revlist_count))
        if sub == "push":
            self.mutations.append(list(cmd))
            return self._proc(cmd, self.push_rc, "",
                              "" if self.push_rc == 0 else "rejected!")
        raise AssertionError(f"FakePullPush does not know this command: {cmd!r}")


def test_pull_clean_fast_forward_succeeds(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", default="main", pull_moved=True, revlist_count=4)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_pull(_ns(registry=reg, run=fake))
    out = capsys.readouterr().out
    assert rc == 0
    assert "pulled 4 commit(s)" in out
    # The pull actually ran (--ff-only, no --force anywhere).
    assert any(c[1] == "pull" for c in fake.mutations)
    for c in fake.mutations:
        assert "--force" not in c and "-f" not in c


def test_pull_unknown_project_errors(tmp_path, capsys):
    reg = _reg(tmp_path)
    rc = project_cmd.cmd_pull(_ns(name="missing", registry=reg, run=FakePullPush()))
    err = capsys.readouterr().err
    assert rc == 2
    assert "no project named 'missing'" in err


def test_pull_dirty_tree_is_skipped_not_touched(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", default="main", dirty=2)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_pull(_ns(registry=reg, run=fake))
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIPPED" in out
    assert "2 uncommitted change(s), not touching" in out
    assert fake.mutations == []  # never reached an actual pull


def test_pull_non_default_branch_is_skipped_not_switched(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="feature/x", default="main")
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_pull(_ns(registry=reg, run=fake))
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIPPED" in out
    assert "on branch feature/x, not main, leaving untouched" in out
    assert fake.mutations == []  # no pull, no checkout/switch


def test_pull_diverged_history_is_skipped_not_merged(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", default="main", pull_rc=1)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_pull(_ns(registry=reg, run=fake))
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIPPED" in out
    assert "diverged history" in out
    assert "resolve by hand" in out
    # A diverged pull must never fall back to an auto-merge.
    assert not any(c[1] == "merge" for c in fake.mutations)


def test_pull_all_projects_in_sequence_and_json(tmp_path, capsys):
    import json

    reg = _reg(tmp_path)
    r1 = str(tmp_path / "alpha")
    r2 = str(tmp_path / "beta")
    registry.add_project("alpha", repo=r1, path=reg)
    registry.add_project("beta", repo=r2, path=reg)

    fake_a = FakePullPush(branch="main", default="main", pull_moved=True, revlist_count=3)
    fake_b = FakePullPush(branch="feature/y", default="main")

    class MultiRunner:
        def __call__(self, cmd, repo):
            return (fake_a if repo == r1 else fake_b)(cmd, repo)

    rc = project_cmd.cmd_pull(_ns(registry=reg, run=MultiRunner(), json=True))
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data == [
        {"name": "alpha", "repo": r1, "status": "pulled", "detail": "pulled 3 commit(s)", "n": 3},
        {"name": "beta", "repo": r2, "status": "skipped",
         "detail": "on branch feature/y, not main, leaving untouched", "n": 0},
    ]


# --------------------------------------------------------------------------- #
# project push — gated behind --apply, never --force
# --------------------------------------------------------------------------- #

def test_push_without_apply_only_reports_what_would_push(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", upstream="origin/main",
                        has_upstream=True, revlist_count=5)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_push(_ns(registry=reg, run=fake, apply=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "would push 5 commit(s) to origin/main" in out
    assert "(--apply not given: nothing was pushed)" in out
    assert fake.mutations == []  # dry-run did NOT actually push


def test_push_apply_pushes_current_branch(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="feature/x", upstream="origin/feature/x",
                        has_upstream=True, revlist_count=2, push_rc=0)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_push(_ns(registry=reg, run=fake, apply=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "pushed 2 commit(s) to origin/feature/x" in out
    # Only a plain `git push` — never a force push, and only the current branch.
    assert fake.mutations == [["git", "push"]]


def test_push_never_force_pushes_on_rejection(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", upstream="origin/main", has_upstream=True,
                        revlist_count=3, push_rc=1)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_push(_ns(registry=reg, run=fake, apply=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIPPED" in out
    assert "push rejected (remote has diverged), resolve by hand" in out
    # The failed push must never be retried with --force.
    assert fake.mutations == [["git", "push"]]


def test_push_with_no_upstream_reports_clearly(tmp_path, capsys):
    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="feature/x", upstream="origin/feature/x",
                        has_upstream=False)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_push(_ns(registry=reg, run=fake, apply=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIPPED" in out
    assert f"no upstream tracking branch for feature/x" in out
    assert fake.mutations == []  # no upstream -> nothing attempted


def test_push_dry_run_json(tmp_path, capsys):
    import json

    reg = _reg(tmp_path)
    repo = str(tmp_path / "zeta")
    fake = FakePullPush(branch="main", upstream="origin/main",
                        has_upstream=True, revlist_count=4)
    registry.add_project("zeta", repo=repo, path=reg)

    rc = project_cmd.cmd_push(_ns(registry=reg, run=fake, apply=False, json=True))
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data == [{
        "name": "zeta", "repo": repo, "branch": "main",
        "upstream": "origin/main", "ahead": 4, "status": "would_push",
        "detail": "4 commit(s) ahead of origin/main (pass --apply to push)",
    }]
    assert fake.mutations == []


# --------------------------------------------------------------------------- #
# project chat — interactive hermes on the project's orchestrator
# --------------------------------------------------------------------------- #

class CaptureExec:
    """Injected exec seam: records the exec call instead of replacing the
    process. Mirrors ``os.execvp``'s ``(file, argv)`` contract exactly so the
    production path (which does call ``os.execvp``) is what the tests assert on.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, file, argv):
        self.calls.append((file, list(argv)))
        return 0  # os.execvp never returns; this is only for the seam


def test_chat_explicit_name_resolves_orchestrator_argv(tmp_path, capsys):
    """`chat hscc` resolves the SAME {profile, session} the REST handler uses
    and execs hermes interactively (no -Q/-q), passing trailing args through."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "hscc")
    registry.add_project("hscc", repo=repo, board="hscc", path=reg)
    # session not yet titled -> resolve_orchestrator falls back to the name
    sdb = _db_session("hscc")
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam,
               name="hscc", extra=["--", "--resume", "abc"])

    rc = project_cmd.cmd_chat(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert seam.calls, "exec seam must have been invoked"
    file, argv = seam.calls[0]
    assert file == "hermes"
    assert argv == ["hermes", "-p", "hscc-orch", "chat", "--continue", "hscc",
                    "--", "--resume", "abc"]
    # INTERACTIVE — never -Q/-q, never capture; the banner names the identity.
    assert "-Q" not in argv and "-q" not in argv
    assert "project hscc -> profile hscc-orch, session 'hscc'" in out
    assert "(permanent, shared with the app)" in out


def test_chat_detect_project_from_cwd(tmp_path, capsys):
    """`chat` with no name detects the project from cwd, like pull/push do."""
    reg = _reg(tmp_path)
    repo = str(tmp_path / "flightdeck")
    registry.add_project("flightdeck", repo=repo, board="flightdeck", path=reg)
    sdb = _db_session("flightdeck")
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam,
               cwd=str(tmp_path / "flightdeck" / "core"), extra=None)

    rc = project_cmd.cmd_chat(args)
    out = capsys.readouterr().out

    assert rc == 0
    file, argv = seam.calls[0]
    assert file == "hermes"
    assert argv == ["hermes", "-p", "flightdeck-orch", "chat", "--continue",
                    "flightdeck"]
    assert "using project 'flightdeck' (detected from cwd)" in out
    assert "project flightdeck -> profile flightdeck-orch" in out


def test_chat_unknown_name_fails_loudly_and_lists_valid(tmp_path, capsys):
    """An unknown project must never silently fall back to a default/general
    orchestrator — fail non-zero and print the valid names."""
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    registry.add_project("flightdeck", repo=str(tmp_path / "flightdeck"),
                         board="flightdeck", path=reg)
    sdb = _db_session("nope")
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam, name="nope")

    rc = project_cmd.cmd_chat(args)
    err = capsys.readouterr().err

    assert rc != 0
    assert seam.calls == []  # never exec'd an orchestrator for an unknown name
    assert "unknown project" in err
    assert "hscc" in err and "flightdeck" in err  # lists the valid names


def test_chat_no_name_no_cwd_falls_through(tmp_path, capsys):
    """`chat` with no name and no cwd match -> non-zero + valid names; no
    fallback to a default project or the general orchestrator."""
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    sdb = _db_session("hscc")
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam, name=None,
               cwd=str(tmp_path / "outside"))

    rc = project_cmd.cmd_chat(args)
    err = capsys.readouterr().err

    assert rc != 0
    assert seam.calls == []
    assert "no project given" in err
    assert "hscc" in err  # lists the valid names


def test_chat_creates_session_on_first_use(tmp_path, capsys):
    """A brand-new project has no titled session yet; chat creates it
    idempotently (like _ensure_session_exists) so `--continue <session>`
    resolves instead of failing with 'No session found'."""
    reg = _reg(tmp_path)
    registry.add_project("brandnew", repo=str(tmp_path / "brandnew"),
                         board="brandnew", path=reg)
    sdb = _db_session("brandnew")  # fresh db: no titled sessions yet
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam, name="brandnew")

    rc = project_cmd.cmd_chat(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert sdb.db.resolve_session_by_title("brandnew"), \
        "session must be created so the exec'd hermes can --continue it"
    assert "created session 'brandnew'" in out
    file, argv = seam.calls[0]
    assert argv == ["hermes", "-p", "brandnew-orch", "chat", "--continue",
                    "brandnew"]


def test_chat_session_already_exists_is_idempotent(tmp_path, capsys):
    """Already-titled session -> no re-create, no 'created' banner; the argv
    still targets the permanent session."""
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    sdb = _db_session("hscc")
    sdb.db.set_session_title("pre-existing-id", "hscc")  # already present
    seam = CaptureExec()
    args = _ns(registry=reg, session_db=sdb, exec_seam=seam, name="hscc")

    rc = project_cmd.cmd_chat(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert "created session" not in out
    assert "permanent, shared with the app" in out
    file, argv = seam.calls[0]
    assert argv == ["hermes", "-p", "hscc-orch", "chat", "--continue", "hscc"]


# --------------------------------------------------------------------------- #
# project chat on an interpreter that cannot host the Hermes runtime
# --------------------------------------------------------------------------- #
# `list_project_sessions` has ALREADY answered by the time `cmd_chat` reaches
# `ensure_session`: an environment fault is reported as `runtime_error`, never
# as a traceback and never as empty history (t_5fe098f9 folded the two provider
# opens). `cmd_chat` holds that verdict one call BEFORE the site that still
# deliberately raises it — `project_lifecycle.ensure_session` re-raises
# `HermesRuntimeUnavailable` when no interpreter can host the runtime
# (project_lifecycle.py:963-968, "an environment fault, never a step-shaped
# lie"). That type subclasses RuntimeError, NOT LifecycleError, so the
# `except project_lifecycle.LifecycleError` wrapped around the ensure cannot
# catch it, and the operator got a traceback where `project sessions` prints an
# honest line. Hence the short-circuit below: it runs on the verdict already in
# hand, never after the raise. The ensure side is deliberately LEFT UN-SEAMED
# (`session_db` stays None) — a posture that seams it hides the whole class.
# (t_4ac8c669)

class _BoomOpener:
    """The un-seamed real opener, reporting an environment fault.

    Raises exactly what `project_lifecycle._open_profile_session_db` raises when
    this interpreter cannot import the Hermes runtime and no delegate resolves —
    the CI text of t_cc2f23ea's case (b). The OPENER is patched, never the
    interpreter: the verdict must not be machine-state and the leg must never
    spawn one (`scripts/hermetic_spawn_guard.py`, t_d9f2af76). Records the
    profile it was asked for so a case can NAME the fault site.
    """

    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def __call__(self, profile, read_only=False, create_db=False):
        self.calls.append(profile)
        raise self.exc


def _unusable_hermes_runtime(monkeypatch, tmp_path):
    """Make BOTH Hermes-runtime sites fault, hermetically, and seal the case.

      * ``HOME`` -> ``tmp_path``: no read in the path (binding store included)
        can answer from the operator's tree — the t_cc2f23ea seal.
      * ``session_discovery._open_profile_sdb_ro`` -> raises, so discovery
        folds the fault into ``runtime_error`` exactly as production does.
      * ``project_lifecycle._in_process_runtime`` -> ``(None, None, reason)``
        and ``resolve_hermes_python`` -> None, so ``ensure_session`` takes its
        REAL delegation branch and the real ``_remote_runtime_op`` raises the
        real ``HermesRuntimeUnavailable``. Nothing is spawned, nothing guessed.

    Returns ``(boom, ensure_calls)``. ``ensure_calls`` records whether the
    ensure path was ENTERED at all — that is what pins a short-circuit (its
    side effect: the work it skips) rather than only its exit code.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    boom = _BoomOpener(project_lifecycle.HermesRuntimeUnavailable(
        "cannot import the Hermes runtime (hermes_cli/persistence)"))
    monkeypatch.setattr(session_discovery, "_open_profile_sdb_ro", boom,
                        raising=False)
    ensure_calls = []

    def _no_in_process_runtime():
        ensure_calls.append("ensure")
        return (None, None,
                "ModuleNotFoundError: No module named 'hermes_cli'")

    monkeypatch.setattr(project_lifecycle, "_in_process_runtime",
                        _no_in_process_runtime)
    monkeypatch.setattr(project_lifecycle, "resolve_hermes_python",
                        lambda: None)
    return boom, ensure_calls


def test_chat_runtime_unreadable_exits_three_before_ensuring(tmp_path, capsys,
                                                             monkeypatch):
    """`project chat` on an unusable runtime: honest line + exit 3, no traceback.

    The card's repro, on the posture the sibling cases forbid: `session_db` is
    LEFT None so the ensure reaches the runtime. Before the fix `cmd_chat`
    reached `ensure_session` after discovery had already said `runtime_error`
    and `HermesRuntimeUnavailable` escaped the command as a traceback.
    """
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    boom, ensure_calls = _unusable_hermes_runtime(monkeypatch, tmp_path)
    seam = CaptureExec()
    args = _ns(registry=reg, exec_seam=seam, name="hscc")  # session_db: None

    rc = project_cmd.cmd_chat(args)      # must RETURN, not raise
    err = capsys.readouterr().err

    assert rc == 3, f"an env fault exits 3 like sessions/digest, got {rc}"
    assert "cannot read session history" in err
    assert "cannot import the Hermes runtime" in err, "name the runtime at fault"
    assert "retry under the Hermes venv" in err, "say what to do about it"
    assert "project chat hscc" in err, \
        "the retry hint must name THIS project (plain stderr print, never wrapped)"
    assert boom.calls == ["hscc-orch"], "discovery is the site that saw the fault"
    assert ensure_calls == [], \
        "the short-circuit must run BEFORE ensure_session, not after it raises"
    assert seam.calls == [], "never exec hermes on an unreadable runtime"


def test_chat_resume_runtime_unreadable_is_not_reported_as_a_bad_id(
        tmp_path, capsys, monkeypatch):
    """`--resume <id>` under an unusable runtime: exit 3, not "your id is wrong".

    `_cmd_chat_resume` had the same shape one branch earlier: it renders an
    UNREADABLE history as "no session '<id>' belongs to project" + exit 2,
    which dresses a could-not-look as a data fact about the operator's id. The
    honest verdict is the environment fault.
    """
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    boom, _ensure_calls = _unusable_hermes_runtime(monkeypatch, tmp_path)
    seam = CaptureExec()
    args = _ns(registry=reg, exec_seam=seam, name="hscc",
               resume_id="20260921_abc")

    rc = project_cmd.cmd_chat(args)
    err = capsys.readouterr().err

    assert rc == 3
    assert "cannot read session history" in err
    assert "belongs to project" not in err, \
        "could-not-look must never render as 'that id is a typo'"
    assert boom.calls == ["hscc-orch"]
    assert seam.calls == []


# --------------------------------------------------------------------------- #
# No-ANSI regression — converted commands must degrade to plain on a non-tty
# --------------------------------------------------------------------------- #
# The RICH CLI card mandated a NO-ANSI regression per converted command: with
# stdout captured as a NON-tty (piped), the themed Console must emit NO escape
# (\x1b[) bytes — the daemon / scripts / iOS console parse this output, and a
# single escaped byte in a pipe breaks a watcher. It also pins that the --json
# path stays byte-identical (the exact canonical dumps, never themed).

def _no_ansi(fn):
    """Run ``fn()`` with stdout redirected to a non-tty StringIO (a pipe) and
    assert the captured output contains no ANSI escape sequence."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        fn()
    out = buf.getvalue()
    assert "\x1b[" not in out, f"ANSI escape found in piped output: {out!r}"
    assert "\x1b" not in out, f"ANSI escape found in piped output: {out!r}"
    return out


def _no_ansi_json(fn, expected):
    """Run a --json command as a pipe and assert it is byte-identical to the
    canonical ``json.dumps(expected)`` (plus trailing newline) with NO ANSI."""
    out = _no_ansi(fn)
    assert out == json.dumps(expected) + "\n", \
        f"--json output not byte-identical to canonical dumps: {out!r}"


class TestNoAnsiProject:
    """Every `project` subcommand's human + --json view degrades to plain text
    on a non-tty stdout, and the --json path is byte-identical to its canonical
    dumps (the machine contract the daemon/scripts parse)."""

    def test_new_dry_run_plan(self, tmp_path):
        reg = _reg(tmp_path)
        _no_ansi(lambda: project_cmd.cmd_new(_ns(
            name="zeta", repo=str(tmp_path / "zeta"), registry=reg,
            run=FakeRun(), client=FakeTG(), kanban=FakeKanban(),
            dry_run=True, apply=False)))

    def test_new_apply_result(self, tmp_path):
        reg = _reg(tmp_path)
        repo = str(tmp_path / "zeta")
        sdb = _db_session("zeta")
        _no_ansi(lambda: project_cmd.cmd_new(_ns(
            name="zeta", repo=repo, registry=reg, run=FakeRun(),
            client=FakeTG(), kanban=FakeKanban(), session_db=sdb,
            apply=True)))

    def test_list_human(self, tmp_path):
        reg = _reg(tmp_path)
        repo = str(tmp_path / "sigma")
        (tmp_path / "sigma").mkdir()
        kb = FakeKanban(boards={"sigma"})
        registry.add_project("sigma", repo=repo, board="sigma", topic=140,
                             path=reg)
        out = _no_ansi(lambda: project_cmd.cmd_list(
            _ns(registry=reg, run=FakeRun(), kanban=kb)))
        # the table must not have lost its leading column (rich width collapse)
        assert "sigma" in out

    def test_list_json_stays_byte_identical(self, tmp_path):
        import json
        reg = _reg(tmp_path)
        repo = str(tmp_path / "tau")
        (tmp_path / "tau").mkdir()
        kb = FakeKanban()
        tg = FakeTG()
        registry.add_project("tau", repo=repo, path=reg)
        expected = [{
            "name": "tau", "repo": repo, "board": "unknown",
            "topic": "unknown", "health": "ok",
        }]
        _no_ansi_json(
            lambda: project_cmd.cmd_list(_ns(
                registry=reg, run=FakeRun(), client=tg, kanban=kb, json=True)),
            expected)

    def test_remove_plan(self, tmp_path):
        reg = _reg(tmp_path)
        registry.add_project("zeta", repo=str(tmp_path / "zeta"), path=reg)
        _no_ansi(lambda: project_cmd.cmd_remove(
            _ns(registry=reg, name="zeta", apply=False)))

    def test_remove_apply(self, tmp_path):
        reg = _reg(tmp_path)
        registry.add_project("zeta", repo=str(tmp_path / "zeta"), path=reg)
        _no_ansi(lambda: project_cmd.cmd_remove(
            _ns(registry=reg, name="zeta", apply=True)))

    def test_repair_plan(self, tmp_path):
        reg = _reg(tmp_path)
        registry.add_project("zeta", repo=str(tmp_path / "zeta"), path=reg)
        _no_ansi(lambda: project_cmd.cmd_repair(
            _ns(registry=reg, name="zeta", apply=False)))

    def test_repair_apply(self, tmp_path):
        reg = _reg(tmp_path)
        repo = str(tmp_path / "zeta")
        registry.add_project("zeta", repo=repo, path=reg)
        sdb = _db_session("zeta")
        _no_ansi(lambda: project_cmd.cmd_repair(_ns(
            registry=reg, name="zeta", repo=repo, run=FakeRun(),
            client=FakeTG(), kanban=FakeKanban(), session_db=sdb,
            apply=True)))

    def test_pull_human(self, tmp_path):
        reg = _reg(tmp_path)
        repo = str(tmp_path / "zeta")
        fake = FakePullPush(branch="main", default="main", pull_moved=True,
                            revlist_count=4)
        registry.add_project("zeta", repo=repo, path=reg)
        out = _no_ansi(lambda: project_cmd.cmd_pull(
            _ns(registry=reg, run=fake)))
        assert "pulled 4 commit(s)" in out

    def test_pull_json_stays_byte_identical(self, tmp_path):
        import json
        reg = _reg(tmp_path)
        repo = str(tmp_path / "alpha")
        r2 = str(tmp_path / "beta")
        registry.add_project("alpha", repo=repo, path=reg)
        registry.add_project("beta", repo=r2, path=reg)
        fa = FakePullPush(branch="main", default="main", pull_moved=True,
                          revlist_count=3)
        fb = FakePullPush(branch="feature/y", default="main")

        class MultiRunner:
            def __call__(self, cmd, repo):
                return (fa if repo == repo0 else fb)(cmd, repo)

        # capture repo0 to avoid a closure bug in the lambda above
        repo0 = repo
        expected = [
            {"name": "alpha", "repo": repo0, "status": "pulled",
             "detail": "pulled 3 commit(s)", "n": 3},
            {"name": "beta", "repo": r2, "status": "skipped",
             "detail": "on branch feature/y, not main, leaving untouched", "n": 0},
        ]
        _no_ansi_json(
            lambda: project_cmd.cmd_pull(_ns(
                registry=reg, run=MultiRunner(), json=True)),
            expected)

    def test_push_dry_run_human(self, tmp_path):
        reg = _reg(tmp_path)
        repo = str(tmp_path / "zeta")
        fake = FakePullPush(branch="main", upstream="origin/main",
                            has_upstream=True, revlist_count=5)
        registry.add_project("zeta", repo=repo, path=reg)
        out = _no_ansi(lambda: project_cmd.cmd_push(
            _ns(registry=reg, run=fake, apply=False)))
        assert "would push 5 commit(s) to origin/main" in out

    def test_push_json_stays_byte_identical(self, tmp_path):
        import json
        reg = _reg(tmp_path)
        repo = str(tmp_path / "zeta")
        fake = FakePullPush(branch="main", upstream="origin/main",
                            has_upstream=True, revlist_count=4)
        registry.add_project("zeta", repo=repo, path=reg)
        expected = [{
            "name": "zeta", "repo": repo, "branch": "main",
            "upstream": "origin/main", "ahead": 4, "status": "would_push",
            "detail": "4 commit(s) ahead of origin/main (pass --apply to push)",
        }]
        _no_ansi_json(
            lambda: project_cmd.cmd_push(_ns(
                registry=reg, run=fake, apply=False, json=True)),
            expected)

    def test_chat_banner(self, tmp_path):
        reg = _reg(tmp_path)
        registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                             path=reg)
        seam = CaptureExec()
        # `session_db` is NOT decoration: with it None, cmd_chat opens the REAL
        # hscc-orch state.db through Hermes' own SessionDB, and on an interpreter
        # that cannot host the runtime (CI's thin venv has no hermes_cli and no
        # resolvable $HOME/.hermes/hermes-agent/venv) that raises
        # HermesRuntimeUnavailable out of cmd_chat — the banner never prints and
        # the case reddens on an interpreter fact instead of an ANSI one (the CI
        # red on t_cc2f23ea). It is also the only way this case stops opening the
        # operator's live profile tree, which this file's module docstring
        # forbids outright. Note the half-seam posture is what made it look
        # irreproducible: `_ns` already defaults `default_db` to a fake, and
        # session_discovery skips its runtime probe when ANY seam is injected —
        # so the probe never ran and only the un-seamed orchestrator read hit the
        # real runtime. Every sibling chat case here injects both.
        out = _no_ansi(lambda: project_cmd.cmd_chat(
            _ns(registry=reg, exec_seam=seam, name="hscc",
                session_db=_db_session("hscc"))))
        assert "project hscc -> profile hscc-orch" in out


def test_chat_applies_the_pane_subscription_policy(tmp_path, monkeypatch):
    """t_31c8b258: the pane door marks the orchestrator pane-backed before it
    opens, so Hermes' auto-subscribe gate is off for a chat that is about to
    live in tmux. Policy failure is fail-soft: the chat still opens."""
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    calls = []

    def fake_policy(profile, **kw):
        calls.append((profile, kw))
        return {"action": "written", "changed": True}

    monkeypatch.setattr(project_cmd.orch_subscribe,
                        "apply_subscription_policy", fake_policy)
    seam = CaptureExec()
    rc = project_cmd.cmd_chat(
        _ns(registry=reg, session_db=_db_session("hscc"), exec_seam=seam,
            name="hscc"))
    assert rc == 0
    assert calls == [("hscc-orch", {"pane_backed": True})]


def test_chat_resume_applies_the_pane_subscription_policy(tmp_path, monkeypatch):
    reg = _reg(tmp_path)
    registry.add_project("hscc", repo=str(tmp_path / "hscc"), board="hscc",
                         path=reg)
    resolved = {"profile": "hscc-orch", "session": "hscc", "board": "hscc",
                "project": "hscc", "repo": str(tmp_path / "hscc")}
    calls = []
    monkeypatch.setattr(project_cmd, "_resume_argv",
                        lambda rid, discovery: ("hscc-orch", ["hermes"]))
    monkeypatch.setattr(project_cmd.tmux_chat, "launch_interactive_chat",
                        lambda *a, **k: 0)
    monkeypatch.setattr(project_cmd.orch_subscribe,
                        "apply_subscription_policy",
                        lambda profile, **kw: calls.append((profile, kw)) or {})
    rc = project_cmd._cmd_chat_resume(
        "hscc", "sess-1",
        _ns(registry=reg, session_db=_db_session("hscc"),
            exec_seam=CaptureExec()),
        resolved)
    assert rc == 0
    assert calls == [("hscc-orch", {"pane_backed": True})]

