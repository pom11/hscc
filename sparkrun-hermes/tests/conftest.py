import os
import sys

import pytest

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)


# Sparkrun argv fence (t_be4b94ca — live proxy SIGTERM incident): execlib is a
# `sparkrun ...` passthrough, so an un-faked call here would exec the operator's
# real CLI (including `proxy stop`, which SIGTERMs the live :4000 balancer).
# Tests fake execlib.subprocess.run themselves; a wrapper is invisible to them.
def _load_sparkrun_fence():
    import importlib.util

    _parent = os.path.dirname(_PLUGIN_DIR)
    candidates = [os.path.join(_parent, "hscc-cluster", "tests", "sparkrun_fence.py"),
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
        + ") — refusing to run this suite unfenced (t_be4b94ca).")


_sparkrun_fence = _load_sparkrun_fence()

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
import sys as _spawn_guard_sys

_SPAWN_GUARD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
    "spawn_guard.py")


def _load_spawn_guard():
    if "hscc_spawn_guard" not in _spawn_guard_sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_spawn_guard", _SPAWN_GUARD_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(f"spawn_guard.py not loadable at {_SPAWN_GUARD_PATH}")
        _mod = _spawn_guard_ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _spawn_guard_sys.modules["hscc_spawn_guard"] = _mod
    return _spawn_guard_sys.modules["hscc_spawn_guard"]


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

# ---------------------------------------------------------------------------
# RT-10's kanban twin: hermetic-seal re-install for THIS leg — same
# shadowing hazard, same symmetric idempotence as the spawn guard above.
# ---------------------------------------------------------------------------

_KANBAN_SEAL_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
    "kanban_seal.py")


def _load_kanban_seal():
    """Repo-root ``kanban_seal.py`` under the SHARED sys.modules key — the
    root conftest's recipe; two loads = two refusal classes = missed pins."""
    if "hscc_kanban_seal" not in sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_kanban_seal", _KANBAN_SEAL_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(
                f"kanban_seal.py not loadable at {_KANBAN_SEAL_PATH}")
        _mod = _spawn_guard_ilu.module_from_spec(_spec)
        sys.modules["hscc_kanban_seal"] = _mod      # first, for self-imports
        _spec.loader.exec_module(_mod)
    return sys.modules["hscc_kanban_seal"]


@pytest.fixture(autouse=True)
def _kanban_seal_live():
    """Seal the two real kanban create doors for every test on THIS leg."""
    _unguard = _load_kanban_seal().install()
    try:
        yield
    finally:
        _unguard()
# --- end kanban seal --------------------------------------------------------


@pytest.fixture(autouse=True)
def _fence_sparkrun_argv(monkeypatch):
    """Block any test that would exec the operator's real sparkrun CLI."""
    _sparkrun_fence.install(monkeypatch)


_fence_reported = set()


@pytest.fixture(autouse=True)
def _fence_guard():
    """Fail the test/fixture that tried to reach the live sparkrun argv."""
    yield
    fresh = []
    for e in _sparkrun_fence.unexpected_blocked():
        key = (tuple(e["argv"]), e["why"])
        if key not in _fence_reported:
            _fence_reported.add(key)
            fresh.append(e)
    if fresh:
        raise AssertionError(
            "SPARKRUN FENCE GUARD: a test/fixture tried to exec the operator's "
            f"live sparkrun CLI: {[e['argv'] for e in fresh]}. Fake "
            "execlib.subprocess.run instead — t_be4b94ca.")


def pytest_terminal_summary(terminalreporter):
    """The fence's session report is part of the visible output, every run."""
    lines = _sparkrun_fence.report().splitlines()
    terminalreporter.write_sep("=", lines[0])
    for line in lines[1:]:
        terminalreporter.write_line(line)
