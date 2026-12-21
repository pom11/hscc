"""AUDIT t_6bd1b1b1 — provisioning/purge repros (docs/audit/2026-12/
AUDIT-project-provisioning.md). READ-ONLY audit: no fixes in this PR.

Convention (reviewer 18:53): each repro asserts the CORRECT behaviour and
carries @pytest.mark.xfail(strict=True, reason="AUDIT <card> F<n>: ...").
Today every xfail fails for the pinned bug; the fix PR deletes the marker.

Every subprocess goes through the injectable ``_run`` seam — no real git, no
real hermes, nothing reaching :4000/~/.cache/sparkrun/~/.hscc (SAFETY
DIRECTIVE 12:5x; repo conftest sparkrun fence active for this file).

F1 (medium) — an ensure_roadmap commit failure is reported as an ok roadmap
     step (project_lifecycle.py:2167-2169), yet the untracked ROADMAP.md it
     leaves is exactly what _purge_repo_guard (commands/project.py:345-357,
     git_state.uncommitted_files counts untracked) refuses the purge on.
     LAW: a seed whose commit failed must not report ok, because its
     known consequence is to re-open the trap PR #1020 existed to close
     ("a brand-new project could never be retired").
F3 (medium) — the create_project atomicity rollback (project_lifecycle.py:
     2326-2341) keys on delete_profile()'s bool = rc==0
     (project_lifecycle.py:1963-1981). PR #1022 measured that rc cannot tell
     a completed removal from a leftover, and the PURGE step gained the
     post-look (project_lifecycle.py:1444-1461) — the ROLLBACK did not.
     LAW: the rollback verifies absence through the same
     ``hermes profile list`` seam before claiming a leftover.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.xfail(
    strict=True,
    reason="AUDIT t_6bd1b1b1 F1: a failed roadmap commit still marks the "
           "step ok (project_lifecycle.py:2167-2169) while the untracked "
           "seed it leaves re-opens the PR #1020 purge trap",
)
def test_f1_failed_roadmap_commit_must_not_report_ok(tmp_path):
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
    # LAW: the commit failed, so the roadmap step must not report ok.
    assert roadmap[0]["status"] != "ok", \
        f"failed roadmap commit reported as status={roadmap[0]['status']!r}"
    # Harm (correct behaviour, stays green after the fix): the untracked seed
    # this failure leaves is exactly what refuses the only exit verb.
    from flightdeck.commands import project as project_cmd
    note = project_cmd._purge_repo_guard(repo, _run=_guard_status_stub)
    assert note and "ROADMAP.md" in note, \
        f"expected the purge guard to refuse on the untracked seed, got {note!r}"


@pytest.mark.xfail(
    strict=True,
    reason="AUDIT t_6bd1b1b1 F3: rollback delete claims 'could not roll "
           "back' on rc==1 without the post-delete profile-list look the "
           "purge step gained in PR #1022 (project_lifecycle.py:2326-2341)",
)
def test_f3_rollback_must_verify_absence_before_claiming_leftover():
    """1022-class: rc=1 delete whose removal COMPLETED (profile absent from
    the next list — hermes rmtree's before the identity settlement) must not
    be reported by the rollback as a leftover requiring manual deletion."""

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
    # LAW: nothing is left behind, so the rollback must not claim a leftover.
    assert steps["profile-cleanup"]["status"] != "failed", \
        "rollback claims a leftover for a profile the list shows gone"
    assert "could not roll back" not in steps["profile-cleanup"]["detail"], \
        "rollback print tells the operator to hand-delete a deleted profile"
