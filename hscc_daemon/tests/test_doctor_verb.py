"""`hscc doctor` — the preflight verb (RT-2 card t_5fb4db31).

The defect: the doctor existed for months but only bootstrap.sh called it, so
``hscc doctor`` died on ``Unknown command: doctor``. The verb must ALSO run
doctor.py under the HERMES venv python: two doctor rows read Hermes' kanban
library through ``autodown.board_db_paths``, and under any other interpreter
(brew python3) that import fails, the seam fails CLOSED to ``{}``, and the two
rows print UNCHECKED — an invocation artifact, not fleet state. So "which
python" is not an implementation detail of this verb; it IS the verb.

All seams are offline: the bootstrap-dir locator is pointed at fabricated
tmp roots, ``hermes_python.hermes_venv_python`` is patched, and
``subprocess.run`` is stubbed — nothing here ever execs an interpreter, reads
the operator's ``~/.hermes``, or touches a board DB.
"""
import inspect
import io
import re
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

import pytest

import hscc_daemon.hscc as h
import hscc_daemon.hermes_python as hp


@pytest.fixture(autouse=True)
def _isolated_resolver(tmp_path, monkeypatch):
    """No live-state reads: env override unset, plugins fallback sandboxed —
    the same seal test_bootstrap_verb.py uses, so a resolver slip can never
    reach the operator's live ~/.hermes."""
    monkeypatch.delenv("HSCC_BOOTSTRAP_SH", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty-hermes"))


@pytest.fixture
def boot_dir(tmp_path):
    """A fabricated bootstrap dir carrying BOTH files the verb resolves."""
    d = tmp_path / "hscc-bootstrap"
    d.mkdir()
    (d / "bootstrap.sh").write_text("#!/bin/sh\nexit 0\n")
    (d / "doctor.py").write_text("print('doctor ran')\n")
    return d


class _Recorder:
    """Stub for subprocess.run: records argv/env, returns a fixed rc."""

    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, env=None, **kw):
        self.calls.append((list(argv), env))
        return type("R", (), {"returncode": self.rc})()


# ── the verb EXISTS on every surface the dispatcher promises ────────────────
# test_unknown_command_hint.py pins TOP_LEVEL_COMMANDS as the exact complement
# of the dispatch table and COMMAND_HELP; these pins name THIS verb so a
# regression says "doctor", not a set-difference no one can read.

def test_doctor_is_dispatched():
    src = inspect.getsource(h.main)
    assert re.search(r'if cmd == "doctor":', src), "main() lost the doctor branch"


def test_doctor_is_advertised_and_documented():
    assert "doctor" in h.TOP_LEVEL_COMMANDS
    assert "doctor" in h.COMMAND_HELP


def test_doctor_help_intercepts_before_any_spawn(monkeypatch):
    """`hscc doctor -h` prints COMMAND_HELP and exits 0 WITHOUT spawning.

    doctor.py's live rows probe the fleet CLI, the service manager and the
    profile trees; a help token reaching the spawn would be the B10 class
    this CLI has repeatedly fenced (the reason `doctor` sits in
    DAEMON_COMMANDS at all)."""
    assert "doctor" in h.DAEMON_COMMANDS

    def _no_spawn(*a, **k):
        raise AssertionError(f"-h reached a spawn: {a!r}")

    monkeypatch.setattr(h.subprocess, "run", _no_spawn)
    monkeypatch.setattr(sys, "argv", ["hscc", "doctor", "--json", "-h"])
    out = io.StringIO()
    with pytest.raises(SystemExit) as e:
        with redirect_stdout(out):
            h.main()
    assert e.value.code == 0
    text = out.getvalue()
    assert text.startswith("hscc doctor")
    assert h.COMMAND_HELP["doctor"] in text


# ── the interpreter IS the verb ─────────────────────────────────────────────

def test_handle_doctor_spawns_under_the_resolved_hermes_python(monkeypatch,
                                                               boot_dir):
    calls = _Recorder()
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(hp, "hermes_venv_python",
                        lambda *a, **k: "/fake/hermes-venv/bin/python")
    monkeypatch.setattr(h, "_resolve_bootstrap_script", lambda *a: boot_dir / "bootstrap.sh")
    rc = h._handle_doctor(["--json"])
    assert rc == 0
    (argv, env), = calls.calls
    assert argv == ["/fake/hermes-venv/bin/python",
                    str(boot_dir / "doctor.py"), "--json"]
    # env inherited verbatim — HERMES_HOME/HSCC_DIR sandboxing survives.
    assert env is h.os.environ


def test_handle_doctor_default_tail_reads_sys_argv(monkeypatch, boot_dir):
    calls = _Recorder()
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(hp, "hermes_venv_python",
                        lambda *a, **k: "/fake/hermes-venv/bin/python")
    monkeypatch.setattr(h, "_resolve_bootstrap_script",
                        lambda *a: boot_dir / "bootstrap.sh")
    monkeypatch.setattr(sys, "argv", ["hscc", "doctor", "--home", "/tmp/h"])
    h._handle_doctor()
    (argv, _env), = calls.calls
    assert argv[2:] == ["--home", "/tmp/h"]


def test_child_rc_is_the_verbs_rc(monkeypatch, boot_dir):
    calls = _Recorder(rc=1)  # a red doctor is a red verb, never swallowed
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(hp, "hermes_venv_python",
                        lambda *a, **k: "/fake/hermes-venv/bin/python")
    monkeypatch.setattr(h, "_resolve_bootstrap_script",
                        lambda *a: boot_dir / "bootstrap.sh")
    assert h._handle_doctor([]) == 1


# ── fail closed, loudly, on every missing input ─────────────────────────────

def test_no_hermes_venv_refuses_instead_of_falling_back(monkeypatch, boot_dir):
    """None from the resolver must NOT become sys.executable.

    That fallback is the original defect re-dressed as a green run: the two
    kanban rows would print UNCHECKED and an operator would read fleet
    trouble where the only fault was the interpreter."""
    calls = _Recorder()
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(hp, "hermes_venv_python", lambda *a, **k: None)
    monkeypatch.setattr(h, "_resolve_bootstrap_script",
                        lambda *a: boot_dir / "bootstrap.sh")
    err = io.StringIO()
    with redirect_stderr(err):
        rc = h._handle_doctor(["--json"])
    assert rc == 1
    assert calls.calls == []
    msg = err.getvalue()
    assert "no Hermes venv python" in msg
    # names where it looked (describe_search), so the operator can see a
    # real venv was ruled out rather than never sought.
    assert "Searched:" in msg


def test_missing_bootstrap_tree_reports_and_exits_1(monkeypatch):
    calls = _Recorder()
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(h, "_resolve_bootstrap_script", lambda *a: None)
    err = io.StringIO()
    with redirect_stderr(err):
        assert h._handle_doctor([]) == 1
    assert "hscc-bootstrap not found" in err.getvalue()


def test_missing_doctor_py_reports_and_exits_1(monkeypatch, tmp_path):
    """bootstrap.sh resolves but its sibling doctor.py is gone: name the
    directory rather than exec a path that 404s inside the child."""
    d = tmp_path / "bootstrap-only"
    d.mkdir()
    (d / "bootstrap.sh").write_text("#!/bin/sh\nexit 0\n")
    calls = _Recorder()
    monkeypatch.setattr(h.subprocess, "run", calls)
    monkeypatch.setattr(h, "_resolve_bootstrap_script", lambda *a: d / "bootstrap.sh")
    err = io.StringIO()
    with redirect_stderr(err):
        assert h._handle_doctor([]) == 1
    assert "doctor.py not found" in err.getvalue()
    assert calls.calls == []


def test_resolver_swallows_never_hides_a_bootstrap_sibling_lookup():
    """_handle_doctor must reuse _resolve_bootstrap_script, not re-derive a
    path — one locator for the whole bootstrap tree (the reason the verb
    works from repo checkout, deployed plugins and a brew keg alike)."""
    src = inspect.getsource(h._handle_doctor)
    assert "_resolve_bootstrap_script" in src
    # doctor.py is taken as a SIBLING of the resolved bootstrap.sh:
    assert "script.parent" in src
    # ...and the interpreter comes from the shared resolver module:
    assert "hermes_venv_python" in src
