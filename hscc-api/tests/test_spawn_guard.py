"""Pins for the RT-10 repo-wide spawn guard (root conftest, every leg).

INCIDENT (2026-12-21, audit repro t_c55dd0fd): a repro stubbed ``health.*``
but left ``_sparkrun_exec_argv`` as identity passthrough and never stubbed
``subprocess.Popen`` — so ``hscc_daemon/health.py``'s relaunch Popen hit the
operator's REAL sparkrun and restarted the LIVE :4000 proxy (down
12:47-12:51; the daemon replay healed it on attempt 2). The per-leg fences
missed it because the hole was exactly an identity-resolved argv: nothing
named the danger at the wrapper except the argv itself.

THE GUARD: an autouse fixture in the REPO-ROOT conftest wraps
``subprocess.Popen`` — the single fork primitive that ``run`` / ``call`` /
``check_output`` / ``check_call`` all route through — and fails the test,
before anything forks, when argv names a forbidden program. The block is
ARGV-BASED, not module-based: the guard does not care which module made the
call, only what the argv would exec.

WHAT THIS FILE PINS (the card's list):
  * an un-stubbed ``subprocess.run(["sparkrun", ...])`` fails with the named
    guard error BEFORE Popen would fire;
  * ``launchctl`` and a hermes-gateway argv are blocked identically;
  * a stubbed call passes untouched;
  * an honest command (``/bin/echo``) still execs normally.

FORK SAFETY, by design: a forbidden argv is NEVER let down to the real exec
layer from a test on this host — detection is asserted through the pure
predicate, the wrapper-raises direction through ``make_guarded`` with an
injected canary base (a Popen-shaped stub that fails loudly if reached), and
the end-to-end autouse wiring through the HARMLESS direction only (an honest
argv still execs under the live guard). That is what makes the red-before run
of this file safe on a machine with a live sparkrun and gateway: without the
guard these tests go RED by assertion, not by restarting the operator's
proxy.

This file is COPIED VERBATIM into each plugin leg's tests dir (the leg
isolation rule means one process only ever runs one copy, and a leg whose
root conftest silently stopped applying fails its OWN copy).
"""

import subprocess
import sys

import pytest


#: The named guard error's stable prefix — greppable from any leg's failure
#: log, and asserted by every pin below.
GUARD_ERROR = "SPAWN GUARD"


def _guard(spawn_guard):
    """Identity pass-through: the leg conftests' ``spawn_guard`` fixture.

    Each leg's tests/conftest.py loads the repo-root ``spawn_guard.py`` (the
    single source — root is NOT on a leg's sys.path by design). A missing
    wiring raises at fixture setup — a hard error, not a skip: a silently
    un-applied guard is exactly the failure class RT-10 exists for.
    """
    return spawn_guard


class TestDetectionPredicateIsArgvBased:
    """``blocked_reason(argv)`` names every forbidden family — no fork, ever."""

    def test_bare_sparkrun_argv_is_named(self, spawn_guard):
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason(["sparkrun", "proxy", "start", "--restart"])
        assert reason and GUARD_ERROR in reason
        assert "sparkrun" in reason

    def test_launchctl_argv_is_named(self, spawn_guard):
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason(["launchctl", "kickstart", "-k",
                                    "gui/501/com.hermes.gateway"])
        assert reason and GUARD_ERROR in reason
        assert "launchctl" in reason

    def test_hermes_gateway_control_argv_is_named(self, spawn_guard):
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason(["hermes", "gateway", "restart"])
        assert reason and GUARD_ERROR in reason
        assert "gateway" in reason

    def test_hermes_gateway_module_form_is_named(self, spawn_guard):
        # The `-m hermes_cli.main gateway …` spelling: argv[0] is a python —
        # exactly the shape a name-only check misses, and the same server.
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason([sys.executable, "-m", "hermes_cli.main",
                                    "gateway", "run"])
        assert reason and GUARD_ERROR in reason

    def test_absolute_path_to_the_live_cli_is_named(self, spawn_guard):
        # The 12:47 incident's own shape, spelled as an absolute path: a
        # resolver that hands Popen the live CLI path must be blocked too —
        # the guard compares against the host's live sparkrun, not a string.
        sg = _guard(spawn_guard)
        import shutil as _sh

        live = _sh.which("sparkrun")
        if live is None:
            pytest.skip("no sparkrun on this host — nothing to resolve to")
        reason = sg.blocked_reason([str(live), "proxy", "start", "--restart"])
        assert reason and "sparkrun" in reason

    def test_nonexistent_absolute_path_is_named(self, spawn_guard):
        # Fail-CLOSED on the name: an absolute argv[0] that does not exist
        # would raise [Errno 2] from production code — but a test that
        # NAMED sparkrun has a missing stub, and the guard's whole job is
        # making that LOUD. A host without sparkrun installed (e.g. CI)
        # gets the SAME verdict as one with it — no host-conditional
        # posture (measured on t_d3567f87 CI).
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason(["/nonexistent-prefix/sparkrun", "proxy",
                                    "stop"])
        assert reason and "sparkrun" in reason

    def test_launchctl_absolute_path_is_named(self, spawn_guard):
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason(["/bin/launchctl", "kill", "gui/501/com.x"])
        assert reason and "launchctl" in reason

    def test_honest_argv_is_free(self, spawn_guard):
        sg = _guard(spawn_guard)
        for argv in (["git", "status"], ["/bin/echo", "ok"],
                     [sys.executable, "-c", "print(1)"],
                     ["hermes", "kanban", "list"],       # not a gateway verb
                     ["python3", "-c", "import sparkrun"]):  # not an argv[0]
            assert sg.blocked_reason(argv) is None, argv

    def test_string_argv_and_shell_forms_are_named(self, spawn_guard):
        sg = _guard(spawn_guard)
        reason = sg.blocked_reason("sparkrun proxy stop")
        assert reason and "sparkrun" in reason
        # shell=True: argv is the raw command string
        reason = sg.blocked_reason("launchctl bootout gui/501/com.hscc.daemon")
        assert reason and "launchctl" in reason


class TestWrapperRaisesBeforeFork:
    """The wrapper contract, WITHOUT the fork: ``make_guarded`` takes the
    base callable as a parameter, so the canary sits exactly where the real
    Popen would — an argv that reaches it is a guard bug, caught here."""

    def test_guarded_popen_of_sparkrun_argv_raises_named_error(self, spawn_guard):
        sg = _guard(spawn_guard)

        def canary(argv, *a, **kw):
            raise AssertionError(f"CANARY REACHED (fork layer): {argv!r}")

        guarded = sg.make_guarded(canary)
        with pytest.raises(sg.SpawnGuardViolation) as ei:
            guarded(["sparkrun", "proxy", "stop"])
        assert GUARD_ERROR in str(ei.value)

    def test_guarded_popen_of_launchctl_argv_raises(self, spawn_guard):
        sg = _guard(spawn_guard)

        def canary(argv, *a, **kw):
            raise AssertionError(f"CANARY REACHED (fork layer): {argv!r}")

        guarded = sg.make_guarded(canary)
        with pytest.raises(sg.SpawnGuardViolation):
            guarded(["launchctl", "bootout", "gui/501/com.hscc.daemon"])

    def test_guarded_popen_of_gateway_argv_raises(self, spawn_guard):
        sg = _guard(spawn_guard)

        def canary(argv, *a, **kw):
            raise AssertionError(f"CANARY REACHED (fork layer): {argv!r}")

        guarded = sg.make_guarded(canary)
        with pytest.raises(sg.SpawnGuardViolation):
            guarded(["hermes", "gateway", "restart"])

    def test_guarded_popen_passes_honest_argv_through(self, spawn_guard):
        sg = _guard(spawn_guard)
        seen = []

        def base(argv, *a, **kw):
            seen.append(argv)
            return "PoppedStub"

        guarded = sg.make_guarded(base)
        assert guarded(["/bin/echo", "x"]) == "PoppedStub"
        assert seen == [["/bin/echo", "x"]]


class TestStubBypassAndHonestPassThrough:
    """The guard's blast radius: a MISSING stub is loud, an honest or
    stubbed call moves freely."""

    def test_stubbed_call_passes_untouched(self, monkeypatch):
        # The property the whole existing suite depends on: a test that stubs
        # the seam itself replaces subprocess.run, so the guard wrapper never
        # executes — forbidden argv inside an assertion stays legal.
        calls = []

        def _fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(subprocess, "run", _fake_run)
        r = subprocess.run(["sparkrun", "proxy", "stop"], capture_output=True)
        assert r.returncode == 0
        assert calls == [["sparkrun", "proxy", "stop"]]

    def test_honest_argv_still_execs_under_the_live_guard(self):
        # Runs under the autouse guard (every test in this leg): an honest
        # argv must pass the live wrapper and really exec. This is also the
        # end-to-end proof the autouse fixture is installed and transparent.
        r = subprocess.run(["/bin/echo", "spawn-guard-echo"], capture_output=True,
                           text=True, timeout=15)
        assert r.returncode == 0
        assert "spawn-guard-echo" in r.stdout

    def test_live_popens_name_is_the_guard_wrapper(self):
        # Wiring pin: the autouse fixture is LIVE on THIS leg right now —
        # subprocess.Popen is the wrapper, not the stdlib class. A leg whose
        # ROOT conftest silently stopped applying flips this name, and every
        # other leg would still look green.
        assert subprocess.Popen.__name__ != "Popen", (
            "RT-10 spawn guard NOT installed on this leg — the root "
            "conftest's autouse _spawn_guard fixture did not apply")

    def test_live_guard_blocks_before_the_fork(self, spawn_guard):
        # End-to-end, incident-shaped, FORK-SAFE: the guard is installed
        # live; a forbidden argv must raise SpawnGuardViolation from the
        # live subprocess.run — a stdlib RuntimeError/ValueError reaching
        # this assert means argv got through to the real Popen.
        with pytest.raises(spawn_guard.SpawnGuardViolation):
            subprocess.run(["launchctl", "kickstart", "-k", "gui/501/x"],
                           timeout=15)
