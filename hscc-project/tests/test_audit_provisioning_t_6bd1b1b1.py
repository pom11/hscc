"""AUDIT t_6bd1b1b1 — provisioning/purge repros (docs/audit/2026-12/
AUDIT-project-provisioning.md). READ-ONLY audit: these tests PIN CURRENT
BEHAVIOUR — they pass today, and each one names the business-logic statement
the pinned behaviour violates. A fix card inverts the assertion.

Every subprocess goes through the injectable ``_run`` seam — no real git, no
real hermes, nothing reaching :4000/~/.cache/sparkrun/~/.hscc (SAFETY
DIRECTIVE 12:5x; repo conftest sparkrun fence active for this file).

F1 (medium) — an ensure_roadmap commit failure is reported as an ok roadmap
     step (project_lifecycle.py:2167-2169), yet the untracked ROADMAP.md it
     leaves is exactly what _purge_repo_guard (commands/project.py:345-357,
     git_state.uncommitted_files counts untracked) refuses the purge on.
     SHOULD: a seed whose commit failed must not report ok, because its
     known consequence is to re-open the trap PR #1020 existed to close
     ("a brand-new project could never be retired").
F3 (medium) — the create_project atomicity rollback (project_lifecycle.py:
     2326-2341) keys on delete_profile()'s bool = rc==0
     (project_lifecycle.py:1963-1981). PR #1022 measured that rc cannot tell
     a completed removal from a leftover, and the PURGE step gained the
     post-look (project_lifecycle.py:1444-1461) — the ROLLBACK did not.
     SHOULD: the rollback verifies absence through the same
     ``hermes profile list`` seam before claiming a leftover.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_project_lifecycle import (  # noqa: E402
    FakeHermes, FakeKanban, FakeSessionDB, writer_success,
)

from flightdeck.core import project_lifecycle as lifecycle  # noqa: E402


def _proc(cmd, rc, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, rc, stdout, stderr)


class _RoadmapCommitFailRunner:
    """Whole-flow runner: everything succeeds EXCEPT the ROADMAP commit.

    git repo exists (is-inside-work-tree rc0), HEAD unborn (rc1) so
    ensure_roadmap takes the product-created commit path; that ``git commit``
    fails the way a no-identity repo fails (measured shape:
    "Author identity unknown").
    """

    def __init__(self, hermes):
        self.hermes = hermes

    def __call__(self, cmd, cwd):
        if cmd and cmd[0] == "hermes":
            return self.hermes.profile(cmd, cwd)
        joined = " ".join(str(c) for c in cmd)
        if "install_payload.py" in joined:
            return _proc(cmd, 0, json.dumps({"installed": ["hscc-cluster"]}))
        if any(str(c).endswith(os.path.join("hscc-roles", "hscc.py"))
               for c in cmd):
            hit = writer_success(cmd)
            if hit is not None:
                return hit
        if cmd[:2] == ["git", "rev-parse"]:
            if "--is-inside-work-tree" in cmd:
                return _proc(cmd, 0, "true\n")
            if "HEAD" in cmd:                      # unborn branch
                return _proc(cmd, 1)
        if cmd[:2] == ["git", "commit"]:
            return _proc(cmd, 1, "",
                         'Author identity unknown\n\n'
                         'fatal: unable to auto-detect email address')
        return _proc(cmd, 0)


def _guard_status_stub(cmd, cwd):
    """Runner for _purge_repo_guard: clean-looking repo EXCEPT the untracked
    seed — exactly what `git status --porcelain` prints for it."""
    if cmd[:2] == ["git", "status"]:
        return _proc(cmd, 0, "?? ROADMAP.md\n")
    if cmd[:2] == ["git", "rev-parse"]:
        return _proc(cmd, 0, "true\n")
    return _proc(cmd, 0)


def test_f1_roadmap_commit_failure_reports_ok_yet_blocks_purge(tmp_path):
    repo = str(tmp_path / "myrepo")
    registry = str(tmp_path / "registry.json")
    hermes = FakeHermes(exists=[])
    runner = _RoadmapCommitFailRunner(hermes)

    result = lifecycle.create_project(
        "myproj", repo=repo, registry_path=registry,
        include_topic=False,
        _run=runner,
        _kanban=FakeKanban(),
        _session_db=lambda profile: FakeSessionDB(),
    )

    roadmap = [s for s in result["steps"] if s["id"] == "roadmap"]
    assert roadmap, "roadmap step missing"
    # The commit failed — and the step still reports ok:
    assert roadmap[0]["status"] == "ok"
    assert "commit failed" in roadmap[0]["detail"]
    # ...while the same state is precisely what refuses the only exit verb:
    from flightdeck.commands import project as project_cmd
    note = project_cmd._purge_repo_guard(repo, _run=_guard_status_stub)
    assert note and "ROADMAP.md" in note, \
        f"expected the purge guard to refuse on the untracked seed, got {note!r}"


def test_f3_rollback_delete_reports_leftover_that_does_not_exist():
    """1022-class: rc=1 delete whose removal COMPLETED (profile absent from
    the next list — hermes rmtree's before the identity settlement) is
    reported by the rollback as a leftover requiring manual deletion."""

    class _SettlementPendingHermes(FakeHermes):
        """delete: removal completes (name vanishes from the list), but the
        typed ProfileIdentitySettlementPending still exits 1 with its retry
        line — the exact shape PR #1022 pinned for the purge step."""

        def profile(self, cmd, cwd):
            if cmd[2] == "delete":
                target = cmd[3]
                self.profile_delete_calls.append(target)
                if target in self._exists:
                    self._exists.remove(target)
                return _proc(
                    cmd, 1, "",
                    "ProfileIdentitySettlementPending: identity settlement "
                    "pending — retry: hermes profile purge-identity " + target)
            return super().profile(cmd, cwd)

    hermes = _SettlementPendingHermes(exists=[])
    runner = _RoadmapCommitFailRunner(hermes)  # writers/git all answer

    result = lifecycle.create_project(
        "myproj", repo="/tmp/fakerepo_audit_t_6bd1b1b1",
        registry_path="/tmp/fakereg_audit_t_6bd1b1b1.json",
        include_topic=False,
        _run=runner,
        _kanban=FakeKanban(),
        _session_db=lambda profile: None,   # no state.db -> session fails
    )

    steps = {s["id"]: s for s in result["steps"]}
    assert steps["session"]["status"] == "failed"
    # The rollback ran and hermes removed the home (list no longer names it):
    assert "myproj-orch" not in hermes._exists
    # Yet the run reports a leftover to delete BY HAND — the stale-rc claim:
    assert steps["profile-cleanup"]["status"] == "failed"
    assert "could not roll back" in steps["profile-cleanup"]["detail"]
