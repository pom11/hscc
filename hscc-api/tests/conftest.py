"""Shared test fixtures for hscc-api.

Puts the plugin dir on sys.path so ``import api_server`` works when this dir's
tests are run in isolation by scripts/run_tests.sh (the plugin dir name is
hyphenated and not an importable package name).
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

# A pytest process must not execv itself mid-run: the first test here that
# WRITES a hermes state.db (test_gateway_backfill.py::
# test_backfill_seeds_full_history) drives hermes_state -> context_compressor
# -> a deferred `from agent.conversation_loop import ...`, which lands on
# hermes_bootstrap's module-level launch preparation and its os.execv of a
# "selected generation" interpreter. The exec wipes the running session — rc=1
# with 0 bytes on stdout and stderr, no summary, no FAILED line, so the leg
# looks hung rather than broken. Full evidence + the upstream knob:
# scripts/run_tests.sh ("no mid-run interpreter swap", t_82fa20f5). Set before
# any hermes import below.
os.environ.setdefault("HERMES_DISABLE_LAZY_INSTALLS", "1")

import pytest  # noqa: E402

import api_server  # noqa: E402


# Seconds one boundary drain may spend signalling + joining turn workers.
_DRAIN_TIMEOUT_S = 2.0


def isolation_boundary(stamp=False):
    """Run one test-boundary over the process-global chat-job state.

    THE canonical boundary: the autouse fixture below calls it at every setup
    and teardown, and the regression tests import it so they exercise the
    boundary the suite actually runs (a copy could drift from the real thing and
    then prove nothing).

    Order is the fix and must not be reordered (t_163fa09f):
      1. DRAIN — signal every live turn worker (retire event + cancel its job
         through the real stop path) and JOIN it, so any write it was going to
         make has already happened before the store is emptied;
      2. CLEAR the job store — a mop for terminal leftovers, not the defence;
      3. RESET the event stores (process-global relay state too);
      4. ADVANCE the job generation; when ``stamp`` is set, also stamp the
         CALLING thread with the new epoch, so workers the test spawns inherit
         it and may register, while any straggler born before the boundary is
         rejected at ``_new_job`` even if the join above timed out (defence in
         depth).

    Returns the names of workers the drain could not join (empty in the normal
    case) so callers can assert on them.
    """
    import threading

    import routes_orchestrator as _ro
    import session_event

    try:
        stragglers = _ro.drain_workers(timeout=_DRAIN_TIMEOUT_S)
    except Exception:
        # Never let isolation bookkeeping fail a test run.
        stragglers = []
    try:
        with _ro._jobs_lock:
            _ro._jobs.clear()
    except Exception:
        pass
    try:
        session_event.reset_stores()
    except Exception:
        pass
    try:
        gen = _ro.advance_job_generation()
        if stamp:
            setattr(threading.current_thread(), "_hscc_job_generation", gen)
    except Exception:
        pass
    return stragglers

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
    """Seal the two real kanban create doors for every test on THIS leg.

    This leg's own doctrine makes a bare ``try: import hermes*`` a guard
    violation (test_hermes_gap_single_posture); nothing here imports
    hermes — the loader loads ONLY the repo-root seal module, by
    absolute path, exactly as _load_spawn_guard above does.
    """
    _unguard = _load_kanban_seal().install()
    try:
        yield
    finally:
        _unguard()
# --- end kanban seal --------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_chat_jobs():
    """Quiesce ALL process-global chat-job state around every test.

    ``routes_orchestrator._jobs`` is a module-level dict that outlives any one
    test, and ``_in_flight_job(project)`` scans it to decide whether a WS
    ``stop`` frame had anything to stop. Historically
    ``test_ws_relay_not_noop.py::test_stop_kind_with_nothing_in_flight_is_noop``
    passed alone and failed in full-directory runs because an EARLIER test's
    relay worker thread registered a live ``hscc`` job AFTER this fixture had
    cleared the store (instrumented proof:
    docs/audits/ws_relay_stop_noop_flake_t_163fa09f.md). The t_7cc2e7d5 fix —
    clearing before AND after — could not work: clearing a dict cannot stop an
    unjoined thread from writing it again afterwards.

    The boundary (see :func:`isolation_boundary`) drains the writers BEFORE it
    clears, and retires the epoch so late writes are rejected outright.
    """
    isolation_boundary(stamp=True)   # test body runs stamped with the live epoch
    yield
    isolation_boundary()             # drain + clear + retire this test's epoch
    # Un-stamp the (reused, process-wide) main thread so nothing outside a test
    # body can ever carry a stale epoch into a later _new_job call.
    import threading
    setattr(threading.current_thread(), "_hscc_job_generation", None)


@pytest.fixture(autouse=True)
def _clear_cluster_snapshot_cache():
    """Drop the process-wide cluster snapshot cache around every test.

    The cache is a real server cache (20 s TTL). A test that stubs a backing
    reader must never receive a previous test's snapshot, and a test that
    checks single-flight must start with no in-flight slot.
    """
    import sys

    mod = sys.modules.get("routes_cluster")
    if mod is not None:
        mod._reset_cluster_snapshot_cache()
    yield
    mod = sys.modules.get("routes_cluster")
    if mod is not None:
        mod._reset_cluster_snapshot_cache()


@pytest.fixture
def hscc_dir(tmp_path):
    """A fresh, isolated ~/.hscc stand-in for each test."""
    return str(tmp_path)


@pytest.fixture(autouse=True)
def _no_tmux_discovery(monkeypatch):
    """Default the degraded-mount tmux probe to FALSE suite-wide.

    The bridge consults a tmux probe to decide whether to mount a DEGRADED
    (tail-only) driver when the serve is down (iOS-chat-e2e 2026-10-13). In
    unit tests that probe must never shell out to the machine's real tmux
    server — on the operator's Mac it WOULD find real REPL panes and mount a
    real driver. Tests that want the probe True patch the seam themselves.
    """
    import gateway_bridge
    monkeypatch.setattr(gateway_bridge, "_tmux_repl_present",
                        lambda project: False, raising=False)
    # Same hermetic contract for the orphaned-serve port heal (iOS-chat-e2e
    # 2026-10-13): default "port is free, no occupant to probe" so no unit
    # test ever WS-probes a real serve or shells out to lsof. Heal tests
    # patch these seams themselves.
    monkeypatch.setattr(gateway_bridge, "_probe_tcp_occupied",
                        lambda port: False, raising=False)
    monkeypatch.setattr(gateway_bridge, "_serve_accepts_token",
                        lambda port, token: False, raising=False)
    monkeypatch.setattr(gateway_bridge, "_listener_cmdline",
                        lambda port: None, raising=False)
    # Same contract for the sidecar's parent-liveness watchdog (t_ed2f1abe):
    # default "no watchdog available", which is the pre-t_ed2f1abe spawn shape
    # (serve spawned directly into the test's fake Popen). Nothing in this leg
    # may spawn a real watchdog + a real child; the one case that does pins the
    # seam to the real script itself.
    monkeypatch.setattr(gateway_bridge, "_watchdog_script",
                        lambda: None, raising=False)


@pytest.fixture(autouse=True)
def _isolate_hscc(tmp_path, monkeypatch):
    """Redirect hscc-api's ~/.hscc write path to a per-test tmp dir.

    Belt-and-braces, mirroring hscc_daemon/tests/conftest.py::_isolate_hscc.
    An authenticated request stamps autodown activity via
    ``api_server._do_stamp_http_activity``, which writes
    ``~/.hscc/activity.json`` (computed at runtime through
    ``os.path.expanduser``). If an api test ever exercises an authenticated
    request without pinning hscc_dir, it would write the activity file into the
    operator's real ~/.hscc. This autouse fixture makes that impossible by
    redirecting every ``~/.hscc`` path off the live home dir for every test.

    Directory-wide belt-and-braces (covers ~/.hscc AS A WHOLE):
      (a) Patch ``os.path.expanduser`` so any ``~/.hscc/...`` path (module
          constant ``api_server.DEFAULT_HSCC_DIR`` or a runtime call like
          routes_project.py:75 or the activity stamp) resolves under the
          per-test tmp dir. Nothing outside ``~/.hscc`` is touched.
      (b) Overwrite the module-level ``api_server.DEFAULT_HSCC_DIR`` constant
          (baked in at import) too.
      (c) Redirect ``state.STATE_DIR`` to the tmp state dir (the periodic
          stream funnel — the activity marker is NOT written there).
    """
    base = str(tmp_path / "hscc")

    # (a) Runtime expanduser redirect for the whole ~/.hscc directory tree.
    real_hscc = os.path.expanduser("~/.hscc")
    _real_expanduser = os.path.expanduser

    def _redirect_expanduser(path):
        expanded = _real_expanduser(path)
        if expanded == real_hscc:
            return base
        if expanded.startswith(real_hscc + os.sep):
            return os.path.join(base, expanded[len(real_hscc) + 1:])
        return expanded

    monkeypatch.setattr(os.path, "expanduser", _redirect_expanduser)

    # (b) Module-level constant baked in at import — overwrite. The api tests
    # always pass an explicit hscc_dir, so DEFAULT_HSCC_DIR is only a fallback;
    # still pin it so a forgotten path can never reach the live home dir.
    monkeypatch.setattr(api_server, "DEFAULT_HSCC_DIR", base, raising=False)

    # (c) The write_state funnel.
    from hscc_daemon import state
    monkeypatch.setattr(state, "STATE_DIR",
                        os.path.join(base, "state"), raising=False)


@pytest.fixture(autouse=True)
def _reset_health_cache():
    """Start every test with an empty in-process health snapshot (t_7babf634).

    ``health_cache`` keeps the verify snapshot in a module global so the
    ``/v1/health`` hot path never reads the disk. That is exactly what makes it
    test-polluting: a verdict recorded by one test would answer the next
    test's ``GET /v1/health``, so an assertion about "the verify I just stubbed"
    could silently pass on a neighbour's cache. The on-disk file needs no
    handling here — the autouse ``_isolate_hscc`` fixture already redirects
    ``~/.hscc`` into this test's own tmp dir.
    """
    import health_cache

    health_cache.reset_state()
    yield
    health_cache.reset_state()


@pytest.fixture(scope="session", autouse=True)
def _hermetic_kanban_home(tmp_path_factory):
    """Pin the KANBAN root so no test in this leg reaches the live boards dir.

    Same fence as ``hscc-project/conftest.py::_hermetic_kanban_home`` and the
    daemon leg's ``_hermetic_kanban_root``. This leg needs it because
    ``routes_orchestrator.py``'s busy-signal pass-through (``_busy_kanban_db``
    -> autodown's kanban loader) reads the operator's live boards whenever a
    case exercises the busy signal without injecting a fake lib.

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
    ``pytest hscc-api/tests`` run, which has no runner.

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
    # A sys.modules lookup, not try/import/except: this leg's own
    # test_hermes_gap_single_posture guard makes ANY `try: import hermes*` a
    # red here, and the lookup is the same behaviour — a module not yet
    # imported has no memo (its first get_default_hermes_root call reads the
    # fenced env).
    _hc = sys.modules.get("hermes_constants")
    if _hc is not None:
        setattr(_hc, "_default_hermes_root_memo", None)
    yield root
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
