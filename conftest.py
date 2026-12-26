"""Repo-root pytest plugin: keep the hyphenated plugin payload dirs out of
Python's package machinery (t_0c4989d7).

WHY THIS FILE EXISTS. HSCC's plugin dirs — ``hscc-cluster``, ``hscc-api``,
``hscc-commands``, ``sparkrun-hermes``, ``comfyui-sparkrun`` — each carry an
``__init__.py`` because Hermes loads a plugin payload *as a package* (its entry
point is ``register(ctx)``), not because the directory is an importable Python
package. It cannot be: ``hscc-cluster`` is not a valid module name.

pytest does not know that. Its default directory collector turns any directory
holding ``__init__.py`` into a ``Package`` node and imports that file when the
node is set up. For a hyphenated dir the module pytest synthesizes is named
``__init__`` with no parent package, so the payload's own ``from . import
schemas`` raises::

    ImportError: attempted relative import with no known parent package

— an error that names neither the payload nor collection, and reads like a bug
in whatever the engineer just wrote.

WHEN IT BITES. Only when pytest's rootdir is the repo root, which is what
happens when ONE process collects more than one test leg:

    pytest hscc-cluster/tests/test_ops.py hscc_daemon/tests/test_plugin_manifest_drift.py

rootdir is then the common ancestor (the repo root), and the walk down to
``hscc-cluster/tests/`` passes *through* ``hscc-cluster/``, so a ``Package``
node for the payload is created and set up before any test runs. Each leg on its
own never sees it: ``hscc-cluster/tests`` carries its own ``pytest.ini`` (so its
leg's rootdir is inside it, and this file is above that leg's confcutdir and
never loaded), and the daemon leg's walk never passes through a hyphenated
payload. That is why ``scripts/run_tests.sh`` — one pytest process per leg —
never showed this, and why the failure looked new every time it was hit.

THE FIX. Collect such dirs as plain ``Dir`` nodes: pytest still recurses into
them (collecting ``hscc-cluster/tests/`` is the whole point) but never imports
the payload's ``__init__.py``. ``tryfirst`` so the short-circuit does not depend
on plugin registration order, and the guard is ``isidentifier()`` rather than a
hardcoded dir list, so a sixth hyphenated payload is covered the day it lands.

WHAT THIS DOES *NOT* CHANGE. Legs remain separate pytest processes BY DESIGN —
see the root ``pytest.ini`` comment and ``scripts/run_tests.sh``. Each leg's
conftest puts its own dir on ``sys.path`` and imports modules bare
(``import clusterlib``), so two legs in one process can still collide in
``sys.modules`` on a shared basename. This file removes one specific *cryptic*
failure mode; it does not make cross-leg runs a supported workflow.
"""

import importlib.util
from pathlib import Path

import pytest


#: The repo-root guard module, loaded once (see _load_spawn_guard).
_SPAWN_GUARD = None


def _load_spawn_guard():
    """Load the repo-root ``spawn_guard.py`` — one source, one instance.

    ``spawn_guard`` deliberately does NOT live on any sys.path (root would
    shadow ``scripts``/``tests`` names for every leg), so it is loaded by
    absolute path. The instance is cached under the SHARED
    ``sys.modules["hscc_spawn_guard"]`` key — the same key the leg conftest
    loaders use — because two loads would mean two ``SpawnGuardViolation``
    classes, and a pin's ``pytest.raises`` would miss the raised one (an
    inter-instance mismatch measured the day this shipped).
    """
    import sys

    if "hscc_spawn_guard" not in sys.modules:
        import importlib.util

        path = Path(__file__).resolve().parent / "spawn_guard.py"
        spec = importlib.util.spec_from_file_location("hscc_spawn_guard", path)
        if spec is None or spec.loader is None:      # cannot happen in-repo
            raise ImportError(f"spawn_guard.py not loadable at {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["hscc_spawn_guard"] = mod        # first, for self-imports
        spec.loader.exec_module(mod)
    return sys.modules["hscc_spawn_guard"]


@pytest.fixture(autouse=True)
def _spawn_guard():
    """RT-10: fail any test that would exec a forbidden argv (every leg).

    Wraps ``subprocess.Popen`` — the single fork primitive ``run``/``call``/
    ``check_output``/``check_call`` route through — for the duration of one
    test and raises ``SpawnGuardViolation`` BEFORE forking when argv names
    ``launchctl``, the host's LIVE ``sparkrun`` CLI, or a hermes-gateway
    argv. The block is argv-based, not module-based: no identity-passthrough
    of any exec-argv resolver survives it, because nothing below this
    wrapper forks unchecked.

    INCIDENT (2026-12-21, audit repro t_c55dd0fd): a repro stubbed
    ``health.*`` but left ``_sparkrun_exec_argv`` identity and never stubbed
    ``subprocess.Popen`` — the daemon's relaunch Popen restarted the LIVE
    :4000 proxy (down 12:47-12:51, replay healed attempt 2). Tests that
    legitimately assert spawn calls already stub the seam and intercept
    BEFORE this wrapper; the guard makes a MISSING stub loud instead of
    live. See ``spawn_guard.py`` for the full WHY.
    """
    unguard = _load_spawn_guard().install()
    try:
        yield
    finally:
        unguard()


def _load_kanban_seal():
    """Load the repo-root ``kanban_seal.py`` — one source, one instance.

    Deliberately NOT on any sys.path (a repo root on sys.path would shadow
    ``scripts``/``tests`` names for every leg), so it is loaded by absolute
    path under the SHARED ``sys.modules["hscc_kanban_seal"]`` key — the
    same recipe as ``_load_spawn_guard`` above; two loads would mean two
    ``KanbanLiveRootRefusal`` classes and a pin's ``pytest.raises`` would
    miss the raised one.
    """
    import sys

    if "hscc_kanban_seal" not in sys.modules:
        path = Path(__file__).resolve().parent / "kanban_seal.py"
        spec = importlib.util.spec_from_file_location("hscc_kanban_seal", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"kanban_seal.py not loadable at {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["hscc_kanban_seal"] = mod       # first, for self-imports
        spec.loader.exec_module(mod)
    return sys.modules["hscc_kanban_seal"]



@pytest.fixture(autouse=True)
def _kanban_seal():
    """Seal the two REAL kanban create doors for one test (every leg).

    Wraps ``subprocess.Popen`` (the door a ``hermes kanban … create``
    subprocess goes through, rules read the CHILD env it would inherit) and
    ``sqlite3.connect`` (the door a direct board write materializes
    through — ``hermes_cli.kanban_db`` or otherwise), raising
    ``KanbanLiveRootRefusal`` BEFORE the fork / BEFORE the connect when the
    attempt resolves under the LIVE Hermes root.

    INCIDENT CLASS (15 ``cap-gate-*`` cards from one unsealed card-rig run):
    the reactive guards only bite when their patched primitive is the one
    used; this is the proactive clause, installed over the real paths
    instead of a test-local stand-in. Definition order matters and is
    pinned by ``hscc_daemon/tests/test_kanban_seal_refusal_t_07048a53.py``:
    this fixture sits directly after ``_spawn_guard`` so the two Popen
    wrappers stack kanban-seal-outer, spawn-guard-inner — the rule sets are
    disjoint by argv family, so stacking order only decides which guard
    reads a spawn first, never whether the other one runs.
    """
    unguard = _load_kanban_seal().install()
    try:
        yield
    finally:
        unguard()


@pytest.hookimpl(tryfirst=True)
def pytest_collect_directory(path, parent):
    """Collect a non-importable-named payload dir as a plain directory.

    Returns ``None`` (pytest's own rules) for every directory whose name *is* a
    valid module name — including the real packages here (``hscc_daemon``,
    ``memori_byodb``, ``hscc_cli``), which must keep being ``Package`` nodes.
    """
    if path.name.isidentifier():
        return None
    try:
        has_pkginit = (path / "__init__.py").is_file()
    except PermissionError:
        # Same accommodation pytest's own collector makes for unreadable dirs.
        return None
    if not has_pkginit:
        return None
    return pytest.Dir.from_parent(parent, path=path)
