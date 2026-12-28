"""End-to-end tests for the commit-time identity gate (.githooks/pre-commit).

Same shape as test_precommit_address_hook.py: a throwaway repo carrying the
REAL shipped hook + guard, so what is under test is the TRIGGER — a real
``git commit`` must fail when the RESOLVED author identity is outside the
fleet set, whatever route got it there (inline ``-c`` override, GIT_AUTHOR_*
env), and must succeed for the pom11 / role identities.

A roles fixture (two yaml files) stands in for the real ``hscc-roles/roles``.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / ".githooks" / "pre-commit"
GUARD = REPO / "scripts" / "commit_identity_guard.py"
POLICY = REPO / "hscc_daemon" / "commit_identity.py"

POM11 = ("pom11", "60760299+pom11@users.noreply.github.com")
ROLE = ("backend-engineer", "backend-engineer@hscc.local")
LOCAL_SHAPE = ("someone", "someone@users.noreply.github.com")

BASE = ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.githooks"]


def _commit(repo, name, email, tag, extra_env=None):
    proc = subprocess.run(
        BASE + ["-c", f"user.name={name}", "-c", f"user.email={email}",
                "commit", "-m", tag],
        cwd=str(repo), capture_output=True, text=True,
        env={**os.environ, "HSCC_ADDRESS_GUARD_PY": sys.executable,
             **(extra_env or {})})
    return proc.returncode, proc.stderr


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "guarded"
    (r / "scripts").mkdir(parents=True)
    (r / ".githooks").mkdir()
    (r / "hscc_daemon").mkdir()
    (r / "hscc-roles" / "roles").mkdir(parents=True)
    shutil.copy(HOOK, r / ".githooks" / "pre-commit")
    shutil.copy(GUARD, r / "scripts" / "commit_identity_guard.py")
    shutil.copy(POLICY, r / "hscc_daemon" / "commit_identity.py")
    (r / "hscc_daemon" / "__init__.py").write_text("")
    # The hook hard-requires the address guard too (missing => blocked):
    shutil.copy(REPO / "scripts" / "address_guard.py",
                r / "scripts" / "address_guard.py")
    for role in ("backend-engineer", "worker"):
        (r / "hscc-roles" / "roles" / f"{role}.yaml").write_text(
            f"name: {role}\n")
    subprocess.run(BASE + ["init", "-b", "main", str(r)],
                   check=True, capture_output=True)
    return r


def _stage(repo, tag):
    (repo / f"{tag}.txt").write_text("content\n")
    subprocess.run(BASE + ["add", f"{tag}.txt"], cwd=str(repo), check=True,
                   capture_output=True)


def test_pom11_identity_commits(repo):
    _stage(repo, "a")
    rc, err = _commit(repo, *POM11, "a")
    assert rc == 0, err


def test_role_identity_commits(repo):
    _stage(repo, "b")
    rc, err = _commit(repo, *ROLE, "b")
    assert rc == 0, err


def test_local_account_shape_is_blocked(repo):
    """The #880 route: an inline -c override to a local noreply identity."""
    _stage(repo, "c")
    rc, err = _commit(repo, *LOCAL_SHAPE, "c")
    assert rc != 0
    assert "BLOCKED" in err


def test_stranger_identity_is_blocked(repo):
    _stage(repo, "d")
    rc, err = _commit(repo, "Some Stranger", "stranger@example.com", "d")
    assert rc != 0


def test_git_author_env_beats_config_and_is_blocked(repo):
    """Config says pom11; GIT_AUTHOR_* overrides to a stranger — the RESOLVED
    identity is what must be judged."""
    _stage(repo, "e")
    rc, err = _commit(repo, *POM11, "e",
                      extra_env={"GIT_AUTHOR_NAME": LOCAL_SHAPE[0],
                                 "GIT_AUTHOR_EMAIL": LOCAL_SHAPE[1]})
    assert rc != 0
    assert "BLOCKED" in err


def test_guard_absent_hook_still_commits(repo):
    """The hook-test-sandbox precedent: no guard script => skip, commit ok."""
    (repo / "scripts" / "commit_identity_guard.py").unlink()
    _stage(repo, "f")
    rc, err = _commit(repo, *LOCAL_SHAPE, "f")
    assert rc == 0, err
