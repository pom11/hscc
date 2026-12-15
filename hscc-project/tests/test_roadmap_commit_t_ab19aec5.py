"""t_ab19aec5 — `project new` used to leave ROADMAP.md untracked, so the
W2-5 purge repo-guard (`project remove --purge` refuses a repo with
uncommitted changes) blocked retiring a brand-new project until a human
committed a file the product itself wrote.

Contract pinned here (option a, narrowly scoped): `ensure_roadmap` commits
ROADMAP.md itself when — and only when — it just created the file AND the
repo has no commits at all (the repo is product-created at that point). A
repo with existing history is the operator's; the seed stays uncommitted
there and the report says so.

The fresh/deferred/failed branches run against a REAL git repo in tmp dirs
(no _run seam), because the bug was a real-git state the old fakes could
never see: FakeRun answers ``git add`` with rc 0 even for a genuinely empty
repo, so the fresh-repo shape was untestable through it.
"""

import subprocess
import sys
from pathlib import Path

from flightdeck.core import project_lifecycle as lifecycle

# Whole-flow fakes are reused from the lifecycle suite (established
# cross-file pattern — sys.path.insert of the tests dir, precedent:
# test_project_runtime_delegation.py).
sys.path.insert(0, str(Path(__file__).parent))
from test_project_lifecycle import (  # noqa: E402
    FakeHermes,
    FakeRunner,
    FakeSessionDB,
    FakeKanban,
    _db_provider,
)


def _git(repo, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True,
        check=check,
    )


def _fresh_repo(tmp_path):
    """A REAL repo exactly as step 1 of `project new` leaves it: git init,
    the add/commit best-effort, nothing committed yet."""
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q")
    # Local identity so the commit is hermetic regardless of the operator's
    # global config (a real fresh repo without one exercises the failed
    # branch, covered separately with a fake).
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    return str(repo)


def test_fresh_product_created_repo_ends_clean(tmp_path):
    """THE regression: after `ensure_roadmap` on a repo with no commits,
    ROADMAP.md is committed and the worktree is CLEAN — the purge guard's
    `uncommitted_files` check has nothing left to refuse on."""
    repo = _fresh_repo(tmp_path)
    result = lifecycle.ensure_roadmap(repo)
    assert result == {"status": "created", "commit": "committed"}

    assert "ROADMAP.md" in _git(repo, "ls-tree", "-r", "HEAD",
                                "--name-only").stdout.splitlines()
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "Add ROADMAP.md"


def test_existing_history_defers_and_leaves_no_commit(tmp_path):
    """A repo that already has commits is not product-created: the seed is
    written but NOT committed, and the report defers to the operator."""
    repo = _fresh_repo(tmp_path)
    (tmp_path / "proj" / "README.md").write_text("mine\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "operator work")

    result = lifecycle.ensure_roadmap(repo)
    assert result == {"status": "created", "commit": "deferred"}

    assert (tmp_path / "proj" / "ROADMAP.md").exists()
    assert "ROADMAP.md" in _git(repo, "status", "--porcelain").stdout
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "operator work"


def test_existing_roadmap_is_never_committed(tmp_path):
    """An operator's untracked ROADMAP.md (status 'exists') is never staged,
    committed, or otherwise touched — no _run call at all."""

    def tripwire(cmd, cwd):
        raise AssertionError(f"exists-path must issue no command, got {cmd!r}")

    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "ROADMAP.md").write_text("operator's own roadmap\n", encoding="utf-8")
    assert lifecycle.ensure_roadmap(str(repo), _run=tripwire) == {
        "status": "exists", "commit": None}


def test_failed_commit_is_reported_not_raised(tmp_path):
    """A commit that cannot run (e.g. no identity) leaves the seeded file in
    place and surfaces in the return value — never an exception, never a
    swallowed signal."""

    def runner(cmd, cwd):
        rc = 0
        stderr = ""
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            rc = 128                       # unborn HEAD: product-created repo
        elif cmd[:2] == ["git", "commit"]:
            rc = 128                       # identity missing
            stderr = "fatal: unable to auto-detect email address"
        return subprocess.CompletedProcess(cmd, rc, "", stderr)

    result = lifecycle.ensure_roadmap(str(tmp_path), _run=runner)
    assert result["status"] == "created"
    assert result["commit"].startswith("failed: git commit:")
    assert "auto-detect email" in result["commit"]


class _UnbornRunner(FakeRunner):
    """Whole-flow runner shaped like a product-created repo: every git
    command succeeds EXCEPT the HEAD probe, which reports an unborn branch."""

    def __call__(self, cmd, cwd):
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            return self._proc(cmd, 128, "", "")
        return super().__call__(cmd, cwd)


def _whole_flow_kwargs(repo, **over):
    """create_project kwargs reusing the lifecycle suite's fakes. Callers
    pass a per-test tmp_path repo/registry: fixed /tmp names leak a
    ROADMAP.md from a previous pytest run into the next one."""
    hermes = over.pop("hermes", FakeHermes(exists=()))
    return dict(
        name="myproj",
        repo=str(repo / "repo"),
        registry_path=str(repo / "reg.json"),
        _session_db=_db_provider(FakeSessionDB()),
        _kanban=FakeKanban(),
        **over,
    )


def test_create_project_reports_committed_detail_on_fresh_repo(tmp_path):
    results = lifecycle.create_project(
        **_whole_flow_kwargs(tmp_path,
                             _run=_UnbornRunner(FakeHermes(exists=()))))
    step = next(s for s in results["steps"] if s["id"] == "roadmap")
    assert step["status"] == "ok"
    assert step["detail"] == "ROADMAP.md (committed)"


def test_create_project_reports_deferred_detail_with_history(tmp_path):
    results = lifecycle.create_project(
        **_whole_flow_kwargs(tmp_path,
                             _run=FakeRunner(FakeHermes(exists=()))))
    step = next(s for s in results["steps"] if s["id"] == "roadmap")
    assert step["status"] == "ok"
    assert "uncommitted" in step["detail"]
