"""t_c9c9addf (PLAYBOOK 03) — `hscc project playbook <name>` presentation.

The four facts themselves are pinned feature-side (hscc-roles/
tests/test_playbook_status.py); these tests pin the VERB: it prints the path
and the text, ``--check`` prints the path and the four facts, an unknown
project is a clear rc-2 refusal, and the whole command is READ-ONLY — the
file it just reported on keeps the same mtime and bytes.

Registry/HERMES_HOME go to tmp fixtures via the same env seams the resolver
uses (HSCC_REGISTRY is the resolver's own override); nothing here touches a
real home.
"""

import argparse
import os
import time

import pytest

from flightdeck.commands import project as project_cmd


@pytest.fixture(autouse=True)
def _sealed(tmp_path, monkeypatch):
    """A tmp registry + tmp hermes home; main orchestrator = 'general'."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(
        "projects:\n"
        "  - name: myproj\n"
        "    board: myproj\n"
        "    repo: /tmp/repo\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HSCC_REGISTRY", str(reg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
    return tmp_path


def _args(name="myproj", check=False):
    return argparse.Namespace(name=name, check=check, registry=None,
                              run=None)


def _seed_playbook(tmp_path, text="# mine\nfill in x\n", mtime=None):
    home = tmp_path / "profiles" / "myproj-orch"
    home.mkdir(parents=True, exist_ok=True)
    path = home / "PLAYBOOK.md"
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# --------------------------------------------------------------------------- #
# the plain verb — path + text
# --------------------------------------------------------------------------- #

def test_prints_path_and_text(tmp_path, capsys):
    path = _seed_playbook(tmp_path)
    assert project_cmd.cmd_playbook(_args()) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == str(path)
    assert "# mine" in out


def test_missing_file_names_the_seeders(tmp_path, capsys):
    assert project_cmd.cmd_playbook(_args()) == 0
    out = capsys.readouterr().out
    assert "missing" in out and "orch-sync" in out


def test_unknown_project_refuses_rc2(capsys):
    assert project_cmd.cmd_playbook(_args(name="nope")) == 2
    assert "playbook:" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# --check — the four facts, and a clean file
# --------------------------------------------------------------------------- #

def test_check_reports_each_finding(tmp_path, capsys):
    _seed_playbook(tmp_path)                       # has one 'fill in'
    assert project_cmd.cmd_playbook(_args(check=True)) == 0
    out = capsys.readouterr().out
    assert "1 'fill in' left" in out
    assert "within 8 KB" in out and "0 d ago" in out

    # missing
    os.remove(tmp_path / "profiles" / "myproj-orch" / "PLAYBOOK.md")
    assert project_cmd.cmd_playbook(_args(check=True)) == 0
    assert "MISSING" in capsys.readouterr().out

    # over 8 KB
    _seed_playbook(tmp_path, text="# done\n" + "x" * (9 * 1024))
    assert project_cmd.cmd_playbook(_args(check=True)) == 0
    assert "OVER 8 KB" in capsys.readouterr().out

    # stale
    _seed_playbook(tmp_path, text="# done\n", mtime=time.time() - 45 * 86400)
    assert project_cmd.cmd_playbook(_args(check=True)) == 0
    assert "45 d ago (STALE)" in capsys.readouterr().out


def test_check_clean_file(tmp_path, capsys):
    _seed_playbook(tmp_path, text="# done, nothing to fill\n")
    assert project_cmd.cmd_playbook(_args(check=True)) == 0
    out = capsys.readouterr().out
    assert "0 'fill in' left" in out and "MISSING" not in out
    assert "STALE" not in out


def test_command_never_writes(tmp_path):
    path = _seed_playbook(tmp_path)
    before = (path.stat().st_mtime_ns, path.read_bytes())
    project_cmd.cmd_playbook(_args())
    project_cmd.cmd_playbook(_args(check=True))
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before


def test_verb_survives_leg_path_hygiene(tmp_path, capsys, monkeypatch):
    """t_5ccf3607: the verb's call-time import re-asserts its own seam.

    The module header puts hscc-roles on sys.path at IMPORT time, but this
    leg is path-hygienic — ``test_project_lifecycle_orch_provision``'s
    ``_import_flat`` strips that dir back off between cases (and the
    merge-queue gate proved a playbook case landing after it dies with
    ModuleNotFoundError). Strip the dir and evict the module first, then
    the plain verb must still print path + text.
    """
    import sys

    roles = str(project_cmd._ROLES_DIR)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != roles])
    monkeypatch.delitem(sys.modules, "playbook_status", raising=False)
    path = _seed_playbook(tmp_path)
    assert project_cmd.cmd_playbook(_args()) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == str(path)
    assert "# mine" in out
