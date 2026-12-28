import os
import sys
import tempfile

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

# A pytest process must not execv itself mid-run. Importing hermes code deep
# inside a test (here: the video-gen e2e file pulling in agent.* ) can reach
# hermes_bootstrap's module-level launch preparation, which os.execv's the
# whole interpreter when this python is not hermes' selected dependency
# generation — the session vanishes with rc=1, no summary, no FAILED lines,
# nothing on stderr. Full evidence + the upstream knob: scripts/run_tests.sh
# ("no mid-run interpreter swap", t_82fa20f5). Direct `pytest
# hscc-bootstrap/tests` runs must be as safe as the runner's.
os.environ.setdefault("HERMES_DISABLE_LAZY_INSTALLS", "1")

# Direct `pytest hscc-bootstrap/tests` runs must be as fast as the runner's, for
# the same reason as the line above: enable_plugins.enable() ends with a real
# urlopen(timeout=5) of the compaction endpoint, and the fallback COMPACT_URL
# this conftest selects (via the pinned HSCC_SERVING_JSON below) is unreachable,
# so each enable() case would burn the full 5 s. 66 cases = 333 s = 48 % of the
# leg. scripts/run_tests.sh exports the same knob for the children it spawns.
os.environ.setdefault("HSCC_SKIP_COMPACT_PROBE", "1")


# ── hermeticity guard (t_9462260b) ───────────────────────────────────────────
# Every suite here runs in the *worker env*, which exports HERMES_HOME at the
# live profile. enable_plugins binds HOOKS_DIR / CLUSTER_GUARD_DST from that
# variable at import, so any test that calls enable() without patching those
# names writes a real .bak-<stamp> into the operator's hooks/ — measured
# fallout: the live cluster-guard rollback point was replaced 9x in one test
# run, each overwrite destroying the previous backup, and the truncated-write
# bug (fixed in this card) zeroed 9 of them.
#
# So: before any test module imports the bootstrap writers, point their
# live-state destinations at a throwaway dir. Individual tests that want a
# specific destination keep monkeypatching it themselves — monkeypatch wins,
# because it runs after this. This only closes the "forgot to patch" path.
def _hooks_redirect_target():
    sandbox = tempfile.mkdtemp(prefix="hscc-bootstrap-tests-")
    hooks = os.path.join(sandbox, "hooks")
    os.makedirs(hooks, exist_ok=True)
    return sandbox, hooks


_SANDBOX, _SANDBOX_HOOKS = _hooks_redirect_target()

# ── serving.json redirect (t_417610e6) ──────────────────────────────────────
# enable_plugins now DERIVES COMPACT_URL / the aux-repair policy from
# ~/.hscc/serving.json at import (uniform_pool -> proxy route + repair armed).
# Left live, the suite's answers would depend on whatever template the operator
# last applied: the legacy tests below pin the no-serving.json fallback form
# (node-direct default, repair disarmed) and would flip on a pool host. Pin the
# path at a missing file — deterministic fallback mode for every test — and let
# tests that want a plan shape monkeypatch the derived constants explicitly
# (test_aux_routing_serving.py). importlib.reload() re-reads this SAME env
# value, so reload tests stay in fallback mode too.
os.environ.setdefault("HSCC_SERVING_JSON",
                      os.path.join(_SANDBOX, "no-serving.json"))


def _apply_hooks_redirect(module):
    module.HOOKS_DIR = _SANDBOX_HOOKS
    module.CLUSTER_GUARD_DST = os.path.join(_SANDBOX_HOOKS, "cluster-guard.py")
    module.CLUSTER_GUARD_COMMAND = "python3 " + module.CLUSTER_GUARD_DST
    module._CLUSTER_GUARD_SANDBOX = _SANDBOX


def _redirect_bootstrap_writes():
    try:
        import enable_plugins
    except ImportError:  # pragma: no cover - import ordering safety net
        return
    _apply_hooks_redirect(enable_plugins)


_redirect_bootstrap_writes()


import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _remove_import_time_sandbox():
    """t_176572a3: the import-time sandbox used to leak (hscc-bootstrap-tests-*)."""
    yield
    import shutil
    shutil.rmtree(_SANDBOX, ignore_errors=True)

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
def _hooks_redirect_survives_reload():
    """Re-apply the redirect after every test.

    test_enable_plugins reloads the module (importlib.reload) to re-read model
    aliases from a clean env — which re-executes the module body and RE-BINDS
    HOOKS_DIR/CLUSTER_GUARD_DST straight from the exported HERMES_HOME, wiping
    the redirect above. Measured with only the import-time redirect: backups
    kept appearing in the live profile hooks/ mid-suite (stamps 5 s apart,
    count pinned at keep-3 by the new pruning) for every enable() case after
    the first reload. Restoring in teardown puts the sandbox back before the
    next test runs, without touching the reload tests' own assertions (they
    finish first and only read model constants).
    """
    yield
    import sys
    module = sys.modules.get("enable_plugins")
    if module is not None and getattr(module, "_CLUSTER_GUARD_SANDBOX", None) != _SANDBOX:
        _apply_hooks_redirect(module)


@pytest.fixture(scope="session", autouse=True)
def _hermetic_kanban_home(tmp_path_factory):
    """Pin the KANBAN root so no test in this leg reaches the live boards dir.

    Same fence as ``hscc-project/conftest.py::_hermetic_kanban_home`` and the
    daemon leg's ``_hermetic_kanban_root``. This leg needs it because
    ``main_board.py``'s doctor reads (``get_current_board`` and the board
    checks) resolve Hermes' real kanban library whenever a case does not
    inject a fake — a straggler read then lands on the operator's live boards.

    WHY ``HERMES_KANBAN_HOME`` and not a sandboxed ``HERMES_HOME``: the board
    root is ``kanban_db.kanban_home()`` = that env, else
    ``get_default_hermes_root()`` — which maps a PROFILE-mode HERMES_HOME
    (exactly what a dispatched worker shell carries) back to the NATIVE home.
    So HERMES_HOME sandboxing does not fence boards; ``HERMES_KANBAN_HOME`` is
    the one override that wins regardless of profile layout.

    Deliberately NOT created: an absent root enumerates as "no boards", so an
    accidental read finds nothing instead of a half-seeded sandbox. The worker
    location pins are scrubbed too (they win over the root);
    scripts/run_tests.sh scrubs them at the runner level for the leg AND its
    children, this fixture is the in-suite floor for a direct
    ``pytest hscc-bootstrap/tests`` run, which has no runner.

    Doctrine (run_tests.sh, t_7e143e04): a test that newly FAILS with this pin
    armed was passing while reading the operator's live board — a test bug to
    fix here, never a reason to keep the pin.
    """
    root = str(tmp_path_factory.mktemp("kanban-home") / "kanban-root")
    saved = {k: os.environ.pop(k, None) for k in (
        "HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT")}
    os.environ["HERMES_KANBAN_HOME"] = root
    # get_default_hermes_root memoises on (native_home, HERMES_HOME); clear it
    # so a test that patches HERMES_HOME cannot inherit an earlier root.
    # A sys.modules lookup, not try/import/except: the SAME shape the
    # hscc-api leg needs (its test_hermes_gap_single_posture guard makes ANY
    # `try: import hermes*` a red there), and the lookup is the same
    # behaviour — a module not yet imported has no memo (its first
    # get_default_hermes_root call reads the fenced env).
    _hc = sys.modules.get("hermes_constants")
    if _hc is not None:
        setattr(_hc, "_default_hermes_root_memo", None)
    yield root
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# --- RT-10 doctor bare-sparkrun seams (t_d3567f87) --------------------------
@pytest.fixture(autouse=True)
def _doctor_seams_default_no_data():
    """Deterministic no-data defaults for doctor's two BARE-sparkrun seams.

    RT-10 made a bare ``sparkrun`` argv raise at the exec layer on EVERY
    host, but doctor swallows FileNotFoundError and not a guard refusal —
    so an unstubbed `_run_cluster_status` / `_run_cluster_list` face was
    locally invisible (dead argv, swallowed) yet LOUD on CI (a runner-local
    sparkrun exec'd, or the guard fired). "" / "[]" are the documented
    no-data answers. Plain setattr here runs BEFORE a test's own
    monkeypatch fixture, so a test that stubs these seams itself wins.
    """
    try:
        import doctor
    except ImportError:
        yield
        return
    saved = (doctor._run_cluster_status, doctor._run_cluster_list)
    doctor._run_cluster_status = lambda cluster: ""
    doctor._run_cluster_list = lambda: "[]"
    try:
        yield
    finally:
        doctor._run_cluster_status, doctor._run_cluster_list = saved
# --- end RT-10 doctor bare-sparkrun seams -----------------------------------

# t_598fae61: the caps DIRECTIVES (HSCC_MAX_IN_PROGRESS / _PER_PROFILE) are
# read at CALL time by _ensure_kanban_routing's _caps_env_override — an
# operator value inherited from a gateway-spawned shell would silently move
# existing caps inside tests. Every test starts directive-free; tests that
# pass a directive setenv it themselves (the reload-based cap-default pins
# remain: a directive-free floor is exactly what they assume).
@pytest.fixture(autouse=True)
def _caps_directive_scrub(monkeypatch):
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS", raising=False)
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", raising=False)
