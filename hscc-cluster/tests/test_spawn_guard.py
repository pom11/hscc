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

import os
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

    def test_nonexistent_absolute_path_is_free(self, spawn_guard):
        # Exec-faithful for the ABSOLUTE form: a configured-but-absent path
        # — the HSCC_SPARKRUN_BIN-missing idiom of
        # test_serving_fallback_no_live_cli — dies at the fork with
        # [Errno 2] and cannot reach the operator, so it passes. (The BARE
        # name has no such free path: it is blocked whether or not this
        # host has the CLI, host-independent by design.)
        sg = _guard(spawn_guard)
        assert sg.blocked_reason(["/nonexistent-prefix/sparkrun", "proxy",
                                  "stop"]) is None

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


class TestOsSpawnSeams:
    """RT-10 follow-up (t_25bc96f9): Popen is not the only route to exec.

    ``os.execvp`` replaces THIS process; ``os.system``/``os.popen`` go
    through ``/bin/sh``; ``os.posix_spawn`` is the fast path CPython's own
    ``Popen._execute_child`` takes as a module global — the exec UNDER
    the Popen wrapper. A live example already shipped:
    ``hscc-project/flightdeck/core/tmux_chat.py:235`` (``os.execvp``).
    Same argv rules, same block-set, same named error — pinned without
    ever exec'ing a forbidden argv: the canary base sits where the real
    builtin would.
    """

    def test_live_os_system_of_launchctl_fails_with_the_named_error(self):
        # THE CARD'S PIN, end-to-end under the live autouse guard: a test
        # that calls os.system("launchctl …") inside pytest fails with
        # the named guard error. Fork-safe two ways: the live guard wraps
        # os.system and must raise before the shell ever starts — a
        # nonzero os.system return (rc==32512) would mean sh ran blind.
        with pytest.raises(Exception) as ei:
            os.system("launchctl bootout gui/501/com.hscc.daemon")
        assert GUARD_ERROR in str(ei.value), (
            "os.system reached the shell unguarded — the os-seam wrapper "
            f"is not live (raised: {ei.value!r})")

    def test_live_honest_os_system_still_execs(self, tmp_path):
        # The os wrappers must be as transparent as the Popen one: an
        # honest command runs for real under the live guard.
        marker = tmp_path / "os-seam-ran"
        rc = os.system(f"/usr/bin/touch {marker}")
        assert rc == 0 and marker.exists(), (
            f"honest os.system blocked or mis-ran (rc={rc})")

    def test_each_os_seam_blocks_the_same_argv_with_the_same_error(
            self, spawn_guard):
        # One table, one rule: every guarded seam raises the SAME
        # SpawnGuardViolation for the same forbidden program, before the
        # canary base (the position the real builtin occupies) is reached.
        sg = _guard(spawn_guard)
        calls = {
            "system": ("launchctl kickstart -k gui/501/x",),
            "popen": ("sparkrun proxy start --restart",),
            "execlp": ("launchctl", "kickstart", "-k", "gui/501/x"),
            "execv": ("/bin/launchctl", ["/bin/launchctl", "kickstart", "-k"]),
            "execvp": ("launchctl", ["launchctl", "kickstart", "-k"]),
            "execve": ("/bin/launchctl", ["/bin/launchctl", "kickstart"], {}),
            "execvpe": ("launchctl", ["launchctl", "kickstart"], {}),
            "spawnl": (os.P_NOWAIT, "/bin/launchctl", "launchctl", "kill"),
            "spawnlp": (os.P_NOWAIT, "launchctl", "launchctl", "kill"),
            "spawnv": (os.P_NOWAIT, "/bin/launchctl", ["launchctl"]),
            "spawnvp": (os.P_NOWAIT, "launchctl", ["launchctl"]),
            "spawnvpe": (os.P_NOWAIT, "launchctl", ["launchctl"], {}),
            "posix_spawn": ("/bin/launchctl", ["/bin/launchctl"], {}),
            "posix_spawnp": ("launchctl", ["launchctl"], {}),
        }
        for name, args in calls.items():
            if not hasattr(os, name):
                continue            # platform-absent seam stays unguarded by design

            def canary(*a, _n=name):
                raise AssertionError(f"CANARY REACHED (os-seam): {_n} {a!r}")

            guarded = sg.make_guarded_os(name, canary)
            with pytest.raises(sg.SpawnGuardViolation) as ei:
                guarded(*args)
            assert GUARD_ERROR in str(ei.value), name

    def test_os_seams_pass_honest_argv_through(self, spawn_guard):
        # Transparency per-shape: the argv check is the ONLY thing the
        # wrapper adds — an honest call reaches the base with its args
        # untouched (this is what subprocess's posix_spawn fast path
        # depends on to keep working under the guard).
        sg = _guard(spawn_guard)
        seen = []

        def base(*a):
            seen.append(a)
            return "ok"

        assert sg.make_guarded_os("system", base)("echo hi") == "ok"
        assert sg.make_guarded_os("execvp", base)("/bin/echo", ["x"]) == "ok"
        assert sg.make_guarded_os("posix_spawn", base)(
            "/bin/true", ["/bin/true"], {}) == "ok"
        assert sg.make_guarded_os("spawnv", base)(
            os.P_NOWAIT, "/bin/true", ["/bin/true"]) == "ok"
        assert len(seen) == 4

    def test_unreadable_call_shape_fails_loud_not_unguarded(
            self, spawn_guard):
        # A guard that cannot read the argv never lets it exec: the
        # varargs seams demand at least an arg0, the fixed-arity seams
        # demand their exact arity.
        sg = _guard(spawn_guard)

        def canary(*a):
            raise AssertionError(f"CANARY REACHED: {a!r}")

        with pytest.raises(sg.SpawnGuardViolation):
            sg.make_guarded_os("execlp", canary)("launchctl")     # no arg0
        with pytest.raises(sg.SpawnGuardViolation):
            sg.make_guarded_os("execvp", canary)("launchctl")     # missing argv
        with pytest.raises(sg.SpawnGuardViolation):
            sg.make_guarded_os("system", canary)(
                "launchctl x", "extra-arg-that-does-not-belong")

    def test_os_seams_forward_keyword_arguments_untouched(self, spawn_guard):
        # CI LAW (measured 2026-12-21, ubuntu/3.13 legs red on the FIRST
        # os-seam roll): 3.13's ``Popen._execute_child`` fast path calls
        # ``os.posix_spawn(executable, args, env, file_actions=…,
        # setsigdef=…)`` under the live guard — a wrapper that swallows
        # those keywords dies with
        # ``TypeError: posix_spawn() got an unexpected keyword argument
        # 'setsigdef'`` inside every honest spawn. The guard therefore
        # forwards **kwargs verbatim and checks only positionals.
        sg = _guard(spawn_guard)
        seen = {}

        def base(*a, **k):
            seen["args"], seen["kwargs"] = a, k
            return "ok"

        guarded = sg.make_guarded_os("posix_spawn", base)
        assert guarded("/bin/true", ["/bin/true"], {},
                       file_actions=[("close", 7)], setsigdef=None) == "ok"
        assert seen["args"] == ("/bin/true", ["/bin/true"], {})
        assert seen["kwargs"] == {"file_actions": [("close", 7)],
                                  "setsigdef": None}

    def test_forbidden_argv_in_keyword_form_still_raises(self, spawn_guard):
        # The fold: argv may arrive as NAMED slots (the argv never rides
        # in an unknown keyword), and a forbidden program must raise
        # before the canary base — keywords or no keywords.
        sg = _guard(spawn_guard)

        def canary(*a, **k):
            raise AssertionError(f"CANARY REACHED: {a!r} {k!r}")

        with pytest.raises(sg.SpawnGuardViolation) as ei:
            sg.make_guarded_os("posix_spawn", canary)(
                path="/bin/launchctl", argv=["/bin/launchctl"], env={},
                file_actions=[])
        assert GUARD_ERROR in str(ei.value)
        with pytest.raises(sg.SpawnGuardViolation):
            sg.make_guarded_os("execlp", canary)(file="launchctl",
                                                 arg0="bootout")

    def test_unknown_seam_name_refuses_to_be_guarded_blind(self, spawn_guard):
        # A new spawn API must join _OS_ARGV_SHAPES deliberately; an
        # unrecognised name raises instead of silently passing.
        sg = _guard(spawn_guard)
        with pytest.raises(ValueError) as ei:
            sg.make_guarded_os("os.startfile_that_does_not_exist", print)
        assert GUARD_ERROR in str(ei.value)

    def test_the_card_s_real_shape_execvp_without_argv0_is_blocked(
            self, spawn_guard):
        # tmux_chat.exec_chat calls os.execvp(file, list(argv)) where argv
        # is what the REPL was ASKED for — ["hermes", "gateway", "run"],
        # with NO duplicated argv0. The v-form guard reads argv[0], and
        # blocked_reason strips directories, so both the bare and the
        # absolute file slot name the same violation.
        sg = _guard(spawn_guard)

        def canary(*a):
            raise AssertionError(f"CANARY REACHED: {a!r}")

        guarded = sg.make_guarded_os("execvp", canary)
        with pytest.raises(sg.SpawnGuardViolation) as ei:
            guarded("hermes", ["hermes", "gateway", "run"])
        assert "gateway" in str(ei.value)
        with pytest.raises(sg.SpawnGuardViolation) as ei:
            guarded("/usr/local/bin/sparkrun", ["sparkrun", "proxy", "start"])
        assert "sparkrun" in str(ei.value)
        # And a chat dispatch to an honest binary passes the check:
        assert sg.blocked_reason(["/usr/bin/true"]) is None

    def test_install_wraps_and_restores_the_os_seams(self, spawn_guard):
        # Wiring symmetry: install() over a dummy os_target replaces every
        # present seam and the undo restores the exact originals — a
        # half-restored os module would leak the guard past the test.
        import types

        sg = _guard(spawn_guard)
        fake = types.SimpleNamespace()
        sentinel = {}
        for name in sg._OS_ARGV_SHAPES:
            if hasattr(os, name):
                fake_fn = (lambda *a, _n=name: (_n, "original"))
                sentinel[name] = fake_fn
                setattr(fake, name, fake_fn)
        fake.Popen = lambda *a, **kw: "popen-original"
        subprocess_mod = types.SimpleNamespace(Popen=fake.Popen)

        unguard = sg.install(target=subprocess_mod, os_target=fake)
        try:
            for name in sentinel:
                assert getattr(fake, name) is not sentinel[name], name
            with pytest.raises(sg.SpawnGuardViolation):
                fake.execvp("launchctl", ["launchctl"])
        finally:
            unguard()
        for name, fn in sentinel.items():
            assert getattr(fake, name) is fn, name
        assert subprocess_mod.Popen is fake.Popen

    def test_the_os_seam_table_covers_every_named_spawn_api(self, spawn_guard):
        # Completeness pin: the APIs named on the card (execvp, system,
        # posix_spawn) and their families are IN the table — a seam that
        # quietly drops off the list reopens the hole the card closed.
        sg = _guard(spawn_guard)
        for name in ("execvp", "system", "posix_spawn", "posix_spawnp",
                     "popen", "execv", "execve", "execvpe", "execlp",
                     "spawnl", "spawnv", "spawnvp", "spawnvpe"):
            assert name in sg._OS_ARGV_SHAPES, name
