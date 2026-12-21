"""AUDIT-cli (t_95a306d6) — repros pinned for the `hscc check` arg/rc lane.

AUDIT REPRO FILE — read-only card; these tests DEMONSTRATE current behavior,
they are not acceptance tests for a fix. Each test states the business
contract, then pins what the code actually does (asserting the wrong
reality, with the gap named in the comment). Safety per the 12:5x directive:
every fleet-touching leaf is monkeypatched and the audit fixture below
proves no subprocess was even attempted.
"""

import io
import json
import subprocess
import sys

import pytest

from hscc_daemon import cli, guard_posture, health, state


@pytest.fixture(autouse=True)
def _no_real_spawn(monkeypatch):
    """SAFETY (AUDIT law 12:5x): subprocess.Popen/run are stubbed to RAISE —
    any argv reaching a real binary fails this fixture immediately."""
    calls = []

    class _BlockedPopen:
        def __init__(self, *a, **k):
            calls.append(a)
            raise AssertionError(f"live spawn attempted: {a!r}")

    def _blocked_run(*a, **k):
        calls.append(a)
        raise AssertionError(f"live subprocess.run attempted: {a!r}")

    monkeypatch.setattr(subprocess, "Popen", _BlockedPopen)
    monkeypatch.setattr(subprocess, "run", _blocked_run)
    yield calls
    # Repro asserts below already prove the stub surface was exercised;
    # zero spawns is the expected posture for every test in this file.
    assert calls == [], f"unexpected subprocess attempts: {calls}"


def _rc_and_out(fn, *argv):
    """Invoke like main() dispatches, capturing the process-visible outcome."""
    monkey_out = io.StringIO()
    real_stdout, sys.stdout = sys.stdout, monkey_out
    code = 0
    try:
        rc = fn(*argv)
        # main() only sys.exit(rc)s for some verbs; a returned rc that is
        # None means the verb's rc is discarded -> process rc 0.
        code = 0 if rc is None else rc
    except SystemExit as e:
        code = 0 if e.code is None else e.code
    finally:
        sys.stdout = real_stdout
    return code, monkey_out.getvalue()


class TestCheckRepoNoValue:
    """CONTRACT (cli.py:682-684 docstring): ``--repo`` with no value is an
    error the caller surfaces — 'silently defaulting to cwd would hide a typo
    in the one command whose whole point is the posture HERE.'
    REALITY pinned below: no caller surfaces it; posture() resolves to cwd."""

    def _armed(self, repo=None):
        return {"state": "armed", "toplevel": repo or "/FAKE/CWD",
                "core_hooks_path": "hooks", "hook_present": True,
                "hook_executable": True, "guard_present": True,
                "detail": ""}

    def test_bare_repo_silently_defaults_to_cwd(self, monkeypatch):
        seen = {}

        def fake_posture(repo=None):
            seen["repo"] = repo
            return self._armed(repo)

        monkeypatch.setattr(guard_posture, "posture", fake_posture)
        monkeypatch.setattr(guard_posture, "exit_code_for",
                            lambda p: 0 if p["state"] == "armed" else 1)
        # main() dispatch: cmd_check(*args[1:]) — here: just the bare flag.
        code, out = _rc_and_out(cli.cmd_check, "--repo")
        # The gap: NO usage error was raised; posture() was called with
        # repo=None (=> guard_posture.posture resolves the default, cwd) and
        # the process exits with cwd's verdict. For a caller that mistyped
        # `hscc check --repo <path>`, rc 0 means "your repo is armed" while
        # nothing about <path> was examined.
        assert seen["repo"] is None
        assert code == 0

    def test_repo_before_flag_consumes_nothing(self, monkeypatch):
        # Same gap one shape over: `hscc check --repo --json` — the next
        # token starts with '--' so it can't be the value; repo stays None.
        seen = {}

        def fake_posture(repo=None):
            seen["repo"] = repo
            return self._armed(repo)

        monkeypatch.setattr(guard_posture, "posture", fake_posture)
        monkeypatch.setattr(guard_posture, "exit_code_for", lambda p: 0)
        code, out = _rc_and_out(cli.cmd_check, "--repo", "--json")
        assert seen["repo"] is None
        assert code == 0
        # And it even honoured --json off the CWD posture — a machine
        # caller gets a confident JSON "armed" for a repo it never named.
        assert json.loads(out)["state"] == "armed"


class TestCheckFailExitsZero:
    """CONTRACT: a health-check verb reports failure where a caller can see
    it — its sibling `--repo` lane spells out an rc contract (cli.py:727-731)
    and `hscc verify` exits 1 on failure (hscc.py:2580).
    REALITY pinned: the plain check lane prints FAIL and exits 0."""

    def test_single_stream_fail_prints_fail_but_rc_zero(self, monkeypatch):
        monkeypatch.setattr(health, "check_gateway", lambda: False)
        monkeypatch.setattr(state, "read_state", lambda s: {})
        code, out = _rc_and_out(cli.cmd_check, "gateway")
        assert "FAIL" in out          # a failure WAS reported...
        assert code == 0              # ...as exit 0

    def test_check_all_fail_rc_zero(self, monkeypatch):
        for name in ("check_dgx", "check_gateway", "check_local",
                     "check_heartbeat", "check_nas", "check_idle_monitor",
                     "check_workers", "check_engine_wedge",
                     "check_dispatcher_wedge"):
            monkeypatch.setattr(health, name, lambda: False, raising=False)
        monkeypatch.setattr(cli, "_cli_watchdog_with_dgx", lambda: False,
                            raising=True)
        monkeypatch.setattr(state, "read_state", lambda s: {})
        code, out = _rc_and_out(cli.cmd_check, "all")
        assert "FAIL" in out
        assert code == 0

    def test_check_exception_rc_zero(self, monkeypatch):
        def boom():
            raise RuntimeError("probe exploded")
        monkeypatch.setattr(health, "check_dgx", boom)
        code, out = _rc_and_out(cli.cmd_check, "dgx")
        assert "Error: probe exploded" in out
        assert code == 0


class TestCheckUnknownStreamFallsToDgx:
    """CONTRACT: an unrecognized stream name is a usage error (the F6 rule
    the cluster lane adopted: 'an unrecognised flag must be REFUSED').
    REALITY pinned: ANY unrecognized token — including a flag — silently
    runs the default branch, which is the DGX check, 'the most expensive
    probe in the fleet' (cli.py:812-813), at exit 0."""

    def test_typo_stream_runs_dgx_check(self, monkeypatch):
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        code, out = _rc_and_out(cli.cmd_check, "gatewayy")
        assert ran == ["dgx"]         # NOT an error about 'gatewayy'
        assert "Running DGX check" in out
        assert code == 0

    def test_advertised_theme_flag_becomes_the_stream(self, monkeypatch):
        # `hscc --help` footer (hscc.py:511) advertises --theme after ANY
        # command. cmd_check(*args[1:]) therefore receives stream="--theme".
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        code, out = _rc_and_out(cli.cmd_check, "--theme", "dark")
        assert ran == ["dgx"]         # a palette request ran a live sweep
        assert code == 0


class TestCheckStrayTokensSilentlyDropped:
    """CONTRACT: same F6 rule — stray positionals are refused (the --repo
    branch does exactly that, cli.py:754-759).
    REALITY pinned: without --repo, extra tokens never reach a check."""

    def test_extra_positional_dropped(self, monkeypatch):
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        # 'extra' is neither validated nor reported.
        code, out = _rc_and_out(cli.cmd_check, "dgx", "extra")
        assert ran == ["dgx"]
        assert code == 0

    def test_json_without_repo_silently_dropped(self, monkeypatch):
        # `hscc check --json` (no --repo): _extract_repo_flag consumes the
        # flag, json_mode is computed... and the non-repo path discards it.
        monkeypatch.setattr(health, "check_dgx", lambda: True)
        code, out = _rc_and_out(cli.cmd_check, "--json")
        assert code == 0
        with pytest.raises(json.JSONDecodeError):
            json.loads(out)           # human prose, not the machine view


class TestCheckHelpStreamListTruth:
    """CONTRACT: the stream list a user reads before typing must be the
    dispatchable set (the F5 surface-honesty rule this repo enforces for
    verbs, e.g. hscc.py:420-432 for kanban).
    REALITY pinned: COMMAND_HELP lists 6 streams; check_map dispatches 10
    plus the 'all' meta-stream."""

    def test_documented_streams_are_a_subset_of_dispatchable(self):
        import re
        from hscc_daemon import hscc as unified
        doc = unified.COMMAND_HELP["check"]
        # check_map keys, straight from cli._cmd_check_impl's literal.
        # Word-boundary on purpose: plain `in` would hit 'Calls', 'small'…
        for stream in ("idle", "workers", "engine_wedge", "dispatcher",
                       "all"):
            assert not re.search(rf"\b{stream}\b", doc)  # <- the drift
        for stream in ("dgx", "gateway", "local", "heartbeat", "nas",
                       "triggers"):
            assert re.search(rf"\b{stream}\b", doc)
