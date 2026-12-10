"""Bootstrap wiring for the memori curation pair on <main> (t_75175f60).

The curation tools register on the main orchestrator only, and the gate
resolves <main> through the sibling ``hscc-roles/main_orch.py`` — so the
main home's plugin tree must carry ``memori_byodb`` + ``hscc-roles`` as
siblings. These tests pin the check and the CLI door on FIXTURE trees
only — never a live ``~/.hermes`` or ``~/.hscc``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import install_payload as ip

SCRIPT = str(Path(ip.__file__).resolve())


def _main_tree(root, main="general", *, pair=True):
    pdir = root / "plugins"
    (pdir.parent / "profiles" / main / "plugins").mkdir(parents=True)
    target = pdir.parent / "profiles" / main / "plugins"
    if pair:
        (target / "memori_byodb").mkdir()
        (target / "hscc-roles").mkdir()
    return target


def test_curation_pair_ships_in_the_default_payload():
    # The install that wires the main's toolset carries both dirs by the
    # DEFAULT_PAYLOAD roster — the gate's siblings must be deployed, not
    # assumed.
    assert set(ip.CURATION_REQUIRED_DIRS) <= set(ip.DEFAULT_PAYLOAD)


def test_wiring_ok_only_with_both_siblings(tmp_path):
    target = _main_tree(tmp_path)
    assert ip.memori_curation_wiring(target) == {
        "required": ["memori_byodb", "hscc-roles"],
        "present": {"memori_byodb": True, "hscc-roles": True},
        "ok": True,
    }
    (target / "hscc-roles").rmdir()
    res = ip.memori_curation_wiring(target)
    assert res["ok"] is False
    assert res["present"] == {"memori_byodb": True, "hscc-roles": False}


def test_missing_tree_is_not_ok(tmp_path):
    res = ip.memori_curation_wiring(tmp_path / "nowhere")
    assert res["ok"] is False


def _run_check(root, main="general"):
    import os
    env = {**os.environ,
           "PLUGINS": str(root / "plugins"),
           "HSCC_DIR": str(_hscc_fixture(root, main))}
    return subprocess.run([sys.executable, SCRIPT, "--check-curation"],
                          capture_output=True, text=True, env=env)


def _hscc_fixture(root, main):
    hscc = root / "hscc"
    hscc.mkdir(exist_ok=True)
    (hscc / "main-orchestrator.json").write_text(
        json.dumps({"name": main}), encoding="utf-8")
    return hscc


def test_check_curation_cli_zero_on_complete_tree(tmp_path):
    _main_tree(tmp_path)
    res = _run_check(tmp_path)
    assert res.returncode == 0, res.stderr
    doc = json.loads(res.stdout)
    assert doc["ok"] is True and doc["profile"] == "general"


def test_check_curation_cli_four_when_incomplete(tmp_path):
    root = tmp_path
    (root / "plugins" / "profiles" / "general" / "plugins" /
     "memori_byodb").mkdir(parents=True)  # hscc-roles deliberately absent
    res = _run_check(root)
    assert res.returncode == 4, res.stdout + res.stderr
    doc = json.loads(res.stdout)
    assert doc["ok"] is False


def test_install_main_payload_summary_reports_curation(tmp_path, monkeypatch):
    # A main-only pass with a fixture repo/report: the summary of the step
    # that installs the main's toolset must also PROVE the curation pair.
    repo = tmp_path / "repo"
    for name in ip.CURATION_REQUIRED_DIRS:
        (repo / name).mkdir(parents=True)
        (repo / name / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    target = _main_tree(tmp_path)
    monkeypatch.setattr(ip, "main_profile_name", lambda hscc_dir=None: "general")
    summary = ip.install_main_payload(repo, tmp_path / "plugins" / ".." / "plugins",
                                      list(ip.CURATION_REQUIRED_DIRS), ts="T")
    assert summary.get("skipped") is not True, summary
    assert summary["profile"] == "general"
    assert summary["curation"]["ok"] is True, summary["curation"]
    assert (target / "memori_byodb" / "__init__.py").is_file()
