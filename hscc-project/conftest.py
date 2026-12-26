# Root-level conftest: puts the repo root on sys.path so `import flightdeck`
# works without installing the package.

import os
import sys

import pytest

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
    # This leg's conftest sits at <root>/hscc-project/conftest.py — TWO
    # dirnames to the root, not three (the leg dir is the only level here).
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
    "spawn_guard.py")


def _load_spawn_guard():
    if "hscc_spawn_guard" not in _spawn_guard_sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_spawn_guard", _SPAWN_GUARD_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(f"spawn_guard.py not loadable at {_SPAWN_GUARD_PATH}")
        _mod = _spawn_guard_ilu.module_from_spec(_spec)
        _spawn_guard_sys.modules["hscc_spawn_guard"] = _mod
        _spec.loader.exec_module(_mod)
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
# This conftest sits at <root>/hscc-project/conftest.py — TWO dirnames to
# the root, matching _SPAWN_GUARD_PATH's own note.
# ---------------------------------------------------------------------------

_KANBAN_SEAL_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
    "kanban_seal.py")


def _load_kanban_seal():
    """Repo-root ``kanban_seal.py`` under the SHARED sys.modules key — the
    root conftest's recipe; two loads = two refusal classes = missed pins.

    NOTE (F1, r2 review): this twin once referenced a ``sys`` the module had
    not imported yet — a NameError in EVERY test's fixture setup (the
    hscc-project leg went 100% red, 1608 errors; collect-smoke never
    EXECUTES fixture bodies, so only a real leg run catches it). The module
    now imports sys at top (577b477bff); the twin body stays on this file's
    own ``_spawn_guard_sys`` alias convention.
    """
    if "hscc_kanban_seal" not in _spawn_guard_sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_kanban_seal", _KANBAN_SEAL_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(
                f"kanban_seal.py not loadable at {_KANBAN_SEAL_PATH}")
        _mod = _spawn_guard_ilu.module_from_spec(_spec)
        _spawn_guard_sys.modules["hscc_kanban_seal"] = _mod  # first, for self-imports
        _spec.loader.exec_module(_mod)
    return _spawn_guard_sys.modules["hscc_kanban_seal"]


@pytest.fixture(autouse=True)
def _kanban_seal_live():
    """Seal the two real kanban create doors for every test on THIS leg."""
    _unguard = _load_kanban_seal().install()
    try:
        yield
    finally:
        _unguard()
# --- end kanban seal --------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _hermetic_kanban_home(tmp_path_factory):
    """Pin the KANBAN root so no test in this leg can write the live boards dir.

    WHY THIS IS SEPARATE FROM ``_sandbox_qa_home``. Hermes resolves the board
    root through ``kanban_db.kanban_home()`` = ``HERMES_KANBAN_HOME`` env, else
    ``get_default_hermes_root()`` — which maps a PROFILE-mode HERMES_HOME
    (``<native>/.hermes/profiles/<x>``, exactly what a dispatched worker shell
    carries) back to the NATIVE home. So sandboxing HERMES_HOME does not fence
    boards whenever it resolves home — measured: with HERMES_HOME=
    ~/.hermes/profiles/devops and the board pins scrubbed, ``boards_root()``
    returned the operator's live ``~/.hermes/kanban/boards``. flightdeck owns
    real board writers (``kanban.create_board``, ``hygiene.apply_card_plan``,
    ``project_lifecycle``); a straggler test that forgets the ``_kdb`` fake (or
    runs a smoke without pytest at all) lands its throwaway board on the
    operator's live root. ``HERMES_KANBAN_HOME`` is the
    one override that wins regardless of profile layout — the same pin the
    daemon leg applies (``hscc_daemon/tests/conftest.py``
    ``_hermetic_kanban_root``).

    Deliberately NOT created: an absent root enumerates as "no boards", so an
    accidental read finds nothing instead of a half-seeded sandbox.
    ``HERMES_KANBAN_DB``/``_BOARD`` are scrubbed too: they pin a *worker's*
    board location and win over this root (see run_tests.sh SUITE_ENV_UNSET).
    """
    root = str(tmp_path_factory.mktemp("kanban-home") / "kanban-root")
    saved = {k: os.environ.pop(k, None) for k in (
        "HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT")}
    os.environ["HERMES_KANBAN_HOME"] = root
    # get_default_hermes_root memoises on (native_home, HERMES_HOME); clear it
    # so a test that patches HERMES_HOME cannot inherit an earlier root.
    try:
        import hermes_constants
        hermes_constants._default_hermes_root_memo = None
    except Exception:  # pragma: no cover — not imported by this leg normally
        pass
    yield root
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(scope="session", autouse=True)
def _sandbox_qa_home(tmp_path_factory):
    """Point HERMES_HOME at a per-session temp sandbox for the whole suite.

    qa.py's persistent-state helpers (notified set + manual-QA store) resolve
    their DEFAULT paths under ``qa_home()``, which honours HERMES_HOME when set.
    By pointing it at a fresh temp root here, every default-constructed qa call
    during the suite writes strictly under the sandbox — never the operator's
    real ``~/.flightdeck``. The env var is restored at session end.
    """
    root = str(tmp_path_factory.mktemp("qa-home"))
    old = os.environ.get("HERMES_HOME")
    # A developer shell may export the real Hermes venv; the orchpad repair
    # path must never pip-install into it from a test.
    old_python = os.environ.pop("HSCC_HERMES_PYTHON", None)
    os.environ["HERMES_HOME"] = root
    yield root
    if old is None:
        os.environ.pop("HERMES_HOME", None)
    else:
        os.environ["HERMES_HOME"] = old
    if old_python is not None:
        os.environ["HSCC_HERMES_PYTHON"] = old_python
