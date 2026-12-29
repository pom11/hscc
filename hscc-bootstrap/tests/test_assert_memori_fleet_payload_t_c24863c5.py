"""F1/F2 (AUDIT-memori-plugin, 1057): the plugin-copy assert must see FLEET-WIDE staleness.

F1 measured 66/66 deployed copies a stale Dec-16 snapshot while main carried
two landed fixes; F2 is WHY nothing surfaced it: ``assert_plugin_copy``
compared profile→root only, so consistent fleet-wide staleness returns
("ok", "N .py files identical"). These repros re-create F1's exact shape —
root and profile byte-identical, payload source newer — and pin that the
assert now names it ``payload-stale``, that an unresolvable payload source
says so in the detail (the blind spot must be visible, never silently
assumed covered), and that the default source resolution mirrors
install_payload.py (REPO_ROOT env > the bootstrap dir's parent).

Hermetic like the rest of the dir: tmp_path trees only; the FakeRunner keeps
every probe hermetic; no live home, no db.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assert_memori_fleet as amf  # noqa: E402


def _plugin(base: Path, rel: str, files: dict[str, str]):
    base = base / rel / amf.PLUGIN
    for name, content in files.items():
        f = base / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    return base


def _payload(plugin_dir: Path, files: dict[str, str]):
    """Files under a PAYLOAD dir addressed directly (F1/F2 compares the
    deployed root tree against <payload>/??.py — payload_source resolves to
    a memori_byodb/ dir itself)."""
    for name, content in files.items():
        f = plugin_dir / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    return plugin_dir


class FakeRunner:
    def __call__(self, argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "", "")


def _home(tmp_path, root_files, profile_files):
    home = tmp_path / "home"
    (home / "profiles" / "hscc-orch").mkdir(parents=True)
    cfg = {"memory": {"memory_enabled": True, "provider": "memori_byodb"}}
    (home / "profiles" / "hscc-orch" / "config.yaml").write_text(
        yaml.safe_dump(cfg, sort_keys=False))
    _plugin(home, "plugins", root_files)
    _plugin(home, "profiles/hscc-orch/plugins", profile_files)
    (home / "memori_byodb.db").write_bytes(b"db")
    return home


def _verify(home, source_root=None):
    return amf.verify(home, run=FakeRunner(), envs=["/p"],
                      payload_source=source_root)


# ── F2: the third comparison (payload source) ───────────────────────────────

def test_fleet_stale_copies_now_name_payload_stale(tmp_path):
    """F1's exact state: root == profile, BOTH stale vs the payload source.
    The old two-way compare returned ok; the audit's claim was that this
    passes green — these two asserts are the repro and its inversion."""
    stale = {"__init__.py": "DEC-16\n", "local_augmentation.py": "OLD\n"}
    home = _home(tmp_path, stale, dict(stale))
    src = _payload(tmp_path / "repo" / amf.PLUGIN,
                   {"__init__.py": "DEC-16\n",
                    "local_augmentation.py": "FIXED #1036\n"})
    rep = _verify(home, source_root=src)
    st = rep["profiles"]["hscc-orch"]["plugin-copy"]
    assert st["status"] == "payload-stale", st
    assert "local_augmentation.py" in st["detail"]
    assert any("profile=hscc-orch assert=plugin-copy" in f
               for f in rep["failures"]), rep["failures"]
    assert not rep["ok"]


def test_deployed_tree_matching_payload_is_ok(tmp_path):
    home = _home(tmp_path, {"__init__.py": "X\n"}, {"__init__.py": "X\n"})
    src = _payload(tmp_path / "repo" / amf.PLUGIN, {"__init__.py": "X\n"})
    rep = _verify(home, source_root=src)
    assert rep["profiles"]["hscc-orch"]["plugin-copy"]["status"] == "ok"
    assert rep["ok"], rep["failures"]


def test_tests_dir_is_not_drift(tmp_path):
    """install_payload strips tests/ from the deployed copy — a payload tree
    carrying tests must never read as deployed drift."""
    home = _home(tmp_path, {"__init__.py": "X\n"}, {"__init__.py": "X\n"})
    src = _payload(tmp_path / "repo" / amf.PLUGIN,
                   {"__init__.py": "X\n", "tests/test_x.py": "T\n"})
    rep = _verify(home, source_root=src)
    assert rep["profiles"]["hscc-orch"]["plugin-copy"]["status"] == "ok"


def test_source_profile_drift_still_wins(tmp_path):
    """The pre-existing profile→root compare keeps its exact semantics; the
    payload compare is additive and only runs once copies agree."""
    home = _home(tmp_path, {"__init__.py": "A\n"}, {"__init__.py": "B\n"})
    src = _payload(tmp_path / "repo" / amf.PLUGIN, {"__init__.py": "A\n"})
    rep = _verify(home, source_root=src)
    st = rep["profiles"]["hscc-orch"]["plugin-copy"]
    assert st["status"] == "drift" and "__init__.py" in st["detail"]


def test_absent_payload_source_is_named_in_detail(tmp_path):
    """No payload tree => the third comparison CANNOT run. The blind spot
    must be visible in the detail — never a bare 'ok' that silently claims
    full coverage."""
    home = _home(tmp_path, {"__init__.py": "A\n"}, {"__init__.py": "A\n"})
    rep = _verify(home, source_root=tmp_path / "absent-repo")
    st = rep["profiles"]["hscc-orch"]["plugin-copy"]
    assert st["status"] == "ok"                      # no false failure
    assert "payload-source-absent" in st["detail"]   # but NOT silently ok


# ── F1: production actually resolves a source root the way install_payload does

def test_default_source_is_repo_root(tmp_path, monkeypatch):
    """At runtime the assert must find the payload tree by default, via the
    SAME resolution install_payload.py uses: REPO_ROOT env > this bootstrap
    dir's parent. (F1 shipped precisely because nothing in the memori
    surface even looked at the repo.)"""
    monkeypatch.setenv("REPO_ROOT", str(tmp_path / "envrepo"))
    assert amf._default_payload_source() == tmp_path / "envrepo" / amf.PLUGIN
    monkeypatch.delenv("REPO_ROOT", raising=False)
    boot_dir = Path(amf.__file__).resolve().parents[0]
    assert amf._default_payload_source() == boot_dir.parent / amf.PLUGIN


def test_main_passes_resolved_source(monkeypatch, tmp_path):
    """An explicit --payload-source reaches verify(), and an explicit
    HERMES-style default is used when the flag is absent."""
    seen = {}

    def fake_verify(home, **kw):
        seen.update(kw)
        return {"ok": True, "failures": []}

    monkeypatch.delenv("REPO_ROOT", raising=False)
    monkeypatch.setattr(amf, "verify", fake_verify)
    rc = amf.main(["--hermes-home", str(tmp_path)])
    assert rc == 0
    assert seen["payload_source"] == amf._default_payload_source()
    assert seen["payload_source"].name == amf.PLUGIN


def test_bootstrap_hands_over_the_plugin_dir_not_the_repo_root():
    """The assert hashes every .py under --payload-source. Given the repo root
    it would report the whole repo as stale on every healthy install."""
    text = (Path(__file__).resolve().parents[1] / "bootstrap.sh").read_text()
    passed = [ln.split("--payload-source", 1)[1] for ln in text.splitlines()
              if "--payload-source" in ln]
    assert len(passed) == 2, passed
    assert all("$REPO_ROOT/" + amf.PLUGIN in arg for arg in passed), passed
