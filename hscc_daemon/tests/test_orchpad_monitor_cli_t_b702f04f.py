"""t_b702f04f — `hscc orchpad monitor [--live]` is a door, not a second surface.

The card's acceptance, each half a class here:

* REGISTERED like every monitor-family command: TOP_LEVEL_COMMANDS,
  COMMAND_HELP, the primary `hscc --help` banner, and a real dispatch branch
  in main() — the four mirrors the unknown-command / F5 / surface-coverage
  gates cross-check (this file re-pins them so a deletion here reddens THIS
  card's test, not only the parity gates).
* THIN: no formatting engine, no pad parsing, no state of its own. Pinned by
  a source guard — the only pad/binary knowledge it may hold is the IMPORTED
  resolver from ``orchpad_overview`` (the mechanism behind
  ``GET /v1/orchpad/overview``), so a hard-coded path or a re-implemented
  resolver fails the guard.
* LIVE vs one-shot follows the monitor family: default = ONE frame via
  ``orchpad show --all-under <dir>``; ``--live`` = the ``orchpad watch`` loop.
  Asserted on the exact child argv, with the pad root resolved from a SEALED
  HERMES_HOME (the real ladder, not a stubbed default).
* MISSING BINARY: a clear, actionable stderr line and a non-zero exit —
  never a stack trace, never a silent success.

Address doctrine: no real pad, no real orchpad process — ``subprocess.run``
is captured, and the only "pad root" is a fictional path under the tmp home.
"""

import io
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout

import pytest

import hscc_daemon.hscc as unified
import hscc_daemon.orchpad_cli as oc
import hscc_daemon.orchpad_overview as overview

# ── registration (the four mirrors) ────────────────────────────────────────


class TestRegistration:
    def test_listed_on_the_hint_surface(self):
        assert "orchpad" in unified.TOP_LEVEL_COMMANDS

    def test_command_help_entry_names_the_verb(self):
        entry = unified.COMMAND_HELP["orchpad"]
        assert "monitor" in entry and "--live" in entry

    def test_command_help_lines_fit_the_print_budget(self):
        # _handle_help prints f"  {value}": every line <= 76 authored cols
        # for the 78-col budget (the (B) gate convention).
        over = [ln for ln in unified.COMMAND_HELP["orchpad"].splitlines()
                if len(ln) > 76]
        assert not over, over

    def test_main_banner_names_it(self, monkeypatch, capsys):
        monkeypatch.setenv("COLUMNS", "80")
        monkeypatch.setattr(sys, "argv", ["hscc", "--help"])
        with pytest.raises(SystemExit) as exc:
            unified.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        # _entry prints the usage VERBATIM at 2-space indent (no "hscc "
        # prefix on banner rows); 24 cols + desc cannot fit one 78-col line,
        # so it stands alone — same two-line shape as "cards monitor".
        assert "  orchpad monitor [--live]" in out.splitlines()

    def test_dispatch_branch_exists(self):
        import inspect
        src = inspect.getsource(unified.main)
        assert 'if cmd == "orchpad":' in src
        assert "from hscc_daemon.orchpad_cli import cmd_orchpad" in src


# ── help is inert ──────────────────────────────────────────────────────────


class TestHelpIsInert:
    @pytest.fixture(autouse=True)
    def _no_resolution(self, monkeypatch):
        def forbidden(*a, **k):
            raise AssertionError("help reached a resolver — not inert")
        monkeypatch.setattr(overview, "resolve_orchpad_bin", forbidden)
        monkeypatch.setattr(overview, "default_profiles_dir", forbidden)
        monkeypatch.setattr(subprocess, "run", forbidden)

    @pytest.mark.parametrize("argv", (
        [], ["--help"], ["-h"], ["help"],
        ["monitor", "--help"], ["monitor", "-h"],
        ["bogus", "--help"],  # -h ANYWHERE is help, never execution
    ))
    def test_help_never_executes(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = oc.cmd_orchpad(argv)
        assert rc == 0
        assert "hscc orchpad monitor" in out.getvalue()

    def test_help_lines_fit_the_terminal_budget(self):
        over = [ln for ln in oc.HELP.splitlines() if len(ln) > 78]
        assert not over, over

    def test_unknown_subcommand_lists_the_real_one(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = oc.cmd_orchpad(["watch-it"])
        assert rc == 2
        assert "Valid subcommands: monitor" in err.getvalue()

    def test_unknown_flag_errors_never_runs(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = oc.cmd_orchpad(["monitor", "--interval", "2"])
        assert rc == 2
        assert "unknown argument" in err.getvalue()


# ── the two hands-offs (argv is the whole contract) ────────────────────────


@pytest.fixture
def captured(monkeypatch, tmp_path):
    """Stub the resolver pair + capture subprocess.run; returns argv rows."""
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(overview, "resolve_orchpad_bin",
                        lambda: "/fake/bin/orchpad")
    # The pad root is NOT stubbed: the real ladder runs against a sealed
    # HERMES_HOME, so the resolution path itself is under test.
    monkeypatch.setenv("HERMES_HOME",
                       str(tmp_path / "root" / "profiles" / "main-orch"))
    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _expect_dir(tmp_path, argv):
    # default_profiles_dir's documented unwind: a profile home
    # <root>/profiles/<name> resolves the pad root to <root>/profiles.
    expected = str(tmp_path / "root" / "profiles")
    assert argv[0] == "/fake/bin/orchpad"
    assert argv[1] == "show" and argv[2] == "--all-under"
    assert argv[3] == expected


class TestOneShotAndLive:
    def test_default_is_one_frame_via_show(self, captured, tmp_path):
        assert oc.cmd_orchpad(["monitor"]) == 0
        assert len(captured) == 1
        _expect_dir(tmp_path, captured[0])

    def test_live_hands_off_to_watch(self, captured, tmp_path):
        assert oc.cmd_orchpad(["monitor", "--live"]) == 0
        assert len(captured) == 1
        argv = captured[0]
        assert argv[1] == "watch" and argv[2] == "--all-under"
        assert argv[3] == str(tmp_path / "root" / "profiles")

    def test_child_exit_code_is_propagated(self, monkeypatch):
        monkeypatch.setattr(overview, "resolve_orchpad_bin",
                            lambda: "/fake/bin/orchpad")
        monkeypatch.setattr(
            subprocess, "run",
            lambda argv, **k: subprocess.CompletedProcess(argv, 3))
        assert oc.cmd_orchpad(["monitor"]) == 3

    def test_signal_killed_child_maps_to_130(self, monkeypatch):
        monkeypatch.setattr(overview, "resolve_orchpad_bin",
                            lambda: "/fake/bin/orchpad")
        monkeypatch.setattr(
            subprocess, "run",
            lambda argv, **k: subprocess.CompletedProcess(argv, -2))
        assert oc.cmd_orchpad(["monitor"]) == 130


# ── missing binary: actionable, never a trace ──────────────────────────────


class TestMissingBinary:
    def test_reports_how_to_fix_and_exits_nonzero(self, monkeypatch):
        monkeypatch.setattr(overview, "resolve_orchpad_bin", lambda: None)

        def forbidden(*a, **k):
            raise AssertionError("spawned a child without a binary")
        monkeypatch.setattr(subprocess, "run", forbidden)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = oc.cmd_orchpad(["monitor"])
        assert rc == 1
        text = err.getvalue()
        assert "not installed" in text
        assert "hscc-bootstrap" in text and "doctor" in text

    def test_missing_binary_is_checked_before_the_pad_root(self, monkeypatch):
        # Resolution ORDER pin: no pad-root stat happens when the binary is
        # absent — the actionable message must not hide behind a path error.
        monkeypatch.setattr(overview, "resolve_orchpad_bin", lambda: None)
        monkeypatch.setattr(
            overview, "default_profiles_dir",
            lambda: pytest.fail("pad root resolved with no binary"))
        err = io.StringIO()
        with redirect_stderr(err):
            assert oc.cmd_orchpad(["monitor"]) == 1
        assert "not installed" in err.getvalue()


# ── the thinness guard ─────────────────────────────────────────────────────


def test_module_stays_a_door_not_a_second_surface():
    from pathlib import Path
    src = Path(oc.__file__).read_text(encoding="utf-8")
    for forbidden in ("rich", "Console", "write_text", "open(", "json.",
                      "sqlite", "~/.orchpad", ".hscc"):
        assert forbidden not in src, (
            f"orchpad_cli grew {forbidden!r} — formatting, parsing or state "
            "belongs to orchpad (see the module docstring)")
    # The one pad/binary knowledge it may hold is the IMPORTED resolver.
    assert "from hscc_daemon import orchpad_overview" in src
    assert "resolve_orchpad_bin" in src and "default_profiles_dir" in src
