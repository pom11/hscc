"""hscc_daemon.orchpad_overview — a thin, honest passthrough of orchpad's CLI.

The module owns exactly three decisions, each pinned here: the profiles-dir
resolver, where the ``orchpad`` binary is found, and the argv it is allowed to
run. The JSON body itself belongs to orchpad (O4) and is passed through
untouched — these tests seed a FAKE orchpad so no test depends on orchpad
being installed on the host.
"""

import json
import os
import stat
import sys

import pytest

from hscc_daemon import orchpad_overview as oo

_SEED = {"pads": [{"name": "alpha-orch", "path": "/p/alpha-orch/plugins/orchpad",
                   "boards": [{"id": "main", "items": 2}],
                   "stats": {"total": 2, "done": 1, "pending": 1}}],
        "stats": {"pads": 1, "total": 2}}


def _fake_orchpad(tmp_path, body_script):
    """A fake ``orchpad`` console script first on PATH; returns its dir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "orchpad"
    script.write_text("#!/bin/sh\n" + body_script)
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return str(bin_dir)


def test_run_overview_passes_orchpad_json_through(tmp_path, monkeypatch):
    fake_bin = _fake_orchpad(
        tmp_path,
        "printf '%s' '" + json.dumps(_SEED).replace("'", "'\\''") + "'\n")
    monkeypatch.setenv("PATH", fake_bin + os.pathsep + os.environ.get("PATH", ""))
    got = oo.run_overview(profiles_dir=str(tmp_path / "profiles"))
    assert got["ok"] is True
    assert got["pads"] == _SEED["pads"] and got["stats"] == _SEED["stats"]
    assert got["error"] is None
    assert "1 orchpad pad" in got["speak"] and "2 items" in got["speak"]


def test_run_overview_argv_is_the_read_only_show(tmp_path, monkeypatch):
    """REGRESSION: the only command this module may ever spawn is
    `show --all-under DIR --json --color never`. A mutating orchpad verb
    (check/begin/clear) reached through this surface would make the
    'read-only' claims of the tool and route false."""
    argv_file = tmp_path / "argv.txt"
    fake_bin = _fake_orchpad(
        tmp_path,
        f"printf '%s' \"$*\" > '{argv_file}'; printf '%s' '{{\"pads\":[],\"stats\":{{}}}}'\n")
    monkeypatch.setenv("PATH", fake_bin + os.pathsep + os.environ.get("PATH", ""))
    got = oo.run_overview(profiles_dir="/seed/profiles")
    assert got["ok"] is True
    assert argv_file.read_text() == \
        "show --all-under /seed/profiles --json --color never"


@pytest.mark.parametrize("body,rc,want", [
    ('echo "store error: no such pad" >&2; exit 2', 2, "exited 2"),
    ("echo 'not json at all'", 0, "unparsable"),
    ("printf '[1,2]'", 0, "not an object"),
])
def test_failures_are_reported_not_raised(tmp_path, monkeypatch, body, rc, want):
    fake_bin = _fake_orchpad(tmp_path, f"{body}\nexit {rc}\n")
    monkeypatch.setenv("PATH", fake_bin + os.pathsep + os.environ.get("PATH", ""))
    got = oo.run_overview(profiles_dir=str(tmp_path))
    assert got["ok"] is False
    assert want in got["error"]
    assert got["pads"] == [] and got["stats"] == {}
    assert got["speak"] == "Orchpad overview unavailable."


def test_timeout_is_reported(tmp_path, monkeypatch):
    fake_bin = _fake_orchpad(tmp_path, "sleep 5")
    monkeypatch.setenv("PATH", fake_bin + os.pathsep + os.environ.get("PATH", ""))
    got = oo.run_overview(profiles_dir=str(tmp_path), timeout_s=0.2)
    assert got["ok"] is False and "timed out" in got["error"]


def test_missing_binary_says_not_installed(tmp_path, monkeypatch):
    """Neither PATH nor a sibling of sys.executable has orchpad."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    got = oo.run_overview(profiles_dir=str(tmp_path))
    assert got["ok"] is False and "not installed" in got["error"]


def test_sibling_of_sys_executable_is_found(tmp_path, monkeypatch):
    """hscc installs orchpad INTO the Hermes venv; a session whose venv bin is
    off PATH must still find it next to its own interpreter."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    script = venv_bin / "orchpad"
    script.write_text("#!/bin/sh\nprintf '%s' '{\"pads\":[],\"stats\":{}}'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(sys, "executable", str(venv_bin / "python"))
    got = oo.run_overview(profiles_dir=str(tmp_path))
    assert got["ok"] is True and got["orchpad_bin"] == str(script)


@pytest.mark.parametrize("hermes_home,want_suffix", [
    ("/root/.hermes/profiles/main-orch", os.path.join("/root/.hermes", "profiles")),
    ("/root/.hermes", os.path.join("/root/.hermes", "profiles")),
    ("/custom/home", os.path.join("/custom/home", "profiles")),
])
def test_default_profiles_dir_resolver(monkeypatch, hermes_home, want_suffix):
    """Same unwind rule as doctor_orchpad._hermes_root: a profile home steps
    out of profiles/<name>; any other home is taken as the hermes root."""
    monkeypatch.setenv("HERMES_HOME", hermes_home)
    assert oo.default_profiles_dir() == want_suffix
