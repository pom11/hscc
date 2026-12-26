"""F3 (AUDIT-sparkrun-contract): the bridge's venv-python resolution is
PATH-independent, because it IS the daemon's resolver (t_0b513ec5).

WHAT THIS PINS. ``sparkrun_bridge._sparkrun_venv_python`` used to be a
second, private copy of a resolution the daemon had already fixed centrally:
``shutil.which("sparkrun")`` + a shebang read. That lookup is only correct
while the calling PATH contains ``~/.local/bin`` — a launchd-supervised
service PATH does not (measured live for the daemon side in
t_b543e530: ``PATH=.../hermes-agent/venv/bin:/opt/homebrew/bin:~/bin:
/usr/local/bin:...``, no ``~/.local/bin``, CLI actually lives in the
missing dir). Every ``clusterlib.ssh_cmd -> sparkrun_bridge.remote_cmd``
call then degraded to ``{ok: False, code: 127, "sparkrun not on PATH"}``
and the fleet read looked unreachable, not broken. The daemon leg of this
same audit class ships an acceptance-level static repro
(hscc_daemon/tests/test_sparkrun_resolution.py); the bridge copy had no
test at all, which is how the duplicate survived the central fix.

The fix is a DELEGATION: the bridge resolves through
``hscc_daemon.sparkrun_bin`` (via the ``daemon_path`` peer seam, the
t_7e02a484 mechanism every daemon-backed tool here uses). So the pin that
matters is PARITY: under the rigged service PATH the bridge and
``sparkrun_bin.sparkrun_venv_python()`` answer the same thing, and the
daemon's guarantees — candidate list, PATH-wins-when-healthy, env-shebang
sibling-before-PATH, ``HSCC_SPARKRUN_BIN`` override — hold for the bridge
callers (remote_cmd, the proxy.yaml write path) for free.

HYGIENE (card rule): every PATH/HOME mutation is a ``monkeypatch.setenv``
— restored per test, never visible to a sibling. Nothing here execs:
resolution is a pure filesystem read, and the suite's sparkrun fence stays
as advertised. ``sparkrun_bin`` caches resolution daemon-side, so the
fixture resets it around every test and a cached answer can never leak.
"""

import os
import stat
from pathlib import Path

import pytest

import daemon_path as dp
import sparkrun_bridge as sb


@pytest.fixture
def service_home(tmp_path, monkeypatch):
    """A fresh HOME + a service-shaped PATH that OMITS ~/.local/bin.

    This is the launchd posture of t_b543e530 rigged in tmp: PATH points at
    one empty directory, so ANY PATH-only lookup (the old bridge code) finds
    nothing, while the filesystem candidate list still reaches
    ``<home>/.local/bin/sparkrun``. HOME/USERPROFILE move together (the
    suite's seal posture), HSCC_SPARKRUN_BIN is dropped so no ambient
    override pretends to be the result, and the daemon resolver's cache is
    cleared on entry AND exit.
    """
    home = tmp_path / "home"
    home.mkdir()
    service_path = tmp_path / "service-path"  # exists, empty: a real PATH with no sparkrun
    service_path.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PATH", str(service_path))
    monkeypatch.delenv("HSCC_SPARKRUN_BIN", raising=False)
    sbm = dp.daemon_module("sparkrun_bin")
    sbm.reset_cache()
    yield home
    sbm.reset_cache()


def _fake_cli(directory, *, shebang_body=None, name="sparkrun", interp_name="python3.13"):
    """Write a console-script-shaped fake CLI + its venv interpreter.

    Returns (cli_path, interp_path). Pure file creation — nothing execs.
    """
    directory.mkdir(parents=True, exist_ok=True)
    interp = directory / interp_name
    interp.write_text("#!/bin/sh\nexit 0\n")
    interp.chmod(interp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    cli = directory / name
    cli.write_text(shebang_body(str(interp)) if shebang_body
                   else f"#!{interp}\nprint('fake sparkrun')\n")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return cli, interp


class TestServicePathRepro:
    """The F3 repro itself: CLI at ~/.local/bin, PATH omits it."""

    def test_bridge_resolves_under_service_path(self, service_home):
        _, interp = _fake_cli(service_home / ".local" / "bin")
        assert sb._sparkrun_venv_python() == str(interp)

    def test_parity_with_the_daemon_resolver(self, service_home):
        """The acceptance line: same box, same env, SAME answer."""
        _fake_cli(service_home / ".local" / "bin")
        sbm = dp.daemon_module("sparkrun_bin")
        assert sb._sparkrun_venv_python() == sbm.sparkrun_venv_python()
        assert sb._sparkrun_venv_python() is not None

    def test_env_form_shebang_resolves_the_venv_sibling_not_host_python(
        self, service_home, tmp_path
    ):
        """``#!/usr/bin/env python3`` used to resolve to NOTHING on the old
        code (the whole shebang string failed its existence check) — and a
        naive fix would take the service PATH's ``python3``, which is the
        Hermes/host python and cannot ``import sparkrun``. The daemon
        resolver returns the CLI's own bin/ sibling FIRST.
        """
        venv_bin = service_home / ".local" / "bin"
        host_bin = tmp_path / "service-path"  # the PATH the service sees
        _, _ = _fake_cli(venv_bin, name="sparkrun", interp_name="python3")
        # A DIFFERENT python3 on PATH — if PATH were consulted it wins and
        # the sibling assertion below goes red.
        host_py, _ = _fake_cli(host_bin, name="python3")  # dummy content
        cli = venv_bin / "sparkrun"
        cli.write_text("#!/usr/bin/env python3 -u\nprint('fake sparkrun')\n")
        del host_py  # never resolved — that IS the assertion
        got = sb._sparkrun_venv_python()
        assert got == str(venv_bin / "python3")

    def test_truly_absent_sparkrun_still_reports_none(self, service_home):
        """The candidate list is a fallback, not a fabrication: an empty
        HOME + PATH with nothing in it stays None (and remote_cmd fails
        open with the 127 shape, below)."""
        assert sb._sparkrun_venv_python() is None


class TestPathAndOverrideStillWin:
    """Delegation must not change the answers a healthy environment got."""

    def test_a_path_resolvable_cli_still_wins(self, service_home, tmp_path, monkeypatch):
        other = tmp_path / "operator-bin"
        _, interp = _fake_cli(other)
        monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
        assert sb._sparkrun_venv_python() == str(interp)

    def test_hscc_sparkrun_bin_override_now_governs_the_bridge(
        self, service_home, tmp_path, monkeypatch
    ):
        """The dedup BONUS: the daemon's hermetic seam
        (hscc_daemon/tests/conftest.py::_hermetic_sparkrun_resolution)
        pins HSCC_SPARKRUN_BIN per test; on the old bridge that pin was
        invisible and only the argv fence protected the operator's CLI."""
        pinned, _ = _fake_cli(tmp_path / "pinned-bin", name="sparkrun")
        # A decoy on the candidate path the resolver would pick unpinned:
        _, decoy = _fake_cli(service_home / ".local" / "bin")
        monkeypatch.setenv("HSCC_SPARKRUN_BIN", str(pinned))
        got = sb._sparkrun_venv_python()
        assert got is not None and got != str(decoy)

    def test_unusable_override_reports_none(self, service_home, tmp_path, monkeypatch):
        """An override naming a non-file resolves to None — pin or nothing,
        never a silent fall-through to a different CLI."""
        _fake_cli(service_home / ".local" / "bin")
        monkeypatch.setenv("HSCC_SPARKRUN_BIN", str(tmp_path / "nope" / "sparkrun"))
        assert sb._sparkrun_venv_python() is None


class TestDegradeShapeUnchanged:
    """Consumers (clusterlib ssh_cmd, discovery, heal, debug) read the dict
    shape, not the wording — the shape and code 127 must survive the port."""

    def test_remote_cmd_unreachable_still_fails_open_127(self, service_home):
        out = sb.remote_cmd("192.0.2.1", "uptime")
        assert out["ok"] is False and out["code"] == 127
        assert out["stdout"] == "" and out["stderr"]

    def test_run_venv_script_raises_the_named_absence(self, service_home):
        with pytest.raises(FileNotFoundError) as ei:
            sb._run_venv_script("{}", "direct")
        assert "not resolvable" in str(ei.value)


class TestNoSecondResolverSurvives:
    """Dedup is only done if nothing re-grows a private copy. Source pin,
    the idiom test_sparkrun_write_path.py already uses for this module."""

    def test_bridge_carries_no_path_only_lookup(self):
        src = Path(sb.__file__).read_text()
        assert "shutil.which" not in src
        # and the delegation is real, not a comment:
        assert 'dp.daemon_module("sparkrun_bin")' in src
        assert "sparkrun_venv_python()" in src  # (also pinned by test_sparkrun_write_path)
