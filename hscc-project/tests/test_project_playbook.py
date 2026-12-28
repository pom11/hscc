"""t_35bb94b4 — the orchestrator PLAYBOOK.md writer.

Three laws, one test each, matching the card's DONE clause:

1. a NEW project's orchestrator home gets PLAYBOOK.md (from the shipped
   template, with repo/board filled from the registry);
2. a SECOND run leaves an ORCHESTRATOR-EDITED file BYTE-IDENTICAL — the file
   belongs to the orchestrator, no lifecycle pass may overwrite, reorder or
   trim it;
3. an UNWRITABLE home reports ``failed:<why>`` and the project is STILL
   created — the playbook is never fatal.

Everything is under a tmp HERMES_HOME; no test touches ``~/.hermes``. The
``_run`` / ``_session_db`` / ``_kanban`` seams are the ones established by
``test_project_lifecycle`` (imported here, same-directory).
"""

import os
from pathlib import Path

import pytest

from flightdeck.core import project_lifecycle as lifecycle
from flightdeck.core import registry as registry_mod

from test_project_lifecycle import (
    FakeHermes,
    FakeRunner,
    FakeKanban,
    FakeSessionDB,
    _db_provider,
)


@pytest.fixture(autouse=True)
def _sealed_home(tmp_path, monkeypatch):
    """HERMES_HOME -> a fresh tmp root; no ambient bootstrap override."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HSCC_BOOTSTRAP_DIR", raising=False)


def _home(profile: str) -> Path:
    return Path(os.environ["HERMES_HOME"]) / "profiles" / profile


def _registry(tmp_path, name="myproj", board="myproj"):
    """A real registry file with the project's row (repo/board set)."""
    path = tmp_path / "registry.yaml"
    registry_mod.save_registry(
        [registry_mod.Project(name=name, repo=str(tmp_path / "repo"),
                              board=board)],
        str(path),
    )
    return str(path)


# --------------------------------------------------------------------------- #
# 1. a new project gets it
# --------------------------------------------------------------------------- #

def test_new_profile_home_gets_playbook(tmp_path):
    reg = _registry(tmp_path)
    playbook_report: dict = {}
    status = lifecycle.ensure_profile(
        "myproj", registry_path=reg, _run=FakeRunner(FakeHermes(exists=())),
        playbook_report=playbook_report,
    )
    assert status == "created"
    assert playbook_report == {"status": "created"}
    text = (_home("myproj-orch") / "PLAYBOOK.md").read_text(encoding="utf-8")
    # Registry fields are filled; nothing is left as a raw placeholder.
    assert f"- Repo: `{tmp_path / 'repo'}`" in text
    assert "- Board: `myproj`" in text
    assert "{{" not in text
    # Everything the registry cannot answer stays explicitly unfilled.
    assert "- Branch: fill in" in text
    assert "fill in" in text


def test_playbook_carries_all_card_headings(tmp_path):
    lifecycle._ensure_orch_playbook("myproj", "myproj-orch",
                                    _registry(tmp_path))
    text = (_home("myproj-orch") / "PLAYBOOK.md").read_text(encoding="utf-8")
    for heading in lifecycle.PLAYBOOK_HEADINGS:
        assert f"## {heading}\n" in text, heading


def test_template_ships_the_same_headings_the_writer_promises():
    """The template file itself is the contract — pin it at the source."""
    template = (Path(lifecycle.__file__).resolve().parents[2].parent
                / "hscc-roles" / "playbook-template.md")
    assert template.is_file()
    text = template.read_text(encoding="utf-8")
    for heading in lifecycle.PLAYBOOK_HEADINGS:
        assert f"## {heading}\n" in text, heading


# --------------------------------------------------------------------------- #
# 2. a second run never touches an edited file
# --------------------------------------------------------------------------- #

def test_second_run_leaves_edited_file_byte_identical(tmp_path):
    reg = _registry(tmp_path)
    path = _home("myproj-orch") / "PLAYBOOK.md"
    lifecycle._ensure_orch_playbook("myproj", "myproj-orch", reg)
    edited = (path.read_text(encoding="utf-8")
              + "\n## Operator addendum\n\nNever renumber the board.\n")
    path.write_text(edited, encoding="utf-8")

    report: dict = {}
    lifecycle._provision_orch_extras("myproj", "myproj-orch", reg,
                                     FakeRunner(FakeHermes(exists=("myproj-orch",))),
                                     None, None, None, None, None,
                                     exists=True, playbook_report=report)
    assert report == {"status": "kept"}
    assert path.read_text(encoding="utf-8") == edited


def test_second_run_reports_kept_on_the_create_path_too(tmp_path):
    """Both _provision_orch_extras callers report — create path included."""
    reg = _registry(tmp_path)
    path = _home("myproj-orch") / "PLAYBOOK.md"
    path.parent.mkdir(parents=True)
    path.write_text("mine", encoding="utf-8")
    report: dict = {}
    lifecycle._provision_orch_extras("myproj", "myproj-orch", reg,
                                     FakeRunner(FakeHermes(exists=())),
                                     None, None, None, None, None,
                                     playbook_report=report)
    assert report == {"status": "kept"}
    assert path.read_text(encoding="utf-8") == "mine"


# --------------------------------------------------------------------------- #
# 3. unwritable home: failed token, project still created
# --------------------------------------------------------------------------- #

def test_unwritable_home_reports_failed(tmp_path):
    reg = _registry(tmp_path)
    home = _home("myproj-orch")
    home.mkdir(parents=True)
    os.chmod(home, 0o500)  # r-x: no write — the create must fail
    try:
        status = lifecycle._ensure_orch_playbook("myproj", "myproj-orch", reg)
    finally:
        os.chmod(home, 0o755)
    assert status.startswith("failed:")
    assert not (home / "PLAYBOOK.md").exists()


def test_unwritable_home_still_creates_the_project(tmp_path):
    """The card's third law end-to-end: a failed playbook is a detail token,
    never a failed step — the project still lands."""
    reg = str(tmp_path / "registry.yaml")
    home = _home("myproj-orch")
    home.mkdir(parents=True)
    os.chmod(home, 0o500)
    try:
        results = lifecycle.create_project(
            name="myproj",
            repo=str(tmp_path / "repo"),
            registry_path=reg,
            _run=FakeRunner(FakeHermes(exists=())),
            _session_db=_db_provider(FakeSessionDB()),
            _kanban=FakeKanban(),
        )
    finally:
        os.chmod(home, 0o755)
    steps = {s["id"]: s for s in results["steps"]}
    assert steps["profile"]["status"] == "ok"
    assert "playbook failed:" in steps["profile"]["detail"]
    assert results["ok"] is True


# --------------------------------------------------------------------------- #
# template resolution + never-fatal posture
# --------------------------------------------------------------------------- #

def test_bootstrap_override_supplies_the_template(tmp_path, monkeypatch):
    override = tmp_path / "bootstrap"
    override.mkdir()
    (override / "playbook-template.md").write_text(
        "# PLAYBOOK — {{project}}\n\n## What it is\n\nfill in\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HSCC_BOOTSTRAP_DIR", str(override))
    assert lifecycle._ensure_orch_playbook("myproj", "myproj-orch", None) == "created"
    assert (_home("myproj-orch") / "PLAYBOOK.md").read_text(
        encoding="utf-8").startswith("# PLAYBOOK — myproj")


def test_unreadable_template_is_a_failed_token_not_a_raise(tmp_path,
                                                           monkeypatch):
    """A template file that exists but cannot be read yields failed:<why>."""
    template = tmp_path / "playbook-template.md"
    template.write_text("# x\n", encoding="utf-8")
    os.chmod(template, 0o000)
    monkeypatch.setenv("HSCC_BOOTSTRAP_DIR", str(tmp_path))
    try:
        status = lifecycle._ensure_orch_playbook("myproj", "myproj-orch", None)
    finally:
        os.chmod(template, 0o644)
    assert status.startswith("failed:")
    assert not (_home("myproj-orch") / "PLAYBOOK.md").exists()
