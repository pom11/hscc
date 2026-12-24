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
``subprocess.Popen`` — the fork primitive that ``run`` / ``call`` /
``check_output`` / ``check_call`` all route through — AND the direct
``os``-level spawn seams (``os.system`` / ``os.popen`` / the ``os.exec*``
family / ``os.spawn*`` / ``os.posix_spawn*``), and fails the test,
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

THE os SEAMS (RT-10 follow-up, t_25bc96f9). ``Popen`` is NOT the only
route to ``exec``: ``os.execvp`` replaces this very process, ``os.system``
/ ``os.popen`` go through ``/bin/sh``, and ``os.posix_spawn`` is the fast
path CPython's ``subprocess`` takes when nothing needs changing —
``Popen._execute_child`` calls it as a MODULE GLOBAL, so a wrapper on
``Popen`` alone does not see it. A live example already shipped:
``hscc-project/flightdeck/core/tmux_chat.py:235`` dispatches the chat via
``os.execvp``. ``install()`` therefore wraps every fixed-arity spawn seam
in ``_OS_ARGV_SHAPES`` with the SAME argv rules, the SAME block-set and
the SAME fail-loud ``SpawnGuardViolation``. ``fork``/``forkpty`` are
deliberately NOT wrapped: they carry no argv (what the child execs is the
next spawn call, which this module guards); a ``fork`` that only runs
in-process work and exits is legitimate test plumbing.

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


#: The os-level spawn seams, each with how its call maps to an argv.
#: Shape = (argv position, arity, mode-slot). ``mode_slot`` is True for
#: the os.spawn* family, whose first positional is the P_* mode — the
#: ``file``/``path`` is then args[1], not args[0]. For the l-family
#: variants CPython's os.py forwards ``path`` as argv[0]
#: (``execlp(file, *args)`` → ``execv(file, (file,)+args)``), so the
#: program identity is the ``file`` slot even though the literal call's
#: first arg is a verb; ``spawnl`` keeps an EXPLICIT argv0 after the path,
#: which is the first entry of the forwarded argv. ``_OSV`` arity =
#: varargs. A call that does not match its shape raises inside the
#: wrapper instead of exec'ing unguarded (fail-loud: an unrecognised
#: shape is a guard bug, never a silent pass).
_OSV = object()  # sentinel: this positional slot carries the argv sequence
_OS_ARGV_SHAPES = {
    # name: (argv mode, arity)
    "system": ("command", 1),         # os.system(command) — shell string
    "popen": ("command", 1),          # os.popen(cmd) -> /bin/sh -c cmd
    # v-forms: (path/file, argv[, env]) — args[1] is the FORWARDED argv,
    # args[0] the path the kernel loads; both name the program.
    "execv": ("arg", 2),
    "execvp": ("arg", 2),             # (tmux_chat.py:235 — the live case)
    "execve": ("arg", 3),
    "execvpe": ("arg", 3),
    "posix_spawn": ("arg", 3),        # os.posix_spawn(path, argv, env)
    "posix_spawnp": ("arg", 3),
    "spawnv": ("spawnv", 3),          # os.spawnv(mode, path, argv)
    "spawnvp": ("spawnv", 3),
    "spawnvpe": ("spawnv", 4),        # os.spawnvpe(mode, file, argv, env)
    # l-forms: varargs; os.py forwards execv(path, (path,) + tail) for
    # execlp/execlpe, and execv/spawnv(path, tail-with-explicit-argv0)
    # shapes for the rest. The `file`/`path` slot is the only entry that
    # can name a program the EXEC will load, so it is the checked one.
    "execlp": ("lpath", _OSV),        # os.execlp(file, arg1, ...)
    "execle": ("lpath", _OSV),        # os.execle(file, arg1, ..., env)
    "execlpe": ("lpath", _OSV),       # os.execlpe(file, arg1, ..., env)
    "spawnl": ("lpath", _OSV),        # os.spawnl(mode, path, arg0, ...)
    "spawnlp": ("lpath", _OSV),
    "spawnle": ("lpath", _OSV),
    "spawnlpe": ("lpath", _OSV),
}

#: Where the ``file``/``path`` sits for the varargs l-forms (the exec's
#: real target): slot 0 for execlp/execle/execlpe, slot 1 for the
#: spawn*-l family, whose first positional is the P_* mode.
_LPATH_SLOT = {"execlp": 0, "execle": 0, "execlpe": 0,
               "spawnl": 1, "spawnlp": 1, "spawnle": 1,
               "spawnlpe": 1}

#: Full named-positional slots per os builtin (index = positional
#: position). A superset of _OS_ARGV_SHAPES (execl/spawnve exist only for
#: slot-naming completeness). Complete on purpose: a keyword-only call
#: must fold to a COMPLETE positional tuple, and a slot supplied NEITHER
#: way stays missing so the checks below fail loud, never exec blind.
#: Keys here are the documented CPython slot names; an unrecognised
#: leftover key (file_actions, setsigdef, …) carries no argv and rides
#: through to the base.
_KW_SLOTS = {
    "system": {"command": 0},
    "popen": {"command": 0},
    "execv": {"path": 0, "argv": 1},
    "execve": {"path": 0, "argv": 1, "env": 2},
    "execvp": {"file": 0, "argv": 1},
    "execvpe": {"file": 0, "argv": 1, "env": 2},
    "posix_spawn": {"path": 0, "argv": 1, "env": 2},
    "posix_spawnp": {"path": 0, "argv": 1, "env": 2},
    "spawnv": {"mode": 0, "path": 1, "argv": 2},
    "spawnve": {"mode": 0, "path": 1, "argv": 2, "env": 3},
    "spawnvp": {"mode": 0, "file": 1, "argv": 2},
    "spawnvpe": {"mode": 0, "file": 1, "argv": 2, "env": 3},
    "execl": {"path": 0, "env": _OSV},
    "execle": {"path": 0, "env": _OSV},          # env is the LAST arg
    "execlp": {"file": 0},
    "execlpe": {"file": 0, "env": _OSV},
    "spawnl": {"mode": 0, "path": 1, "env": _OSV},
    "spawnle": {"mode": 0, "path": 1, "env": _OSV},
    "spawnlp": {"mode": 0, "file": 1, "env": _OSV},
    "spawnlpe": {"mode": 0, "file": 1, "env": _OSV},
}


def _guard_call(name, args, base, shape, kwargs=None):
    """Check one os-seam call's argv, then delegate to the real builtin.

    Detection mirrors what the exec will actually be — the ``file``/``path``
    CPython hands the kernel, plus the ``argv[0]`` of any FORWARDED argv.
    ``blocked_reason`` reads ``argv[0]`` only, so every candidate is
    checked by exactly the Popen rules: same block-set, same named error.

    ``kwargs`` ride through UNTOUCHED to the base: they carry no argv, and
    CPython's own ``Popen._execute_child`` calls ``os.posix_spawn(path,
    argv, env, file_actions=…, setsigdef=…)`` on the Linux fast path
    (subprocess.py 3.13, the ``os.posix_spawn(executable, args, env,
    **kwargs)`` line — measured RED on CI's ubuntu/3.13 legs, green on
    macOS where the fast path never runs). Stripping them would break
    every honest spawn; the guard reads positional argv only.
    """
    argv_mode, arity = shape
    if kwargs:
        # Keyword-form calls are legal on every os spawn builtin, and the
        # argv CAN arrive as a named positional slot (execlp(file=…),
        # posix_spawn(argv=…)). Fold every recognized slot-name into its
        # positional index before the checks; the leftover keys —
        # file_actions, setsigdef, and friends — carry no argv and ride
        # through to the base UNCHECKED, BY DESIGN (transparency: 3.13's
        # subprocess fast path passes exactly those).
        slot = _KW_SLOTS[name]
        for kwname, idx in slot.items():
            if idx is _OSV:
                continue        # trailing env / varargs slot: no fold map,
                                # argv0 checks below are unaffected
            if kwname in kwargs:
                if idx < len(args):
                    raise SpawnGuardViolation(
                        _why(f"{name} got {kwname!r} both positionally and "
                             "as a keyword — refuse to guess which argv the "
                             "exec takes (t_25bc96f9)"))
                args = args + (None,) * (idx - len(args)) + (kwargs[kwname],)
        # a slot never supplied positionally OR by keyword stays absent;
        # the arity / len checks below then fail loud, never exec blind.
    if arity is _OSV:
        if len(args) < 3:   # exec*/spawn* varargs need at least (file, arg):
            # a call that cannot name a program is also not what these APIs
            # look like; fail loud rather than exec blind.
            raise SpawnGuardViolation(
                _why(f"{name} called with {len(args)} arg(s) — expected "
                     "(file, arg0, ...) ; the guard cannot read an argv "
                     "from it (t_25bc96f9)"))
    elif len(args) != arity:
        raise SpawnGuardViolation(
            _why(f"{name} called with {len(args)} positional arg(s), "
                 f"expected {arity} — the guard fails loud on a shape it "
                 "cannot read rather than exec'ing unchecked (t_25bc96f9)"))

    candidates = []
    if argv_mode == "command":
        candidates.append(args[0])                       # the shell string
    elif argv_mode == "arg":
        candidates.append(args[1])                       # forwarded argv
        candidates.append([args[0]])                     # path exec'd
    elif argv_mode == "spawnv":
        candidates.append(args[2])                       # forwarded argv
        candidates.append([args[1]])                     # path exec'd
    else:                                                # lpath
        slot = _LPATH_SLOT[name]
        # execlp family: os.py's forward makes the FILE argv[0]; the
        # spawnl family passes an explicit argv0 the caller chose — check
        # the path AND that explicit argv0.
        candidates.append([args[slot]])
        if name.startswith("spawn"):
            candidates.append(args[2:])
    for cand in candidates:
        reason = blocked_reason(cand)
        if reason is not None:
            raise SpawnGuardViolation(reason)
    return base(*args, **(kwargs or {}))


def _make_guarded_os(name, base, shape):
    def guarded(*args, **kwargs):
        # **kwargs is TRANSPARENCY, not a checked surface: no os spawn
        # builtin carries an argv in a keyword (the argv is always
        # positional), while 3.13's subprocess fast path demonstrably
        # passes file_actions/setsigdef keywords. The guard forwards
        # them verbatim and inspects only positionals.
        return _guard_call(name, args, base, shape, kwargs)

    guarded.__name__ = name
    guarded.__qualname__ = name
    guarded.__module__ = "os"
    return guarded


def make_guarded_os(name, base, shape=None):
    """Wrap an os-seam-shaped ``base`` with the same argv rules.

    The public seam for the pins: a canary base sits exactly where the
    real builtin would, so a forbidden argv that reaches it is a guard
    bug caught without ever exec'ing on a host with a live CLI.
    ``shape`` defaults to the table entry for ``name``.
    """
    if shape is None:
        try:
            shape = _OS_ARGV_SHAPES[name]
        except KeyError:
            raise ValueError(
                _why(f"no known argv shape for os seam {name!r} — a new "
                     "spawn API must be added to _OS_ARGV_SHAPES, never "
                     "guarded blind (t_25bc96f9)"))
    return _make_guarded_os(name, base, shape)


def install(target=None, os_target=None):
    """Guard the live ``subprocess`` and ``os`` spawn seams of a suite run.

    Returns the undo callable (restores everything this call replaced).

    ``Popen`` is replaced because ``run``/``call``/``check_output``/
    ``check_call`` look it up as a module global at CALL time, so one
    wrapper covers every entry point. The os seams are replaced too
    because they BYPASS Popen entirely — ``os.execvp`` replaces the
    process, ``os.system``/``os.popen`` go through ``/bin/sh``, and
    ``os.posix_spawn`` is what CPython's own ``Popen._execute_child``
    calls as a module global on the fast path, i.e. the exec under the
    very wrapper RT-10 first shipped. A seam absent on this platform
    (``os.startfile`` on POSIX, etc.) cannot execute and is skipped.
    ``target``/``os_target`` exist for pins; the suite never passes them.
    """
    target = subprocess if target is None else target
    os_target = os if os_target is None else os_target
    original = target.Popen

    def unguard():
        target.Popen = original

    target.Popen = make_guarded(original)

    originals = {}
    for name, shape in _OS_ARGV_SHAPES.items():
        original_fn = getattr(os_target, name, None)
        if original_fn is None:
            continue                    # absent on this platform — cannot exec
        originals[name] = original_fn
        setattr(os_target, name,
                _make_guarded_os(name, original_fn, shape))

    def unguard_all():
        unguard()
        for name, original_fn in originals.items():
            setattr(os_target, name, original_fn)

    return unguard_all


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
