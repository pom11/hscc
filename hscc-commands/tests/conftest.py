import os
import sys

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_PARENT = os.path.dirname(_PLUGIN_DIR)
# Import the plugin as a package: `import hscc_commands` (dir is hscc-commands,
# so expose it under an underscore alias on a temp path).
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import pytest

# One shared fence module, one home: hscc-cluster/tests/sparkrun_fence.py (where
# the leak lived). Loaded here by absolute path because each plugin suite runs in
# its OWN pytest process (scripts/run_tests.sh) with its own sys.path, and a
# second copy of a safety fixture is exactly how the two copies drift apart.
# An absent module is a loud collection error, never a silently unfenced suite.
def _load_sparkrun_fence():
    import importlib.util

    candidates = [os.path.join(_PARENT, "hscc-cluster", "tests", "sparkrun_fence.py"),
                  os.path.join(os.path.expanduser("~"), ".hermes", "plugins",
                               "hscc-cluster", "tests", "sparkrun_fence.py")]
    for path in candidates:
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location("sparkrun_fence", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules["sparkrun_fence"] = mod
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError(
        "sparkrun fence module not found (looked in: "
        + ", ".join(candidates)
        + ") — refusing to run this suite unfenced (t_be4b94ca: literal-argv "
          "`sparkrun proxy stop` SIGTERM'd the operator's live :4000 proxy)."
    )


sparkrun_fence = _load_sparkrun_fence()

# ---------------------------------------------------------------------------
# RT-10 spawn guard (t_d3567f87) — the module behind the ROOT conftest's
# autouse wrapper, exposed to this leg's tests as a fixture. The live
# install/teardown is the root conftest's `_spawn_guard` autouse fixture;
# this block only loads the shared source (repo-root spawn_guard.py —
# never widened onto sys.path, loaded by absolute path like the
# sparkrun_fence loader above where one exists) so this leg carries its own
# copy of the pin tests (test_spawn_guard.py). A leg that cannot load the
# guard fails its pins loudly — a silently-unapplied guard is the failure
# class RT-10 exists for.
# ---------------------------------------------------------------------------
import importlib.util as _spawn_guard_ilu

_SPAWN_GUARD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
    "spawn_guard.py")


def _load_spawn_guard():
    # Cache key is the MODULE NAME, not the path: a path-keyed cache re-execs
    # a fresh copy on every call, and two SpawnGuardViolation classes means a
    # pin's pytest.raises misses the raised one (measured, t_d3567f87).
    if "hscc_spawn_guard" not in sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_spawn_guard", _SPAWN_GUARD_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(f"spawn_guard.py not loadable at {_SPAWN_GUARD_PATH}")
        _mod = _spawn_guard_ilu.module_from_spec(_spec)
        sys.modules["hscc_spawn_guard"] = _mod
        _spec.loader.exec_module(_mod)
    return sys.modules["hscc_spawn_guard"]


@pytest.fixture()
def spawn_guard():
    """The RT-10 guard module (blocked_reason / make_guarded / install)."""
    return _load_spawn_guard()


@pytest.fixture(autouse=True)
def _spawn_guard_live():
    """Install the spawn guard for every test on THIS leg.

    The root conftest carries the same autouse; a leg whose top-level
    ``conftest`` module identity shadows the root's (hscc-project puts the
    repo root on sys.path; measured on t_d3567f87) otherwise loses the
    root's registration. Installing twice is HARMLESS — the guard's check
    is idempotent (a blocked argv raises at the outermost wrapper; an
    allowed one passes both), and the unguard restores symmetrically.
    """
    _unguard = _load_spawn_guard().install()
    try:
        yield
    finally:
        _unguard()
# --- end RT-10 spawn guard --------------------------------------------------
@pytest.fixture(autouse=True)
def _fence_sparkrun_argv(monkeypatch):
    """Fence literal-argv sparkrun calls for EVERY test in this suite.

    ``cmdlib`` is self-contained by design and shells out to ``sparkrun`` with
    literal argv (``SPARKRUN = "sparkrun"``, ``_run([SPARKRUN, "stop", ...])``,
    ``restart_one``'s ``sparkrun run --no-follow --ensure``) — invisible to the
    daemon's ``HSCC_SPARKRUN_BIN`` fence. On this host the real CLI is on PATH,
    so an unpatched call here would stop/restart live fleet containers. Same
    doctrine and same shared helper as hscc-cluster/tests/conftest.py
    (t_be4b94ca — the live proxy :4000 SIGTERM incident).
    """
    sparkrun_fence.install(monkeypatch)


_fence_reported = set()


@pytest.fixture(autouse=True)
def _fence_guard():
    """Fail the test that tried to reach the live sparkrun argv.

    install() alone only BLOCKS — without this the blocked call returns a fake
    empty result and the test goes on passing while the leak stays invisible.
    Same enforcement + report as hscc-cluster/tests/conftest.py.
    """
    yield
    fresh = []
    for e in sparkrun_fence.unexpected_blocked():
        key = (tuple(e["argv"]), e["why"])
        if key not in _fence_reported:
            _fence_reported.add(key)
            fresh.append(e)
    if fresh:
        raise AssertionError(
            "SPARKRUN FENCE GUARD: a test/fixture tried to exec the operator's "
            f"live sparkrun CLI: {[e['argv'] for e in fresh]}. Fake "
            "cmdlib.subprocess.run instead — t_be4b94ca.")


def pytest_terminal_summary(terminalreporter):
    """The fence's session report is part of the visible output, every run."""
    lines = sparkrun_fence.report().splitlines()
    terminalreporter.write_sep("=", lines[0])
    for line in lines[1:]:
        terminalreporter.write_line(line)
