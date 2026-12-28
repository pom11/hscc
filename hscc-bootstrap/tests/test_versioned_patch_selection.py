"""Version side-by-side selection (t_54280de9): the target's own base tag
picks ``<patch_dir>/<tag>/`` when it exists; everything else keeps the flat
base set — v1.1.1 hosts must not lose today's patches before the cutover."""
import subprocess
import sys
from pathlib import Path

import apply_patches as ap


def _git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], capture_output=True,
                          text=True, check=True)


def _repo(tmp_path, name, tag):
    r = tmp_path / name
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "f.txt").write_text("base\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    if tag:
        _git(r, "tag", tag)
    return r


def _patchset(base):
    base.mkdir(parents=True, exist_ok=True)
    return base


def test_base_tag_strips_commit_suffix(tmp_path):
    r = _repo(tmp_path, "t1", "v1.1.2")
    (r / "f.txt").write_text("more\n")
    _git(r, "commit", "-qam", "one")
    assert ap._target_base_tag(r) == "v1.1.2"


def test_exact_tag_still_resolves(tmp_path):
    r = _repo(tmp_path, "t2", "v1.1.2")
    assert ap._target_base_tag(r) == "v1.1.2"


def test_experiment_tag_never_wins(tmp_path):
    # canary.… tags ride closer than the base release on a dev checkout
    # (measured on the reroll tree, 2026-12-28): --match v[0-9]* excludes them.
    r = _repo(tmp_path, "t3", "v1.1.2")
    (r / "f.txt").write_text("more\n")
    _git(r, "commit", "-qam", "one")
    _git(r, "tag", "canary.20261228T024322Z-v1.1.2-1-gx")
    assert ap._target_base_tag(r) == "v1.1.2"


def test_versioned_dir_selected(tmp_path):
    r = _repo(tmp_path, "t4", "v1.1.2")
    base = _patchset(tmp_path / "patches")
    ver = base / "v1.1.2"
    ver.mkdir()
    assert ap._versioned_dir(base, r) == ver


def test_no_version_dir_falls_back_to_base(tmp_path):
    r = _repo(tmp_path, "t5", "v1.1.1")
    base = _patchset(tmp_path / "patches2")
    (base / "v1.1.2").mkdir()
    assert ap._versioned_dir(base, r) == base


def test_unversioned_target_falls_back(tmp_path):
    r = _repo(tmp_path, "t6", None)
    base = _patchset(tmp_path / "patches3")
    (base / "v1.1.2").mkdir()
    assert ap._versioned_dir(base, r) == base


def test_flat_glob_never_recurses(tmp_path):
    # list_patches(base) must not count the version subdir's files: the flat
    # set's law (doctor's check_runtime_pin shares this exact glob).
    base = _patchset(tmp_path / "patches4")
    (base / "v1.1.2").mkdir()
    (base / "a.patch").write_text("x\n")
    (base / "v1.1.2" / "b.patch").write_text("y\n")
    assert [p.name for p in ap.list_patches("hermes", base)] == ["a.patch"]
