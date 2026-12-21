"""RT-10 — repo-wide spawn guard (shared by every plugin leg's test suite).

INCIDENT (2026-12-21, audit repro t_c55dd0fd): a repro stubbed the
``health.*`` seam but left ``_sparkrun_exec_argv`` as identity passthrough
and never stubbed ``subprocess.Popen``. ``hscc_daemon/health.py``'s relaunch
Popen therefore exec'd the operator's REAL sparkrun with
``proxy start --restart`` and restarted the LIVE :4000 proxy (down
12:47-12:51; the daemon replay healed it on attempt 2). Every
module-seam-based stub was honoured; nothing owned the EXEC layer.

WHAT THIS IS. The exec-layer backstop for the whole suite: an autouse
fixture (installed by each leg's ``tests/conftest.py``) wraps
``subprocess.Popen`` — the single fork primitive that ``run`` / ``call`` /
``check_output`` / ``check_call`` all route through — and fails the test,
BEFORE anything forks, when the argv would exec a forbidden program:

  * ``launchctl``            — any verb; reads belong behind a stub too
                               (bootout/kickstart are how the fleet's
                               daemons actually die).
  * ``sparkrun`` — TWO forms, two rules:
      - BARE name (``sparkrun …``): blocked UNCONDITIONALLY,
        host-independent — with the CLI installed it is the 12:47
        incident verbatim; on a host without it (CI) a missing stub must
        still fail LOUD rather than surface a FileNotFoundError from
        production code.
      - ABSOLUTE path: exec-faithful — blocked exactly when it IS the
        host's live CLI. A test's own fake under its tmp dir, or a
        configured-but-absent path (the HSCC_SPARKRUN_BIN-missing idiom),
        cannot reach the operator and stays free.
  * a hermes-GATEWAY argv    — the hermes CLI (wrapper name ``hermes`` or
                               module form ``-m hermes_cli.main``) naming
                               the ``gateway`` subcommand. ``run``/``serve``/
                               ``start`` boot the server; every other
                               gateway verb controls it.

ARGV-BASED, not module-based: the guard does not care WHOSE subprocess this
is or which module made the call — only what the argv would exec. An
identity-passthrough of any exec-argv resolver is exactly the hole this
closes: whatever reaches Popen with a forbidden argv, it dies HERE.

Tests that legitimately assert spawn calls already stub the seam — a test
that replaces ``subprocess.run``/``Popen`` itself intercepts BEFORE this
wrapper, so argv-shape assertions are untouched. The guard's whole point is
that a MISSING stub is now a named, immediate test failure instead of a
live incident.

Residual risk, stated plainly: a hostile payload hidden inside a script
file, or a ``sh -c "sparkrun …"`` one-liner, is argv[0]=``sh`` and passes
(this mirrors sparkrun_fence's own documented residual); so does a
forbidden argv spawned by a child that outlives the test.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess


#: The named guard error's stable prefix — assert/grep-stable across legs.
GUARD_PREFIX = "SPAWN GUARD"

#: Verbs a hermes gateway accepts; anything naming `gateway` plus any of
#: these (or bare `gateway`) is the server or its control plane.
_GATEWAY_SUBCOMMANDS = ("run", "serve", "start", "stop", "restart", "reload",
                        "status", "install", "uninstall", "kickstart")


class SpawnGuardViolation(RuntimeError):
    """A test reached the exec layer with a forbidden argv.

    Named ``…Violation`` to match the suite's established fence family
    (``SparkrunFenceViolation``). Raised BEFORE the base Popen is called —
    by construction nothing has forked when this is raised.
    """


def blocked_reason(argv):
    """Return the named guard reason for ``argv``, or None if it is free.

    ``argv`` may be the list/tuple form or the raw string a ``shell=True``
    call carries. Detection is pure — it never execs anything.
    """
    if argv is None:
        return None
    toks = _tokens(argv)
    if not toks:
        return None
    prog = toks[0].rsplit("/", 1)[-1]

    if prog == "launchctl":
        return _why(f"launchctl argv (argv[0]={toks[0]!r}) — a test never "
                    "needs the real service manager; stub the seam")

    if prog == "hermes" and _names_gateway(toks[1:]):
        return _why(f"hermes gateway argv {toks[1:]!r} — the gateway server/"
                    "control plane is never spawned by a test; stub the seam")
    if _module_hermes_gateway(toks):
        return _why(f"hermes gateway argv (module form) {toks!r} — same "
                    "server behind a python argv[0]; stub the seam")

    if prog == "sparkrun":
        resolved = _resolve(toks[0])
        # BARE name: blocked UNCONDITIONALLY, host-independent — with the
        # CLI installed it is the 12:47 incident verbatim; without it (a CI
        # runner) a missing stub must still fail LOUD, not degrade to a
        # FileNotFoundError surfacing from production code (t_d3567f87 CI
        # measured the host-conditional version of this rule going red).
        # ABSOLUTE path: exec-faithful — blocked exactly when it IS the
        # host's live CLI. Anything else cannot reach the operator:
        #   * a test's fake under tmp_path            -> free (the
        #     sanctioned fake-canary idiom stays green)
        #   * a configured-but-absent path (the
        #     HSCC_SPARKRUN_BIN-missing idiom of
        #     test_serving_fallback_no_live_cli)      -> free: exec dies
        #     with [Errno 2]; a dead path is not an incident.
        if "/" not in toks[0]:
            return _why("bare sparkrun argv — a test never needs the "
                        f"sparkrun CLI (resolved to {resolved!r}); stub the "
                        "seam or point the test at a fake under tmp_path")
        if resolved == _live_sparkrun():
            return _why(f"sparkrun argv resolving to the host's LIVE CLI — "
                        f"argv {list(toks)!r}; stub the seam or point the "
                        "test at a fake under tmp_path")
    return None


def make_guarded(base):
    """Wrap a Popen-shaped ``base`` so a forbidden argv raises before it.

    The base is a parameter ON PURPOSE: the pins plant a canary here — the
    exact position the real fork occupies — instead of ever letting a
    forbidden argv reach the OS from a test on a host with a live proxy.
    """

    def guarded_Popen(argv, *args, **kwargs):
        reason = blocked_reason(argv)
        if reason is not None:
            raise SpawnGuardViolation(reason)
        return base(argv, *args, **kwargs)

    guarded_Popen.__name__ = "guarded_Popen"
    guarded_Popen.__qualname__ = "guarded_Popen"
    guarded_Popen.__doc__ = (
        "RT-10 spawn-guard wrapper around subprocess.Popen.")
    # Popen-shaped surface for anything that introspects the class name
    # (tracebacks, reprs in old assertions): behave like the wrapped class.
    guarded_Popen.__module__ = getattr(base, "__module__", __name__)
    guarded_Popen.__qualname__ = getattr(base, "__qualname__",
                                         "guarded_Popen")
    return guarded_Popen


def install(target=None):
    """Guard the live ``subprocess`` module. Returns the undo callable.

    Only ``Popen`` is replaced: ``run``/``call``/``check_output``/
    ``check_call`` look ``Popen`` up as a module global at CALL time, so one
    wrapper covers every entry point — the exec chokepoint stays singular,
    which is precisely where the 12:47 incident walked past the stubs.
    ``target`` exists for pins; the suite never passes it.
    """
    target = subprocess if target is None else target
    original = target.Popen

    def unguard():
        target.Popen = original

    target.Popen = make_guarded(original)
    return unguard


#: Captured ONCE at module import (suite start), not per call: a test that
#: mutates PATH mid-case cannot retarget what "live" means.
_LIVE_SPARKRUN = None
_LIVE_SPARKRUN_DONE = False


def _live_sparkrun():
    global _LIVE_SPARKRUN, _LIVE_SPARKRUN_DONE
    if not _LIVE_SPARKRUN_DONE:
        found = shutil.which("sparkrun")
        _LIVE_SPARKRUN = os.path.realpath(found) if found else None
        _LIVE_SPARKRUN_DONE = True
    return _LIVE_SPARKRUN


def _why(detail):
    return f"{GUARD_PREFIX}: {detail} (test-harness fix t_d3567f87 — without " \
        "this guard the audit repro restarted the live :4000 proxy)"


def _tokens(argv):
    if isinstance(argv, (str, bytes)):
        raw = argv if isinstance(argv, str) else os.fsdecode(argv)
        try:
            return shlex.split(raw)
        except ValueError:            # unbalanced quotes — nothing execs anyway
            return raw.split()
    if isinstance(argv, os.PathLike):  # pathological, but never a silent pass
        return [os.fspath(argv)]
    return [str(t) if isinstance(t, os.PathLike) else str(t) for t in argv]


def _resolve(token):
    """Where the EXEC would land: absolute path as-is, else through PATH."""
    if "/" in token:
        return os.path.realpath(token) if os.path.exists(token) else "MISSING"
    found = shutil.which(token)
    return os.path.realpath(found) if found else None


def _names_gateway(rest):
    return "gateway" in rest


def _module_hermes_gateway(toks):
    """True for the `-m hermes_cli.main gateway …` module spelling.

    Identity first (a hermes_cli module token), then the gateway naming —
    so an unrelated `python -c 'print("gateway")'` stays free, mirroring
    gateway_liveness.argv_is_gateway's discrimination.
    """
    if not any("hermes_cli" in t for t in toks):
        return False
    return _names_gateway(toks)
