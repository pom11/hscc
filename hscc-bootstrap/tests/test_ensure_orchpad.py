"""ensure_orchpad: the orchpad package must exist in every live Hermes env (t_3680d6ba).

Hermetic: fake environment trees under tmp_path, a fake runner standing in for
both the probe subprocess and uv, so no interpreter is executed and nothing is
installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ensure_orchpad as eo  # noqa: E402
import install_orchpad as io  # noqa: E402

_OK = json.dumps({"version": io.PIN_VERSION, "local": False})


def _env(home: Path, install: str, env: str) -> Path:
    py = home / "installs" / install / "environments" / env / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    return py


def _runtime(home: Path) -> Path:
    py = home / "hermes-agent" / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    return py


class FakeRunner:
    """Probe answers from `state` (python path -> version str or None);
    an install sets the target to the pin unless `fail_install`."""

    def __init__(self, state: dict[str, str | None], fail_install: bool = False,
                 local: set[str] | None = None):
        self.state = dict(state)
        self.fail_install = fail_install
        self.local = set(local or ())
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[:3] == [argv[0], "-I", "-c"] and argv[3] == io._PROBE:
            version = self.state.get(argv[0])
            if version is None:
                return subprocess.CompletedProcess(argv, 1, "", "No module named orchpad")
            out = json.dumps({"version": version, "local": argv[0] in self.local})
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "install" in argv:
            if self.fail_install:
                return subprocess.CompletedProcess(argv, 1, "", "resolver said no")
            self.state[argv[argv.index("--python") + 1]] = io.PIN_VERSION
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @property
    def installs(self):
        return [c for c in self.calls if "install" in c]


def test_report_lists_seven_missing(tmp_path):
    envs = [_env(tmp_path, "i1", f"e{n}") for n in range(5)]
    envs += [_env(tmp_path, "i2", f"e{n}") for n in range(2)]
    run = FakeRunner({str(p): None for p in envs})
    report = eo.ensure(tmp_path, apply=False, run=run, uv="uv")
    assert [e["status"] for e in report["environments"]] == ["missing"] * 7
    assert [e["python"] for e in report["environments"]] == [str(p) for p in envs]
    assert report["ok"] is True
    assert run.installs == []


def test_runtime_venv_is_an_explicit_target(tmp_path):
    # The 2.5 lesson: installs/* globs do NOT cover hermes-agent/venv.
    managed = _env(tmp_path, "i1", "e1")
    runtime = _runtime(tmp_path)
    run = FakeRunner({str(managed): io.PIN_VERSION, str(runtime): None})
    report = eo.ensure(tmp_path, apply=False, run=run, uv="uv")
    assert [e["python"] for e in report["environments"]] == [str(managed), str(runtime)]
    assert report["environments"][1]["status"] == "missing"


def test_explicit_runtime_path_honoured_and_not_duplicated(tmp_path):
    runtime = _runtime(tmp_path)
    run = FakeRunner({str(runtime): io.PIN_VERSION})
    targets = eo.targets(tmp_path, runtime_python=str(runtime))
    assert targets == [runtime]  # passed explicitly AND resolved — one entry


def test_skips_hermes_test_installs(tmp_path):
    live = _env(tmp_path, "live", "e1")
    _env(tmp_path, "scratch", "e1")
    (tmp_path / "installs" / "scratch" / "test-environment").mkdir()
    run = FakeRunner({str(live): io.PIN_VERSION})
    assert eo.targets(tmp_path) == [live]


def test_apply_installs_pinned_ref_without_deps(tmp_path):
    present = _env(tmp_path, "i1", "e1")
    missing = _env(tmp_path, "i1", "e2")
    run = FakeRunner({str(present): io.PIN_VERSION, str(missing): None})
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in report["environments"]] == ["present", "installed"]
    assert run.installs == [
        ["uv", "pip", "install", "--quiet", "--no-deps", "--python",
         str(missing), io.PIN]]
    assert report["ok"] is True


def test_outdated_until_apply_then_pinned(tmp_path):
    old = _env(tmp_path, "i1", "e1")
    run = FakeRunner({str(old): "0.1.0"})
    report = eo.ensure(tmp_path, apply=False, run=run, uv="uv")
    assert report["environments"][0]["status"] == "outdated"
    assert run.installs == []
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert report["environments"][0]["status"] == "installed"
    assert report["environments"][0]["found"] == io.PIN_VERSION


def test_user_managed_checkout_never_touched(tmp_path):
    checkout = _env(tmp_path, "i1", "e1")
    run = FakeRunner({str(checkout): "0.1.0"}, local={str(checkout)})
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert report["environments"][0]["status"] == "user-managed"
    assert run.installs == []
    assert report["ok"] is True


def test_idempotent_second_run_is_a_no_op(tmp_path):
    a = _env(tmp_path, "i1", "e1")
    b = _env(tmp_path, "i1", "e2")
    run = FakeRunner({str(a): None, str(b): None})
    first = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in first["environments"]] == ["installed", "installed"]
    second = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in second["environments"]] == ["present", "present"]
    assert len(run.installs) == 2  # nothing added by the second pass


def test_failed_install_is_reported_not_hidden(tmp_path):
    _env(tmp_path, "i1", "e1")
    report = eo.ensure(tmp_path, apply=True,
                       run=FakeRunner({}, fail_install=True), uv="uv")
    assert report["ok"] is False
    assert report["environments"][0]["status"] == "failed"
    assert "resolver said no" in report["environments"][0]["error"]
