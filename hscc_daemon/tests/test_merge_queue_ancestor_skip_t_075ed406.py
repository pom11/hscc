"""_rebase_onto must not rebase a head that already carries the base
(t_075ed406 defect 2).

A release branch holding merge commits is FLATTENED by ``git rebase
origin/main`` — the merge commits are dropped, the side commits replayed,
and a branch GitHub reports CLEAN reports a conflict here. When
``origin/<base>`` is an ancestor of the PR head there is nothing to
rebase: the queue merges that exact head after the same gates (the legs
run on that head either way — no gate gets weaker).
"""

import subprocess
import types

import pytest

from hscc_daemon import merge_queue as mq


def _scripted(ancestors_ok, rebase_rc=0):
    """Fake git_runner; returns (runner, calls)."""
    calls = []

    def runner(argv, **kw):
        calls.append(list(argv))
        sub = argv[1]
        if sub == "merge-base":
            rc = 0 if ancestors_ok else 1
        elif sub == "rebase" and argv[2] != "--abort":
            rc = rebase_rc
        elif sub == "diff":
            return types.SimpleNamespace(
                returncode=0, stdout="release.sh\n", stderr="")
        else:
            rc = 0
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="")

    return runner, calls


def test_head_already_on_base_skips_the_rebase_entirely():
    runner, calls = _scripted(ancestors_ok=True, rebase_rc=1)
    ok, conflicted, out = mq._rebase_onto("/wt", "main", runner)
    assert ok is True and conflicted == [] and out == ""
    assert not any(c[1] == "rebase" for c in calls), \
        "a head that contains the base must never be handed to git rebase"


def test_head_behind_base_still_rebases():
    runner, calls = _scripted(ancestors_ok=False, rebase_rc=0)
    ok, conflicted, out = mq._rebase_onto("/wt", "main", runner)
    assert ok is True
    assert any(c[1] == "rebase" for c in calls)


def test_head_behind_base_with_a_real_conflict_still_reports():
    runner, calls = _scripted(ancestors_ok=False, rebase_rc=1)
    ok, conflicted, out = mq._rebase_onto("/wt", "main", runner)
    assert ok is False
    assert conflicted == ["release.sh"]
    assert any(c[1] == "rebase" and c[2] == "--abort" for c in calls)


# ── real-git integration: the exact release-branch shape ────────────────────

def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)


def test_release_branch_with_merge_commits_merges_clean(tmp_path):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "--initial-branch", "main")
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _git(seed, "config", "user.email", "f@example.invalid")
    _git(seed, "config", "user.name", "fixture")
    (seed / "release.sh").write_text("v1\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "base")
    _git(seed, "push", "-q", "origin", "main")

    # A release branch: its own commit, then a merge of a feature that
    # resolves the same line manually; main meanwhile moved the same line.
    _git(seed, "checkout", "-qb", "release")
    (seed / "release.sh").write_text("release-v1\n")
    _git(seed, "commit", "-qam", "release bump")
    _git(seed, "checkout", "-qb", "feature")
    (seed / "release.sh").write_text("feature\n")
    _git(seed, "commit", "-qam", "feature change")
    _git(seed, "checkout", "-q", "release")
    _git(seed, "merge", "-q", "--no-ff", "feature", "-m", "merge feature")
    # Resolve manually: the merge is the resolution, the branch is CLEAN.
    (seed / "release.sh").write_text("resolved\n")
    _git(seed, "commit", "-qam", "resolve merge")
    _git(seed, "push", "-q", "origin", "main", "release")

    wt = tmp_path / "queue-wt"
    _git(tmp_path, "clone", "-q", str(origin), str(wt))
    _git(wt, "checkout", "-q", "--detach", "origin/release")
    head_before = _git(wt, "rev-parse", "HEAD").stdout.strip()

    ok, conflicted, out = mq._rebase_onto(wt, "main", subprocess.run)

    head_after = _git(wt, "rev-parse", "HEAD").stdout.strip()
    assert ok is True, f"clean branch reported a conflict: {out}"
    assert head_after == head_before, \
        "the exact PR head must be what gets merged — no flattening"
