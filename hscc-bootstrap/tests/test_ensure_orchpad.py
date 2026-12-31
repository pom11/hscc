"""ensure_orchpad: the orchpad package must exist in every live Hermes env (t_3680d6ba).

Hermetic: fake environment trees under tmp_path, a fake runner standing in for
both the probe subprocess and uv, so no interpreter is executed and nothing is
installed.
"""

from __future__ import annotations

import hashlib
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
    an install sets the target to the pin unless `fail_install`.

    Answers ONLY what the real tooling offers: the version probe
    (``install_orchpad._PROBE``) exits non-zero when the distribution is
    absent, and the existence probe (``ensure_orchpad._ABSENT_PROBE``)
    prints 'absent' for exactly that case (t_0f9ce3ca).
    """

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
        if argv[:3] == [argv[0], "-I", "-c"] and argv[3] == eo._ABSENT_PROBE:
            absent = self.state.get(argv[0]) is None
            return subprocess.CompletedProcess(
                argv, 0, "absent\n" if absent else "present\n", "")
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


# ── t_0f9ce3ca: an upgrade must actually reach the environments ─────────────


def test_environment_older_than_the_pin_is_updated_from_recorded(tmp_path):
    """The card's red-on-main case: 0.3.1 under a 0.3.2 pin gets the pinned
    ref, and the report names the version it was updated FROM so bootstrap's
    line can say it (the old main shipped the status but no from-version)."""
    old = _env(tmp_path, "i1", "e1")
    run = FakeRunner({str(old): "0.3.1"})
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    env = report["environments"][0]
    assert env["status"] == "installed"
    assert env["updated_from"] == "0.3.1"
    assert env["found"] == io.PIN_VERSION
    assert run.installs == [
        ["uv", "pip", "install", "--quiet", "--no-deps", "--python",
         str(old), io.PIN]]


def test_updated_from_is_none_for_a_missing_package(tmp_path):
    missing = _env(tmp_path, "i1", "e1")
    report = eo.ensure(tmp_path, apply=True,
                       run=FakeRunner({str(missing): None}), uv="uv")
    assert report["environments"][0]["updated_from"] is None


def test_only_the_outdated_environment_is_touched(tmp_path):
    current = _env(tmp_path, "i1", "e1")
    old = _env(tmp_path, "i1", "e2")
    run = FakeRunner({str(current): io.PIN_VERSION, str(old): "0.3.1"})
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in report["environments"]] == ["present",
                                                             "installed"]
    assert [c[c.index("--python") + 1] for c in run.installs] == [str(old)]


def _broken_probe_runner(presence):
    """Version probe: a FOREIGN error (broken metadata, not a missing
    package). Presence probe: whatever `presence` says ('absent' rc 0,
    'present' rc 0, or an rc-1 error). Any install call fails the test."""

    class Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, argv):
            self.calls.append(list(argv))
            if argv[:3] == [argv[0], "-I", "-c"]:
                if presence is None:
                    return subprocess.CompletedProcess(
                        argv, 1, "",
                        "OSError: <...>.dist-info/METADATA: broken record")
                return subprocess.CompletedProcess(argv, 0, f"{presence}\n", "")
            raise AssertionError(f"install fired on an unreadable target: {argv}")

    return Runner()


def test_unreadable_version_is_reported_never_installed_over(tmp_path):
    """Both honest shapes of 'cannot be read': the existence probe itself
    errors (environment broken), and the package is present but its version
    probe died (metadata corrupt). Neither may see an install (card item 3)."""
    for presence in (None, "present"):
        broken = _env(tmp_path, f"i{presence}", "e1")
        run = _broken_probe_runner(presence)
        report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
        matches = [e for e in report["environments"]
                   if e["python"] == str(broken)]
        assert len(matches) == 1
        env = matches[0]
        assert env["status"] == "unreadable", presence
        assert "nothing was installed over it" in env["note"]
        # A report, not a failure: ok stays True, same contract as `missing`
        # in a report-only pass (ensure() docstring).
        assert report["ok"] is True


def test_unreadable_never_blocks_the_other_environments(tmp_path):
    good = _env(tmp_path, "i1", "e1")
    broken = _env(tmp_path, "i1", "e2")

    class Runner:
        def __init__(self):
            self.state = {str(good): "0.3.1"}
            self.calls = []

        def __call__(self, argv):
            self.calls.append(list(argv))
            if argv[:3] == [argv[0], "-I", "-c"] and argv[3] == io._PROBE:
                if argv[0] == str(broken):
                    return subprocess.CompletedProcess(
                        argv, 1, "", "OSError: broken record")
                version = self.state.get(argv[0])
                if version is None:
                    return subprocess.CompletedProcess(argv, 1, "", "gone")
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"version": version, "local": False}),
                    "")
            if argv[:3] == [argv[0], "-I", "-c"] and argv[3] == eo._ABSENT_PROBE:
                if argv[0] == str(broken):
                    return subprocess.CompletedProcess(
                        argv, 1, "", "OSError: broken record")
                return subprocess.CompletedProcess(argv, 0, "absent\n", "")
            if "install" in argv:
                self.state[argv[argv.index("--python") + 1]] = io.PIN_VERSION
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

    run = Runner()
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [e["status"] for e in report["environments"]] == ["installed",
                                                             "unreadable"]
    assert report["ok"] is True
    assert [c[c.index("--python") + 1] for c in
            [c for c in run.calls if "install" in c]] == [str(good)]


# ── the live install itself can carry the test-environment marker ───────────


def _live_install(home: Path, env: str = "live", *, marked: bool = True) -> Path:
    """The shape of a real managed install: a published launcher, facts.json
    naming the environment, and the marker Hermes leaves after its own tests."""
    checkout = home / "hermes-agent"
    (checkout / ".hermes" / "bin").mkdir(parents=True)
    (checkout / ".hermes" / "bin" / "hermes").write_text("#!/bin/sh\n")
    key = hashlib.sha256(str(checkout.resolve()).encode()).hexdigest()[:16]
    py = _env(home, key, env)
    (py.parents[1] / "pyvenv.cfg").write_text("home = bin\n")
    root = home / "installs" / key
    (root / "facts.json").write_text(json.dumps(
        {"packages": {"venv": {"environment": str(py.parents[1])}}, "schema": 1}))
    if marked:
        (root / "test-environment").mkdir()
    return py


def test_marked_live_install_is_updated(tmp_path):
    """The measured defect: the live install carried the marker, the sweep saw
    only the runtime venv, and the chats stayed on 0.3.1."""
    live = _live_install(tmp_path)
    other = _env(tmp_path, "scratch", "e1")
    (tmp_path / "installs" / "scratch" / "test-environment").mkdir()
    runtime = _runtime(tmp_path)
    run = FakeRunner({str(live): "0.3.1", str(other): "0.3.1",
                      str(runtime): io.PIN_VERSION})
    report = eo.ensure(tmp_path, apply=True, run=run, uv="uv")
    assert [(e["python"], e["status"]) for e in report["environments"]] == [
        (str(live), "installed"), (str(runtime), "present")]
    assert [c[c.index("--python") + 1] for c in run.installs] == [str(live)]


def test_unmarked_live_install_is_listed_once(tmp_path):
    live = _live_install(tmp_path, marked=False)
    assert eo.targets(tmp_path) == [live]


def test_venvs_sharing_one_base_interpreter_stay_separate(tmp_path):
    """Every venv's bin/python links to the same base python: comparing the
    resolved FILE would drop the runtime venv as a duplicate."""
    base = tmp_path / "base-python"
    base.write_text("")
    live, runtime = _live_install(tmp_path), _runtime(tmp_path)
    for py in (live, runtime):
        py.unlink()
        py.symlink_to(base)
    assert eo.targets(tmp_path) == [live, runtime]
