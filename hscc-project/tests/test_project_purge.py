"""Tests for `project remove --purge` (W2-5, t_cfd0d762).

The gap this closes: plain `remove --apply` deletes only the registry entry,
so the W2 e2e found the board, the `<name>-orch` profile, the waker `orch_map`
entry and the merge-queue entry all surviving — an orphan board that stays
wakeable. The purge must retire them, in order, registry LAST.

Everything external stays stubbed the way test_project.py stubs it:
`FakeRun` for the `hermes profile` subprocesses + git, an in-repo kanban
double for hermes' board verbs, and the two daemon seams
(`_drop_waker_entry` / `_drop_queue_entry`) monkeypatched — the hscc-project
leg does not import `hscc_daemon`, which is exactly why those two steps go
through a lazy peer import at runtime.
"""

import subprocess

import pytest

from flightdeck.commands import project as project_cmd
from flightdeck.core import project_lifecycle, registry

from test_project import FakeRun, _ns


class FakeKB:
    """hermes_cli.kanban_db's board slice: exists / create / remove(archive)."""

    def __init__(self, boards=()):
        self.boards = set(boards)
        self.removed = []

    def board_exists(self, slug):
        return slug in self.boards

    def create_board(self, slug):
        self.boards.add(slug)
        return {"slug": slug}

    def remove_board(self, slug, *, archive=True):
        self.boards.discard(slug)
        self.removed.append(slug)
        return {"slug": slug, "action": "archived" if archive else "deleted",
                "new_path": f"boards/_archived/{slug}-1"}


class RecordingKB(FakeKB):
    """FakeKB + a record of every remove_board call (verb AND kwargs), so a
    test can prove hermes' archive default is what we ask for."""

    def __init__(self, boards=()):
        super().__init__(boards)
        self.calls = []

    def remove_board(self, slug, *, archive=True):
        self.calls.append((slug, archive))
        return super().remove_board(slug, archive=archive)


def _seed(tmp_path):
    """A registered project with a board, a live orch profile and a repo.

    A plain helper, NOT a pytest fixture: every caller here already takes
    `tmp_path` for itself, and a fixture called directly is a deprecation this
    leg turns into an error.
    """
    reg = str(tmp_path / "registry.json")
    repo = tmp_path / "zeta"
    repo.mkdir()
    registry.add_project("zeta", repo=str(repo), board="zeta", topic=7, path=reg)
    return reg, repo


def _ns_purge(**kw):
    base = dict(name="zeta", apply=True, purge=True, kanban=FakeKB(["zeta"]),
                waker_path=None, queue_path=None)
    base.update(kw)
    return _ns(**base)


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #

def test_purge_without_apply_prints_the_plan_and_writes_nothing(tmp_path, capsys):
    """No --apply is the DESIGN's dry-run posture (every mutating project
    verb behaves this way), not an error."""
    reg, _ = _seed(tmp_path)
    kb = FakeKB(["zeta"])
    rc = project_cmd.cmd_remove(_ns_purge(registry=reg, apply=False, kanban=kb,
                                          run=FakeRun()))
    captured = capsys.readouterr()
    assert rc == 0
    assert "plan printed; nothing performed." in captured.out
    assert kb.removed == []
    assert [p_.name for p_ in registry.load_registry(path=reg)] == ["zeta"]


def test_plain_remove_plan_still_points_at_purge(tmp_path, capsys):
    reg, _ = _seed(tmp_path)
    rc = project_cmd.cmd_remove(_ns(name="zeta", registry=reg, run=FakeRun(),
                                    apply=False, purge=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "REGISTRY ENTRY only" in out
    assert "add --purge" in out


def test_purge_dry_run_enumerates_and_mutates_nothing(tmp_path, capsys):
    reg, _ = _seed(tmp_path)
    kb = FakeKB(["zeta"])
    rc = project_cmd.cmd_remove(_ns_purge(registry=reg, apply=False, kanban=kb,
                                          run=FakeRun(profiles=["zeta-orch"])))
    out = capsys.readouterr().out
    assert rc == 0
    assert "plan printed; nothing performed." in out
    assert kb.removed == []
    # enumerated: board present, orch profile present, registry removed LAST
    assert "present" in out
    assert "removed LAST" in out
    assert [p_.name for p_ in registry.load_registry(path=reg)] == ["zeta"]


def test_purge_dry_run_reports_unknown_not_guessed(tmp_path, capsys):
    """A failed `hermes profile list` reads as `unknown`, never `absent`."""
    reg, _ = _seed(tmp_path)

    class BoomRun(FakeRun):
        def __call__(self, cmd, cwd):
            if cmd[:2] == ["hermes", "profile"]:
                raise OSError("no hermes here")
            return super().__call__(cmd, cwd)

    rc = project_cmd.cmd_remove(_ns_purge(registry=reg, apply=False,
                                          kanban=FakeKB(), run=BoomRun()))
    out = capsys.readouterr().out
    assert rc == 0
    assert "unknown" in out


# --------------------------------------------------------------------------- #
# the guards
# --------------------------------------------------------------------------- #

def test_purge_refuses_dirty_repo_before_touching_anything(tmp_path, capsys):
    reg, repo = _seed(tmp_path)
    kb = FakeKB(["zeta"])

    class DirtyRun(FakeRun):
        """`git status --porcelain` prints one entry — the repo is dirty."""
        def __call__(self, cmd, cwd):
            if cmd[:2] == ["git", "status"]:
                self.calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, " M README.md\n")
            return super().__call__(cmd, cwd)

    run = DirtyRun(is_repo=True, committed=True)
    rc = project_cmd.cmd_remove(_ns_purge(registry=reg, kanban=kb, run=run))
    err = capsys.readouterr().err
    assert rc == 2
    assert "uncommitted changes" in err
    assert kb.removed == []                       # nothing deleted
    assert run.deleted_profiles == []
    assert [p_.name for p_ in registry.load_registry(path=reg)] == ["zeta"]


def test_purge_refuses_the_default_board(tmp_path, capsys):
    reg = str(tmp_path / "registry.json")
    (tmp_path / "shared").mkdir()
    registry.add_project("shared", repo=str(tmp_path / "shared"),
                         board="default", path=reg)
    rc = project_cmd.cmd_remove(_ns_purge(name="shared", registry=reg,
                                          kanban=FakeKB(["default"]),
                                          run=FakeRun()))
    err = capsys.readouterr().err
    assert rc == 2
    assert "'default'" in err


def test_missing_repo_is_not_a_refusal(tmp_path):
    """No repo on disk = nothing to lose; the guard must not block the purge."""
    reg = str(tmp_path / "registry.json")
    registry.add_project("zeta", repo=str(tmp_path / "gone"), board="zeta",
                         path=reg)
    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg,
        _run=FakeRun(), _kanban=FakeKB(["zeta"]),
        waker_path=str(tmp_path / "no-waker.json"),
        queue_path=str(tmp_path / "no-queue.json"))
    assert [s["step"] for s in steps][:1] == ["board"]
    assert all(s["status"] != "failed" for s in steps), steps


# --------------------------------------------------------------------------- #
# the sequence
# --------------------------------------------------------------------------- #

def test_purge_apply_retires_everything_in_order(tmp_path, monkeypatch):
    reg, _ = _seed(tmp_path)
    kb = FakeKB(["zeta"])
    run = FakeRun(profiles=["zeta-orch", "other"])
    seen = []
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: seen.append("waker") or "dropped")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: seen.append("queue") or "nothing")

    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg, _run=run, _kanban=kb)

    assert [s["step"] for s in steps] == [
        "board", "orch profile", "waker map", "queue entry", "registry entry"]
    assert [s["status"] for s in steps] == [
        "archived", "deleted", "dropped", "nothing", "removed"]
    assert kb.removed == ["zeta"]
    assert run.deleted_profiles == ["zeta-orch"]
    assert "other" in run.profiles                 # a sibling profile survives
    # registry went LAST — and is now gone
    with pytest.raises(registry.ProjectNotFoundError):
        registry.get_project("zeta", path=reg)


def test_purge_is_idempotent_a_second_run_reports_gone(tmp_path, monkeypatch):
    reg, _ = _seed(tmp_path)
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    first = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg,
        _run=FakeRun(profiles=["zeta-orch"]), _kanban=FakeKB(["zeta"]))
    assert all(s["status"] != "failed" for s in first), first
    # Re-run against the now-empty world: nothing raises, nothing "fails".
    again = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg,
        _run=FakeRun(), _kanban=FakeKB())
    assert [s["status"] for s in again] == [
        "absent", "absent", "nothing", "nothing", "gone"]


def test_a_failing_step_is_reported_and_blocks_the_registry_step(tmp_path, monkeypatch):
    """The reported-failure contract, and the ordering rule in one case: a
    raising step lands as a `failed` row with its cause, the steps after it
    still run and report, and the registry entry is NOT dropped — a
    half-retired project must stay registered so it stays repairable."""
    reg, _ = _seed(tmp_path)
    boom = AssertionError("board store is read-only")

    class BadKB(FakeKB):
        def remove_board(self, slug, *, archive=True):
            raise boom

    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg, _run=FakeRun(),
        _kanban=BadKB(["zeta"]))
    board = steps[0]
    assert board["step"] == "board" and board["status"] == "failed"
    assert "AssertionError" in board["note"] and "read-only" in board["note"]
    assert [s["step"] for s in steps[1:-1]] == [
        "orch profile", "waker map", "queue entry"]
    reg_step = steps[-1]
    assert reg_step["step"] == "registry entry"
    assert reg_step["status"] == "skipped" and "board" in reg_step["note"]
    assert registry.get_project("zeta", path=reg).name == "zeta"


def test_registry_entry_survives_a_failed_board(tmp_path, monkeypatch):
    """THE crash-safety claim in the card: a mid-way failure leaves a
    still-registered (therefore repairable) project, never an orphan board."""
    reg, _ = _seed(tmp_path)
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "dropped")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "dropped")

    class DeadRun(FakeRun):
        def __call__(self, cmd, cwd):
            if cmd[:3] == ["hermes", "profile", "delete"]:
                return subprocess.CompletedProcess(cmd, 1, "", "hermes: busy")
            return super().__call__(cmd, cwd)

    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg,
        _run=DeadRun(profiles=["zeta-orch"]), _kanban=FakeKB(["zeta"]))
    prof = next(s for s in steps if s["step"] == "orch profile")
    assert prof["status"] == "failed"
    # delete_profile is a bool contract shared with project new's rollback, so
    # the note names the VERB that said no rather than hermes' stderr.
    assert "hermes profile delete zeta-orch --yes" in prof["note"]
    # registry entry STILL there — the operator can fix and re-run
    assert registry.get_project("zeta", path=reg).name == "zeta"


def test_purge_uses_hermes_archive_not_a_delete(tmp_path, monkeypatch):
    """Archive semantics only — the board is never hard-deleted, and hermes'
    own verb is the one called (no rmtree of ours anywhere)."""
    reg, _ = _seed(tmp_path)

    kb = RecordingKB(["zeta"])
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg, _run=FakeRun(), _kanban=kb)
    assert kb.calls == [("zeta", True)]         # hermes' default: archive
    assert steps[0]["status"] == "archived"


def test_a_tombstone_board_is_not_archived_twice(tmp_path, monkeypatch):
    """MEASURED live (throwaway hermes home, real venv python): hermes'
    `remove_board(archive=True)` MOVES the board but LEAVES an `archived`
    tombstone board.json at the slug (hermes #43243, anti-resurrection), so
    `board_exists()` stays TRUE after a purge. A re-run that trusted
    board_exists would archive the tombstone itself into
    ``boards/_archived/`` — junk on every retry. The re-run must read the
    metadata and report `nothing`."""
    reg, _ = _seed(tmp_path)

    class TombstoneKB(RecordingKB):
        def read_board_metadata(self, slug):
            return {"slug": slug, "archived": True}

    kb = TombstoneKB(["zeta"])          # board_exists is True — a tombstone
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg, _run=FakeRun(), _kanban=kb)
    assert kb.calls == []                        # never re-archived
    assert steps[0]["status"] == "nothing"
    assert "tombstone" in steps[0]["note"]
    # and the purge still completed its job
    assert steps[-1]["status"] == "removed"


def test_a_live_board_is_still_archived_next_to_a_metadata_reader(
        tmp_path, monkeypatch):
    """The positive control for the case above: a reader that says NOT
    archived must not suppress the archive."""
    reg, _ = _seed(tmp_path)

    class LiveKB(RecordingKB):
        def read_board_metadata(self, slug):
            return {"slug": slug, "archived": False}

    kb = LiveKB(["zeta"])
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    steps = project_lifecycle.purge_project(
        "zeta", board="zeta", registry_path=reg, _run=FakeRun(), _kanban=kb)
    assert kb.calls == [("zeta", True)]
    assert steps[0]["status"] == "archived"


def test_cli_reports_each_step_and_exits_zero(tmp_path, capsys, monkeypatch):
    reg, _ = _seed(tmp_path)
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: "nothing")
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    rc = project_cmd.cmd_remove(_ns_purge(registry=reg,
                                          run=FakeRun(profiles=["zeta-orch"])))
    out = capsys.readouterr().out
    assert rc == 0
    for label in ("archived", "deleted", "nothing", "removed"):
        assert label in out


def test_cli_exits_one_when_a_step_failed(tmp_path, capsys, monkeypatch):
    reg, _ = _seed(tmp_path)
    monkeypatch.setattr(project_lifecycle, "_drop_waker_entry",
                        lambda board, path: (_ for _ in ()).throw(
                            OSError("waker config unreadable")))
    monkeypatch.setattr(project_lifecycle, "_drop_queue_entry",
                        lambda name, path: "nothing")
    rc = project_cmd.cmd_remove(_ns_purge(registry=reg, run=FakeRun()))
    captured = capsys.readouterr()
    assert rc == 1
    assert "failed" in captured.out
    assert "re-run" in captured.err
