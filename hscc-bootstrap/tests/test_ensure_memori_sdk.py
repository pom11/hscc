"""ensure_memori_sdk: the memori SDK must exist in every Hermes-managed env (t_4b0e7956).

Hermetic: fake environment trees under tmp_path and a fake runner, so no
interpreter is probed and nothing is installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ensure_memori_sdk as ems  # noqa: E402


def _env(home: Path, install: str, env: str) -> Path:
    py = home / "installs" / install / "environments" / env / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    return py


def _record_launcher_env(home: Path, install: str, env: str) -> None:
    """Write the facts.json the launcher actually selects from (pm's
    ``_read_recorded_venv``): ``packages.venv.environment`` names the venv, and
    the venv carries the ``pyvenv.cfg`` that check insists on."""
    root = home / "installs" / install
    venv = root / "environments" / env / "venv"
    (venv / "pyvenv.cfg").parent.mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("home = bin\n")

    (root / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"environment": str(venv)}}, "schema": 1}),
        encoding="utf-8",
    )


class FakeRunner:
    def __init__(self, have: set[str], fail_install: bool = False):
        self.have = set(have)
        self.fail_install = fail_install
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[-2:] == ["-c", "import memori.embeddings"]:
            return subprocess.CompletedProcess(argv, 0 if argv[0] in self.have else 1, "", "")
        if "install" in argv:
            if self.fail_install:
                return subprocess.CompletedProcess(argv, 1, "", "resolver said no")
            self.have.add(argv[argv.index("--python") + 1] if "--python" in argv else argv[0])
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)


def test_finds_every_managed_environment(tmp_path):
    a = _env(tmp_path, "i1", "e1")
    b = _env(tmp_path, "i1", "e2")
    (tmp_path / "hermes-agent" / "venv" / "bin").mkdir(parents=True)
    assert ems.environments(tmp_path) == [a, b]


def test_skips_hermes_test_installs(tmp_path):
    live = _env(tmp_path, "live", "e1")
    _env(tmp_path, "scratch", "e1")
    (tmp_path / "installs" / "scratch" / "test-environment").mkdir()
    assert ems.environments(tmp_path) == [live]


def test_marker_without_a_launcher_record_stays_skipped(tmp_path):
    """The other half of the law: a marked install that facts.json never
    selected stays out — Hermes's own test runs must stay untouched."""
    _env(tmp_path, "scratch", "e1")
    (tmp_path / "installs" / "scratch" / "test-environment").mkdir()
    assert ems.environments(tmp_path) == []


def test_launcher_environment_survives_a_test_environment_marker(tmp_path):
    """Live incident (v1.0.8 cutover): the LIVE install carried a
    test-environment/ marker while facts.json still named a working env, the
    marker-blind filter emptied environments(), and gateway + every REPL
    reported 'Memori SDK dependency missing'. The law: the environment the
    launcher really selects — packages.venv.environment, the record pm's
    _read_recorded_venv follows — is returned marker-blind."""
    py = _env(tmp_path, "live", "e1")
    (tmp_path / "installs" / "live" / "test-environment").mkdir()
    _record_launcher_env(tmp_path, "live", "e1")
    assert ems.environments(tmp_path) == [py]


def test_marked_install_side_generations_stay_skipped(tmp_path):
    """On a marked install only the launcher's env passes — the other
    generations on the same install are Hermes's own test trees."""
    _env(tmp_path, "mixed", "e1")  # side generation, recorded is e2
    py = _env(tmp_path, "mixed", "e2")
    (tmp_path / "installs" / "mixed" / "test-environment").mkdir()
    _record_launcher_env(tmp_path, "mixed", "e2")
    assert ems.environments(tmp_path) == [py]


def test_report_only_never_installs(tmp_path):
    py = _env(tmp_path, "i1", "e1")
    run = FakeRunner(have=set())
    report = ems.ensure(tmp_path, apply=False, run=run, uv="uv")
    assert report["environments"] == [{"python": str(py), "status": "missing"}]
    assert not any("install" in c for c in run.calls)


def test_apply_installs_pinned_sdk_without_deps(tmp_path):
    present = _env(tmp_path, "i1", "e1")
    missing = _env(tmp_path, "i1", "e2")
    run = FakeRunner(have={str(present)})
    report = ems.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in report["environments"]] == ["present", "installed"]
    installs = [c for c in run.calls if "install" in c]
    assert installs == [["uv", "pip", "install", "--quiet", "--python", str(missing), "--no-deps", *ems.PINS]]
    assert report["ok"] is True


def test_failed_install_is_reported_not_hidden(tmp_path):
    _env(tmp_path, "i1", "e1")
    report = ems.ensure(tmp_path, apply=True, run=FakeRunner(have=set(), fail_install=True), uv="uv")
    assert report["ok"] is False
    assert report["environments"][0]["status"] == "failed"
    assert "resolver said no" in report["environments"][0]["error"]


def test_pins_keep_protobuf_out():
    """protobuf<6 (memori's pin) would downgrade Hermes's protobuf 6 and break
    google-api-core; the local BYODB path never imports it."""
    assert not any(p.startswith("protobuf") for p in ems.PINS)
    assert "memori==3.3.6" in ems.PINS
