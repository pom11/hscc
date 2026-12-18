"""project_skill: the guarded on-demand fan of the canonical <project>-project skill.

Offline only — every orch/worker tree is built under tmp_path; the live
~/.hermes is never read as an input nor written (t_987dfe8b standing law).
"""

import json
import os

import hscc
import project_skill
import rolelib


# --------------------------------------------------------------------------- #
# fixture helpers
# --------------------------------------------------------------------------- #

def _skill(d, name, body="canonical"):
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\n---\n{body}\n", encoding="utf-8")
    return d


def _profiles(root):
    p = root / "profiles"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _orch(root, project, body="canonical"):
    """A <project>-orch profile holding the canonical skill at top level."""
    name = f"{project}-project"
    pdir = _profiles(root) / f"{project}-orch"
    _skill(pdir / "skills" / name, name, body)
    return pdir


def _worker(root, name, skills=()):
    pdir = _profiles(root) / name
    pdir.mkdir(parents=True, exist_ok=True)
    for rel in skills:
        _skill(pdir / "skills" / rel, os.path.basename(rel), "worker copy")
    return pdir


# --------------------------------------------------------------------------- #
# find_skill
# --------------------------------------------------------------------------- #

def test_find_skill_category_beats_top_level(tmp_path):
    src = tmp_path / "skills"
    _skill(src / "proj-project", "proj-project")
    _skill(src / "devops" / "proj-project", "proj-project")
    assert project_skill.find_skill(str(src), "proj-project") == \
        os.path.join("devops", "proj-project")


def test_find_skill_none_when_absent(tmp_path):
    src = tmp_path / "skills"
    _skill(src / "other", "other")
    assert project_skill.find_skill(str(src), "proj-project") is None


# --------------------------------------------------------------------------- #
# fan_project_skill — the happy path and the guards
# --------------------------------------------------------------------------- #

def test_fan_installs_into_fresh_profiles(tmp_path):
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    _worker(tmp_path, "worker-b")
    r = project_skill.fan_project_skill(
        "demo", str(_profiles(tmp_path)), ["worker-a", "worker-b"])
    assert r["refused"] is None
    assert [t["action"] for t in r["targets"]] == ["installed", "installed"]
    for name in ("worker-a", "worker-b"):
        tgt = _profiles(tmp_path) / name / "skills" / "demo-project" / "SKILL.md"
        assert "canonical" in tgt.read_text()
    # content equals the canonical, not a renamed re-render
    import pathlib
    canon = (pathlib.Path(r["source"]) / "demo-project"
             / "SKILL.md").read_text()
    assert tgt.read_text() == canon


def test_fan_is_idempotent_noop(tmp_path):
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    before = (w / "skills" / "demo-project" / "SKILL.md").read_bytes()
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "noop-identical"
    assert (w / "skills" / "demo-project" / "SKILL.md").read_bytes() == before


def test_fan_refuses_a_worker_that_resolves_elsewhere(tmp_path):
    """The incident's mirror image: a category copy already resolves — a
    second copy would create the collision that kills spawns."""
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a", skills=["devops/demo-project"])
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skip-collision"
    assert not (w / "skills" / "demo-project").exists()


def test_fan_refuses_a_pre_existing_collision(tmp_path):
    """A tree hermes would ALREADY refuse: two equal-rank copies. The fan
    reports it and writes nothing."""
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a",
                skills=["devops/demo-project", "research/demo-project"])
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skip-collision"
    assert sorted(os.listdir(w / "skills")) == ["devops", "research"]


def test_fan_no_churn_law_differs_from_force(tmp_path):
    """A resolving copy whose content differs is left byte-identical without
    --force; --force refreshes it and KEEPS the old copy outside the scan root."""
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    stale = w / "skills" / "demo-project"
    stale_doc = stale / "SKILL.md"
    stale_doc.write_text("operator hand-edit\n", encoding="utf-8")

    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skip-stale"
    assert stale_doc.read_text() == "operator hand-edit\n"

    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)),
                                        ["worker-a"], force=True, stamp="T1")
    assert r["targets"][0]["action"] == "force-replaced"
    assert "canonical" in stale_doc.read_text()
    bak = w / "skills-backups" / "demo-project.bak-T1" / "SKILL.md"
    assert bak.read_text() == "operator hand-edit\n"
    # the backup sits OUTSIDE the scanned skills tree
    assert "demo-project.bak-T1" not in os.listdir(w / "skills")


def test_fan_refuses_when_canonical_absent(tmp_path):
    _profiles(tmp_path)
    _worker(tmp_path, "worker-a")
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["refused"]["code"] == project_skill.EXIT_REFUSED
    assert "canonical" in r["refused"]["reason"]
    assert r["targets"] == []


def test_fan_from_override(tmp_path):
    src = tmp_path / "elsewhere"
    _skill(src / "demo-project", "demo-project", "from-override")
    _worker(tmp_path, "worker-a")
    r = project_skill.fan_project_skill(
        "demo", str(_profiles(tmp_path)), ["worker-a"], source_root=str(src))
    assert r["targets"][0]["action"] == "installed"
    txt = (_profiles(tmp_path) / "worker-a" / "skills" / "demo-project"
           / "SKILL.md").read_text()
    assert "from-override" in txt


def test_fan_reports_a_disabled_copy_loudly(tmp_path):
    """skills.disabled makes the spawn die anyway — 'already present' must
    not paper over it."""
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a", skills=["demo-project"])
    (w / "config.yaml").write_text(
        "skills:\n  disabled:\n    - demo-project\n", encoding="utf-8")
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skip-disabled"
    assert "un-disable" in r["targets"][0]["reason"]


def test_fan_external_dir_copy_is_never_duplicated(tmp_path):
    _orch(tmp_path, "demo")
    ext = tmp_path / "shared-ext"
    _skill(ext / "demo-project", "demo-project", "external")
    w = _worker(tmp_path, "worker-a")
    (w / "config.yaml").write_text(
        f"skills:\n  external_dirs:\n    - {ext}\n", encoding="utf-8")
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skip-collision"
    assert not (w / "skills" / "demo-project").exists()


def test_fan_honours_the_opt_out_marker(tmp_path):
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    (w / ".no-bundled-skills").write_text("", encoding="utf-8")
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)), ["worker-a"])
    assert r["targets"][0]["action"] == "skipped-opt-out"
    assert not (w / "skills" / "demo-project").exists()
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)),
                                        ["worker-a"], force=True)
    assert r["targets"][0]["action"] == "installed"


def test_fan_dry_run_writes_nothing(tmp_path):
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    r = project_skill.fan_project_skill(
        "demo", str(_profiles(tmp_path)), ["worker-a"], dry_run=True)
    assert r["targets"][0]["action"] == "would-write"
    assert not (w / "skills").exists()


def test_fan_missing_target_is_error_not_crash(tmp_path):
    _orch(tmp_path, "demo")
    r = project_skill.fan_project_skill("demo", str(_profiles(tmp_path)),
                                        ["ghost"])
    assert r["targets"][0]["action"] == "error"
    assert r["targets"][0]["reason"] == "no such profile dir"


def test_fan_refuses_targets_outside_the_profiles_root(tmp_path):
    _orch(tmp_path, "demo")
    outside = tmp_path / "elsewhere-profile"
    outside.mkdir()
    r = project_skill.fan_project_skill(
        "demo", str(_profiles(tmp_path)), [str(outside)])
    assert r["targets"][0]["action"] == "error"
    assert "outside" in r["targets"][0]["reason"]
    assert os.listdir(outside) == []


def test_fan_accepts_an_absolute_target_inside_the_root(tmp_path):
    _orch(tmp_path, "demo")
    w = _worker(tmp_path, "worker-a")
    r = project_skill.fan_project_skill(
        "demo", str(_profiles(tmp_path)), [str(w)])
    assert r["targets"][0]["action"] == "installed"


# --------------------------------------------------------------------------- #
# CLI surface — cmd_project_skill (themed paths included; the leg's console is
# plain on a pipe, capsys just must not blow up)
# --------------------------------------------------------------------------- #

def _cli_home(tmp_path, monkeypatch):
    _orch(tmp_path, "demo")
    _worker(tmp_path, "worker-a")
    monkeypatch.setattr(rolelib, "PROFILES_DIR", str(_profiles(tmp_path)))
    return tmp_path


def test_cli_fans_and_prints_json(tmp_path, monkeypatch, capsys):
    _cli_home(tmp_path, monkeypatch)
    rc = hscc.cmd_project_skill(
        ["demo", "--to", "worker-a", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["targets"][0]["action"] == "installed"
    assert (_profiles(tmp_path) / "worker-a" / "skills"
            / "demo-project" / "SKILL.md").is_file()


def test_cli_human_table_path(tmp_path, monkeypatch, capsys):
    _cli_home(tmp_path, monkeypatch)
    rc = hscc.cmd_project_skill(["demo", "--to", "worker-a"])
    assert rc == 0
    assert "demo-project" in capsys.readouterr().out


def test_cli_usage_errors_exit_1(tmp_path, monkeypatch):
    monkeypatch.setattr(rolelib, "PROFILES_DIR", str(tmp_path / "profiles"))
    assert hscc.cmd_project_skill(["demo", "--json"]) == 1       # no --to
    assert hscc.cmd_project_skill(["--to", "w", "--json"]) == 1  # no project
    assert hscc.cmd_project_skill(["demo", "--to", "w", "--bogus"]) == 1


def test_cli_refusal_exit_2_no_writes(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    _worker(tmp_path, "worker-a")
    monkeypatch.setattr(rolelib, "PROFILES_DIR", str(profiles))
    rc = hscc.cmd_project_skill(["nosuch", "--to", "worker-a"])
    assert rc == project_skill.EXIT_REFUSED
    assert not (profiles / "worker-a" / "skills").exists()


def test_cli_per_target_failure_exit_1(tmp_path, monkeypatch):
    _cli_home(tmp_path, monkeypatch)
    rc = hscc.cmd_project_skill(["demo", "--to", "worker-a,ghost"])
    assert rc == project_skill.EXIT_TARGET_FAILED
