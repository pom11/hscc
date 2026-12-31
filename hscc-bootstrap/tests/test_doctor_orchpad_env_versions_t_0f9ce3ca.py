"""doctor_orchpad's environment-version posture (card t_0f9ce3ca).

The row's old half (plugin files + plugins.enabled on orchestrator profiles)
stayed green through the measured 2.26.1 defect: a pin bump reached the
command-line venv while every managed environment the gateway loads kept the
old orchpad. These tests pin the new half: a behind/missing/unreadable
environment turns the row WARN with the bootstrap fix, a current fleet stays
green, and the verdict is taken through the injected `run` seam only — no
real interpreter is exec'd, no real ~/.hermes is read.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import doctor_orchpad as dov
import install_orchpad as io

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _env(home: Path, install: str, env: str) -> Path:
    py = home / "installs" / install / "environments" / env / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    return py


def _runner(state: dict[str, str | None]):
    """Only what real importlib.metadata offers (same shape as
    test_ensure_orchpad.FakeRunner): the version probe fails when absent,
    and the existence probe prints 'absent' for exactly that case."""

    def run(argv):
        if argv[:3] == [argv[0], "-I", "-c"] and argv[3] == io._PROBE:
            version = state.get(argv[0])
            if version is None:
                return subprocess.CompletedProcess(argv, 1, "", "gone")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"version": version, "local": False}), "")
        if argv[:3] == [argv[0], "-I", "-c"]:
            absent = state.get(argv[0]) is None
            return subprocess.CompletedProcess(
                argv, 0, "absent\n" if absent else "present\n", "")
        raise AssertionError(f"row must not install/exec: {argv}")

    return run


def _check(root: Path, run):
    return dov.doctor_check(hermes_home=str(root), main_name="gen", run=run)


def test_environment_older_than_the_pin_warns(tmp_path):
    old = _env(tmp_path, "i1", "e1")
    _env(tmp_path, "i1", "e2")
    row = _check(tmp_path, _runner({str(old): "0.3.1",
                                    str(tmp_path / "installs" / "i1" / "environments"
                                         / "e2" / "venv" / "bin" / "python"): io.PIN_VERSION}))
    assert row["ok"] is False and row["fatal"] is False
    assert "behind the orchpad pin 0.3.2" in row["detail"]
    assert "@ 0.3.1" in row["detail"]
    assert "Re-run bootstrap" in row["fix"]
    assert "ensure_orchpad.py --hermes-home" in row["fix"]


def test_missing_environment_warns_as_behind(tmp_path):
    py = _env(tmp_path, "i1", "e1")
    row = _check(tmp_path, _runner({str(py): None}))
    assert row["ok"] is False
    assert "@ missing" in row["detail"]


def test_unreadable_environment_warns_and_says_so(tmp_path):
    py = _env(tmp_path, "i1", "e1")

    def run(argv):
        if argv[:3] == [argv[0], "-I", "-c"]:
            return subprocess.CompletedProcess(argv, 1, "", "OSError: broken")
        raise AssertionError(argv)

    row = _check(tmp_path, run)
    assert row["ok"] is False
    assert "could not be read" in row["detail"]


def test_all_current_is_green_detail_unchanged_for_plugins(tmp_path):
    a = _env(tmp_path, "i1", "e1")
    row = _check(tmp_path, _runner({str(a): io.PIN_VERSION}))
    assert row["ok"] is True
    # No orchestrator profiles exist: the pre-t_0f9ce3ca green wording holds.
    assert row["detail"] == "no orchestrator profiles found — nothing to verify"


def test_plugin_finding_still_survives_alongside_the_env_finding(tmp_path):
    old = _env(tmp_path, "i1", "e1")
    (tmp_path / "profiles" / "gen").mkdir(parents=True)
    row = _check(tmp_path, _runner({str(old): "0.3.1"}))
    assert row["ok"] is False
    assert "missing the orchpad plugin: gen" in row["detail"]
    assert "behind the orchpad pin" in row["detail"]
    # Both fixes ride along.
    assert "orchpad-hermes" in row["fix"] and "ensure_orchpad.py" in row["fix"]


def test_a_real_doctor_run_passes_no_runner(tmp_path, monkeypatch):
    """`hscc doctor` calls the row without `run=`: it must use the sweep's own
    runner, not call None."""
    import ensure_orchpad

    old = _env(tmp_path, "i1", "e1")
    monkeypatch.setattr(ensure_orchpad, "_run", _runner({str(old): "0.3.1"}))
    row = dov.doctor_check(hermes_home=str(tmp_path), main_name="gen")
    assert row["ok"] is False
    assert "@ 0.3.1" in row["detail"]
