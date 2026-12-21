"""AUDIT-cli (t_95a306d6) — repros for the `hscc check` arg/rc lane.

AUDIT REPRO FILE — CONVENTION (reviewer 18:53): each test asserts the CORRECT
behaviour (the law) and carries @pytest.mark.xfail(strict=True, reason=
"AUDIT t_95a306d6 F<n>: ..."). They are red-by-design against today's code;
the fix PR deletes the marker. Where a test also pins assertions that are
already correct law (the FAIL/OK reporting, the zero-spawn safety fixture),
those stay asserted, ordered after the bug assertion so --runxfail stops at it.
Safety per the 12:5x directive: every fleet-touching leaf is monkeypatched and
the audit fixture below proves no subprocess was even attempted.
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
    # Zero spawns is the expected posture for every test in this file —
    # correct law, asserted unconditionally.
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
    LAW asserted below: the usage error IS surfaced (rc 2, the same shape
    ``_cmd_check_repo``'s leftover-token refusal already uses, cli.py:759) and
    the cwd's posture is never consulted."""

    def _armed(self, repo=None):
        return {"state": "armed", "toplevel": repo or "/FAKE/CWD",
                "core_hooks_path": "hooks", "hook_present": True,
                "hook_executable": True, "guard_present": True,
                "detail": ""}

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F1: bare --repo "
                   "exits 0 on cwd's posture instead of a usage error")
    def test_bare_repo_flag_must_be_refused(self, monkeypatch):
        seen = {}

        def fake_posture(repo=None):
            seen["repo"] = repo
            return self._armed(repo)

        monkeypatch.setattr(guard_posture, "posture", fake_posture)
        monkeypatch.setattr(guard_posture, "exit_code_for",
                            lambda p: 0 if p["state"] == "armed" else 1)
        # main() dispatch: cmd_check(*args[1:]) — here: just the bare flag.
        code, out = _rc_and_out(cli.cmd_check, "--repo")
        # The law: a --repo flag with no value is a usage error — non-zero,
        # before anything is examined. `hscc check --repo <path>` mistyped as
        # `hscc check --repo` must never read as "armed" for the cwd.
        assert code != 0
        assert "repo" not in seen      # posture() must not be consulted


    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F1: '--repo "
                   "--json' yields a confident cwd posture instead of a "
                   "usage error")
    def test_repo_flag_value_before_next_flag_must_be_refused(self, monkeypatch):
        # Same gap one shape over: `hscc check --repo --json` — the next
        # token starts with '--' so it can't be the value. Correct law: the
        # missing value is refused; a machine caller must never get a JSON
        # "armed" for a repo it never named.
        seen = {}

        def fake_posture(repo=None):
            seen["repo"] = repo
            return self._armed(repo)

        monkeypatch.setattr(guard_posture, "posture", fake_posture)
        monkeypatch.setattr(guard_posture, "exit_code_for", lambda p: 0)
        code, out = _rc_and_out(cli.cmd_check, "--repo", "--json")
        assert code != 0               # usage error, not the cwd's verdict
        assert "repo" not in seen      # posture() must not be consulted


class TestCheckFailExitsZero:
    """CONTRACT: a health-check verb reports failure where a caller can see
    it — its sibling `--repo` lane spells out an rc contract (cli.py:727-731)
    and `hscc verify` exits 1 on failure (hscc.py:2580).
    LAW asserted below: a failed check (or an exploding probe) exits 1.
    rc 2 stays reserved for usage errors; the printed FAIL/Error reporting
    is already correct law and remains asserted after the rc."""

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F2: a failed "
                   "single-stream check prints FAIL but exits 0")
    def test_single_stream_fail_must_exit_nonzero(self, monkeypatch):
        monkeypatch.setattr(health, "check_gateway", lambda: False)
        monkeypatch.setattr(state, "read_state", lambda s: {})
        code, out = _rc_and_out(cli.cmd_check, "gateway")
        assert code == 1               # the failure is process-visible
        assert "FAIL" in out           # ...and still printed

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F2: `check all` "
                   "with every stream failing prints FAILs but exits 0")
    def test_check_all_fail_must_exit_nonzero(self, monkeypatch):
        for name in ("check_dgx", "check_gateway", "check_local",
                     "check_heartbeat", "check_nas", "check_idle_monitor",
                     "check_workers", "check_engine_wedge",
                     "check_dispatcher_wedge"):
            monkeypatch.setattr(health, name, lambda: False, raising=False)
        monkeypatch.setattr(cli, "_cli_watchdog_with_dgx", lambda: False,
                            raising=True)
        monkeypatch.setattr(state, "read_state", lambda s: {})
        code, out = _rc_and_out(cli.cmd_check, "all")
        assert code == 1
        assert "FAIL" in out

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F2: a probe "
                   "exception is printed as Error but exits 0")
    def test_check_exception_must_exit_nonzero(self, monkeypatch):
        def boom():
            raise RuntimeError("probe exploded")
        monkeypatch.setattr(health, "check_dgx", boom)
        code, out = _rc_and_out(cli.cmd_check, "dgx")
        assert code == 1
        assert "Error: probe exploded" in out


class TestCheckUnknownStreamFallsToDgx:
    """CONTRACT: an unrecognized stream name is a usage error (the F6 rule
    the cluster lane adopted: 'an unrecognised flag must be REFUSED').
    LAW asserted below: refused non-zero, and the DGX check — 'the most
    expensive probe in the fleet' (cli.py:812-813) — is never run for a
    token that never asked for it."""

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F3: an unknown "
                   "stream name silently runs the DGX check at exit 0")
    def test_typo_stream_must_be_refused_not_dgx(self, monkeypatch):
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        code, out = _rc_and_out(cli.cmd_check, "gatewayy")
        assert ran == []              # the expensive probe must not fire
        assert code != 0              # a usage error naming 'gatewayy'

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F3/F6: the "
                   "advertised global --theme reaches cmd_check as a stream "
                   "and runs the DGX sweep")
    def test_advertised_theme_flag_must_not_become_the_stream(self, monkeypatch):
        # `hscc --help` footer (hscc.py:511) advertises --theme after ANY
        # command. cmd_check(*args[1:]) therefore receives stream="--theme"
        # today. Correct law: an advertised global flag is never parsed as a
        # stream name — either consumed as the flag it is, or refused.
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        code, out = _rc_and_out(cli.cmd_check, "--theme", "dark")
        assert ran == []              # a palette request must not sweep the fleet
        assert code != 0


class TestCheckStrayTokensSilentlyDropped:
    """CONTRACT: same F6 rule — stray positionals are refused (the --repo
    branch does exactly that, cli.py:754-759).
    LAW asserted below: extra tokens are refused; a consumed --json is
    honoured on every path, not discarded on the human one."""

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F4: an extra "
                   "positional is neither validated nor reported")
    def test_extra_positional_must_be_refused(self, monkeypatch):
        ran = []
        monkeypatch.setattr(health, "check_dgx",
                            lambda: ran.append("dgx") or True)
        # 'extra' must not be silently dropped.
        code, out = _rc_and_out(cli.cmd_check, "dgx", "extra")
        assert code != 0              # refused, like the --repo leftover branch
        assert ran == []              # nothing runs for a malformed command

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F4: a lone "
                   "--json is consumed then discarded — the caller gets "
                   "human prose")
    def test_lone_json_flag_must_yield_machine_output(self, monkeypatch):
        # `hscc check --json` (no --repo): _extract_repo_flag consumes the
        # flag, json_mode is computed... and the non-repo path discards it.
        # Correct law: the flag is honoured — stdout is machine-readable.
        monkeypatch.setattr(health, "check_dgx", lambda: True)
        code, out = _rc_and_out(cli.cmd_check, "--json")
        json.loads(out)               # raises today: human prose, not JSON
        assert code == 0              # rc law unchanged for an OK check


class TestCheckHelpStreamListTruth:
    """CONTRACT: the stream list a user reads before typing must be the
    dispatchable set (the F5 surface-honesty rule this repo enforces for
    verbs, e.g. hscc.py:420-432 for kanban).
    LAW asserted below: COMMAND_HELP["check"] names every key of the
    check_map that _cmd_check_impl dispatches (10 + the 'all' meta-stream)."""

    @pytest.mark.xfail(strict=True, reason="AUDIT t_95a306d6 F5: "
                   "COMMAND_HELP lists 6 streams; check_map dispatches 10 "
                   "plus 'all'")
    def test_documented_streams_must_cover_the_dispatchable_set(self):
        import re
        from hscc_daemon import hscc as unified
        doc = unified.COMMAND_HELP["check"]
        # check_map keys, straight from cli._cmd_check_impl's literal.
        # Word-boundary on purpose: plain `in` would hit 'Calls', 'small'…
        for stream in ("idle", "workers", "engine_wedge", "dispatcher",
                       "watchdog", "all",
                       "dgx", "gateway", "local", "heartbeat", "nas",
                       "triggers"):
            assert re.search(rf"\b{stream}\b", doc)
