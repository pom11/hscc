"""Shared test fixtures for hscc_daemon unit tests.

Usage::

    # For state module:
    def test_something(tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import state
        monkeypatch.setattr(state, "STATE_DIR", str(tmp_hfcc_dir / "state"))
        state.ensure_state_dir()
        ...

    # For lifecycle module:
    def test_watchdog(tmp_hfcc_dir, monkeypatch):
        from hscc_daemon.lifecycle import save_watchdog_block
        monkeypatch.setattr("hscc_daemon.lifecycle.WATCHDOG_BLOCK_FILE",
                            str(tmp_hfcc_dir / "watchdog-block.json"))
        ...
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Sparkrun argv fence (t_be4b94ca — live proxy SIGTERM incident)
# ---------------------------------------------------------------------------
#
# The existing `_hermetic_sparkrun_resolution` fixture (further down) pins
# HSCC_SPARKRUN_BIN so every path that resolves through hscc_daemon.sparkrun_bin
# execs a per-test fake. It cannot see literal-argv calls — and this package has
# two: cluster_live.HostStream runs `["sparkrun", "cluster", "monitor", ...]`
# via subprocess.Popen, and serving's command constants are plain argv lists.
# The shared fence wrapper (same helper the hscc-cluster suite fences with, and
# the module whose absence must fail collection loudly) closes exactly that gap:
# a sparkrun argv that resolves to the operator's LIVE CLI raises instead of
# exec'ing; the HSCC_SPARKRUN_BIN fake resolves under tmp_path and passes.

def _load_sparkrun_fence():
    import importlib.util

    _here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        # repo layout: <repo>/hscc_daemon/tests -> <repo>/hscc-cluster/tests
        os.path.join(_here, os.pardir, os.pardir, "hscc-cluster", "tests",
                     "sparkrun_fence.py"),
        # deployed layout: ~/.hermes/plugins/hscc_daemon/tests -> ...
        os.path.join(os.path.expanduser("~"), ".hermes", "plugins",
                     "hscc-cluster", "tests", "sparkrun_fence.py"),
    ]
    for path in candidates:
        path = os.path.abspath(path)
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
        + ") — refusing to run this suite unfenced (t_be4b94ca)."
    )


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
        _spawn_guard_sys.modules["hscc_spawn_guard"] = _mod
        _spec.loader.exec_module(_mod)
    return _spawn_guard_sys.modules["hscc_spawn_guard"]


@pytest.fixture()
def spawn_guard():
    """The RT-10 guard module (blocked_reason / make_guarded / install)."""
    return _load_spawn_guard()


@pytest.fixture(autouse=True)
def _release_rotating_logs(tmp_path):
    """Return every rotating-log fd this test opened under its own tmp_path.

    WHY (t_98451317). ``daemon_ops._get_logger`` caches one
    Logger/handler pair per ABSOLUTE log path, and each pair is pinned
    three ways (registry dict, Logger.handler list, logging's own
    manager). Nothing used to release them, so every tmp log path a test
    opened stayed open for the whole leg — 234 of 243 fds at the leg's
    end (t_f6db88e9), growing with test count.

    Scope is deliberately narrow: only registry entries whose path lives
    under THIS test's tmp_path are released, never a global clear. Real
    long-lived paths (~/.hscc/daemon.log for a non-hermetic process) are
    not a fixture's to close; a test's tmp dir going away IS. The release
    helper itself lives in the module (daemon_ops.release_rotating) so
    non-test callers get the same lifecycle, and
    ``test_rotating_release_surface_law.py`` fails this leg if the hook
    here is removed.
    """
    yield
    from hscc_daemon import daemon_ops
    root = os.path.abspath(str(tmp_path))
    with daemon_ops._handlers_lock:
        stale = [p for p in daemon_ops._handlers
                 if p == root or p.startswith(root + os.sep)]
    for path in stale:
        daemon_ops.release_rotating(path)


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
# RT-10's kanban twin: the hermetic-seal autouse (root conftest _kanban_seal)
# re-installed on THIS leg for the SAME reason as the spawn guard above —
# the shadowing that lost RT-10 loses the seal identically, and the
# install/unguard pair is symmetric and idempotent (kanban_seal.install
# returns its own undo; stacking two is stacking two spawn guards).
# ---------------------------------------------------------------------------

_KANBAN_SEAL_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
    "kanban_seal.py")


def _load_kanban_seal():
    """Repo-root ``kanban_seal.py`` under the SHARED sys.modules key —
    the root conftest's own recipe; two loads would mean two
    ``KanbanLiveRootRefusal`` classes and a pin's ``pytest.raises`` would
    miss the raised one."""
    if "hscc_kanban_seal" not in sys.modules:
        _spec = _spawn_guard_ilu.spec_from_file_location(
            "hscc_kanban_seal", _KANBAN_SEAL_PATH)
        if _spec is None or _spec.loader is None:
            raise ImportError(f"kanban_seal.py not loadable at {_KANBAN_SEAL_PATH}")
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


@pytest.fixture(autouse=True)
def _hermetic_nas_ping(monkeypatch):
    """Default-stub the NAS timeout-classifier ping (health._host_answers_ping).

    The seam is consulted ONLY when a NAS probe hits its timeout, and a real
    exec would put ICMP against the operator's NAS host inside the suite.
    The default is NEUTRAL — None, 'never told' — which reproduces the
    PRE-change timeout semantics exactly (a bare unnamed timeout, neither
    'nas-down' nor a wedge, no latch); a default of False would instead
    silently name every forgetful future timeout test 'nas-down'. A test
    that wants a named face installs its own answer (a test-body
    monkeypatch overrides this autouse), per the hscc-daemon-ambient-seam-
    stub rule.
    """
    from hscc_daemon import health
    monkeypatch.setattr(health, "_host_answers_ping", lambda: None)
    assert health._host_answers_ping() is None, "NAS ping seal did not stick"


_fence_reported = set()


@pytest.fixture(autouse=True)
def _fence_guard():
    """Fail the test (or fixture) that tried to reach the live sparkrun argv.

    See hscc-cluster/tests/conftest.py::_record_sparkrun_calls for why this
    enforcement lives in a fixture teardown and not in a session-finish hook.
    """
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
            f"live sparkrun CLI: {[e['argv'] for e in fresh]}. Resolve through "
            "sparkrun_bin (pinned hermetic by _hermetic_sparkrun_resolution) or "
            "patch the seam — t_be4b94ca."
        )


def pytest_terminal_summary(terminalreporter):
    """The fence's session report is part of the visible output, every run."""
    lines = _sparkrun_fence.report().splitlines()
    terminalreporter.write_sep("=", lines[0])
    for line in lines[1:]:
        terminalreporter.write_line(line)


# ---------------------------------------------------------------------------
# Live `gh` PR/CI probe fence (t_18318fd9)
# ---------------------------------------------------------------------------
#
# `autodown._screen_prci` shells out to `gh` twelve times over
# DEFAULT_PRCI_REPOS, and TWO read-only CLI paths reach it without any
# injection point: `autodown_cli._cmd_status` evaluates `_has_active_pr_ci()`
# to report the interlock, and `hscc kanban stale` shares the same enumeration.
# A single transient GitHub API failure on this host then flipped test results
# — the ~1-in-2 `test_status_json_names_blocking_tasks` flake — and the WARN
# the fail-safe logs used to land on stdout and corrupt the `--json` payload.
#
# A test suite whose result depends on the operator's GitHub reachability is not
# a test suite. This fence makes that structurally impossible, mirroring the
# sparkrun fence directly above: a probe that would exec the real `gh`
# (no injected `run`) is BLOCKED and reported at teardown, while a probe given
# an injected runner — hermetic by construction, the pattern
# test_autodown.py's `_screen_prci` stubs use — passes through untouched.
#
# Blocked probes return `_PRCI_UNREACHABLE` rather than raising: that is the
# production fail-safe value, so a test that trips the fence still sees the
# honest "cannot verify ⇒ treat as active" behaviour instead of an exception
# swallowed by `_has_active_pr_ci`'s `except Exception`.

# Teardown-guard bookkeeping, module-level so it survives across tests in the
# session (same shape as the sparkrun fence's _fence_reported above).
_gh_probe_avoids = 0
_gh_probe_reported = set()


@pytest.fixture(autouse=True)
def _fence_live_gh_probes(request, monkeypatch):
    """Block any test that would exec the real `gh` PR/CI probes (t_18318fd9).

    Mirrors _fence_sparkrun_argv/_fence_guard directly above: install during
    setup, enforce in teardown. The currently-bound ``_screen_prci`` is
    captured BEFORE this fixture's patch, so a probe with an injected ``run``
    (hermetic by construction) still runs the real screen logic byte-for-byte.
    """
    global _gh_probe_avoids
    from hscc_daemon import autodown
    # Whatever is bound now is the most-real available: conftest autouse
    # fixtures run before module-level ones, so a module stub (test_autodown.py)
    # still wins for its own tests, and this fence never double-wraps.
    real = autodown._screen_prci

    hits = []

    def fenced(repos=None, run=None, _now=None):
        global _gh_probe_avoids
        if run is not None:
            # Hermetic by construction — an injected runner never touches the
            # network, so the real screen is passed straight through.
            return real(repos=repos, run=run, _now=_now)
        hits.append(tuple(repos) if repos else "DEFAULT_PRCI_REPOS")
        _gh_probe_avoids += 1
        return autodown._PRCI_UNREACHABLE  # fail-safe, and no network I/O

    monkeypatch.setattr(autodown, "_screen_prci", fenced)
    yield
    if hits:
        key = request.node.nodeid
        if key not in _gh_probe_reported:
            _gh_probe_reported.add(key)
            raise AssertionError(
                f"GH PROBE FENCE GUARD: this test reached the live `gh` PR/CI "
                f"screen ({len(hits)} unstubbed probe call(s) over "
                f"{hits[0]}). Stub the interlock — "
                "monkeypatch autodown._has_active_pr_ci / _screen_prci — so the "
                "result cannot depend on this host's GitHub reachability "
                "(t_18318fd9)."
            )


def pytest_terminal_summary(terminalreporter):
    """The fence reports are part of the visible output, every run."""
    lines = _sparkrun_fence.report().splitlines()
    terminalreporter.write_sep("=", lines[0])
    for line in lines[1:]:
        terminalreporter.write_line(line)
    terminalreporter.write_line(
        f"GH PROBE FENCE: {_gh_probe_avoids} live `gh` PR/CI probe call(s) "
        "blocked from reaching the network in this run "
        "(0 = no test depended on GitHub)."
    )


# ---------------------------------------------------------------------------
# Autouse ~/.hscc isolation (RELEASE BLOCKER regression)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_hscc(tmp_path, monkeypatch):
    """Redirect EVERY ~/.hscc write path to a per-test tmp dir.

    Runs for EVERY test in the package (autouse), so no test can reach the
    operator's real ~/.hscc even when it forgets to patch individually.

    Why this exists (RELEASE BLOCKER): test_daemon_ops.py patched
    ``autodown.load_config`` to return {"enabled": True} but did NOT patch
    ``save_config`` / ``autodown.AUTODOWN_FILE``. Phase 6 added activity probes
    to ``cycle()``, so the timing had ``record_activity()`` running during
    those tests, calling the PATCHED loader and ``save_config``-ing the partial
    3-key dict straight to the REAL ``~/.hscc/autodown.json`` — silently arming
    idle-teardown on the live cluster. A later variant leaked into the LIVE
    ``~/.hscc/watchdog-block.json`` (test_trigger.py / test_health.py did not
    patch ``lifecycle.WATCHDOG_BLOCK_FILE``): the suite wrote
    {"blocked": true, "intentional": "autodown"} over the real block, silently
    disabling cluster supervision for ~1 hour.

    Belt-and-braces, covering the DIRECTORY AS A WHOLE:
      (a) Patch ``os.path.expanduser`` so any ``~/.hscc/...`` path computed at
          RUNTIME (function-scoped ``expanduser`` calls, e.g.
          lifecycle.py:30/:87, verify.py:132, daemon_ops usage) resolves under
          the per-test tmp dir. Everything outside ``~/.hscc`` is delegated to
          the real expanduser unchanged.
      (b) Patch every module-level ``~/.hscc``-rooted constant (each module
          computes its own copy at IMPORT time, so they are already baked in
          before this fixture runs and must be overwritten explicitly). See
          ``_module_attrs()`` — the enumerated audit in the card. The same
          list also carries the ``$HOME``-rooted constants that live OUTSIDE
          ``~/.hscc`` and therefore escape (a) by construction — today
          ``event_driven.PLIST_DIR`` = ``~/Library/LaunchAgents`` (t_35d9f6ea),
          plus install.py's launchd/systemd paths and
          ``api_launchd.API_PLIST_PATH`` (t_2f09d480; see the seal pin below),
          because those writers REMOVE/WRITE the operator's live supervisor
          units.
      (c) Redirect ``state.STATE_DIR`` to the tmp state dir too, so the common
          ``state.write_state`` funnel can never reach ``~/.hscc/state``.

    Function-scoped monkeypatch is torn down after each test, and any test
    that patches its own tmp path simply overrides (LIFO teardown → the test's
    patch wins during the test).
    """
    base = str(tmp_path / "hscc")

    from hscc_daemon import (
        autodown, daemon_ops, desktop, dispatcher_wedge, hscc, lifecycle,
        post_boot, recover, state, trigger,
    )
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

    # (b) Module-level constants already computed at import — overwrite each.
    def _module_attrs():
        from hscc_daemon import (
            api_launchd,
            autodown, cli as hscc_cli, daemon_ops, daemon_singleton, desktop,
            event_driven, install,
            health,
            heal_breaker, heal_lease,
            hscc, kanban_live, lifecycle, node_pauses,
            proxy_log_archive,
            report_audit,
            serving, state, trigger, update_check, usage,
        )
        def p(sub):
            return os.path.join(base, sub)
        return [
            # autodown.py
            (autodown, "AUTODOWN_FILE", p("autodown.json")),
            (autodown, "AUTODOWN_LOCK", p("autodown.lock")),
            # daemon_singleton.py (t_52bd498e) — the daemon-loop
            # single-instance claim. This MUST be redirected: every
            # run_daemon_loop / cmd_start / cmd_start_daemon test path takes
            # and releases it, so an unredirected path would write a LIVE
            # claim into the operator's real ~/.hscc (visible to the
            # no-live-leak audit as a new file) and could suppress the real
            # daemon's next start.
            (daemon_singleton, "DAEMON_LOCK", p("daemon.lock")),
            # Hermetic twin scan: the suite must never observe the OPERATOR's
            # live process table (a real second loop on the dev box would
            # make cmd_status print the twin line and break byte-comparison
            # tests — flaky-by-environment). Pin the override to 0; tests
            # that want a specific count set _SCAN_OVERRIDE themselves.
            (daemon_singleton, "_SCAN_OVERRIDE", 0),
            # Hermetic holder adjudication (t_52bd498e): no test may run
            # `ps -o lstart` / os.kill against pids on the operator's host.
            # Constant start string + empty foreign-alive set ⇒ every planted
            # foreign holder adjudicates DEAD ("stale", breakable), every
            # self-claim adjudicates "mine"; tests needing a live foreign
            # holder set both seams per-test.
            (daemon_singleton, "_PS_START_OVERRIDE", "Mon Jan  1 00:00:00 2024"),
            (daemon_singleton, "_FAKE_ALIVE_PIDS", frozenset()),
            # cli.py — fork-emulating tests must never sit in the real
            # verdict-pipe select(); 0 ⇒ EOF/None path → classic panel.
            # (Verified separately: with no real children the pipe EOFs
            # immediately anyway, this pin is the no-flake guarantee.)
            (hscc_cli, "_START_VERDICT_TIMEOUT", 0),
            (autodown, "AGENTS_FILE", p("agents.json")),
            (autodown, "HTTP_ACTIVITY_STATE", p("activity.json")),
            # GAP-F-6 (audit F) — the interlock snapshot. The read/write
            # helpers resolve via _interlock_state_path() at CALL time (the
            # (a) expanduser redirect covers them), but the constant is the
            # audited surface: keep it redirected so no reader that picks up
            # INTERLOCK_STATE_FILE ever hits the operator's real ~/.hscc.
            (autodown, "INTERLOCK_STATE_FILE", p("autodown_interlock.json")),
            # Hermes cron jobs.json is Hermes' source of truth (feat
            # t_2b711a94) — redirect so no test ever reads the real host's
            # scheduled jobs. A missing tmp file yields CRON_UNREADABLE (fail-
            # closed); CLI tests stub list_active_cron_jobs for their cases.
            (autodown, "CRON_JOBS_FILE", p("cron/jobs.json")),
            # lifecycle.py
            (lifecycle, "BRIDGE_FILE", p("bridge.json")),
            (lifecycle, "WATCHDOG_BLOCK_FILE", p("watchdog-block.json")),
            # state.py (the write_state/read_state funnel)
            (state, "STATE_DIR", p("state")),
            # report_audit.py (RT-1, t_b6345dfc) — the blind-run counter
            # ledger + its N-config read. Both files live OUTSIDE state/
            # (a surface record, not a stream — verify sweeps state/ by
            # listing it), so each path is sealed individually.
            (report_audit, "HSCC_DIR", base),
            (report_audit, "COUNTERS_PATH", p("report-audit-counters.json")),
            (report_audit, "CONFIG_PATH", p("report-audit.json")),
            # kanban_live.py — the orchestrator token ledger is the ONE write
            # `hscc kanban monitor` performs. Its samples changed SHAPE with the
            # cache-key change (4-element [now, full-prompt in, out, cache_read]);
            # the module constant is computed at IMPORT time, so an unredirected
            # seal means a forgetful test writes the operator's live
            # state/kmon_orch_tokens_v2.json.
            (kanban_live, "LEDGER_PATH", p("state/kmon_orch_tokens_v2.json")),
            # usage.py (budget config — never read the operator's real one)
            (usage, "BUDGET_FILE", p("budget.json")),
            # recover.py (cooldown + attempt-cap state)
            (recover, "RECOVER_STATE_FILE", p("recover.json")),
            # post_boot.py (t_576964d5) — the durable expected_up marker +
            # boot baselines. MUST be redirected: `hscc cluster up`/teardown/
            # wake tests all write it, so an unredirected path would leave a
            # LIVE marker in the operator's real ~/.hscc (visible to the
            # no-live-leak audit) — and worse, a stray marker could arm a
            # real post-boot relaunch decision from a test run.
            (post_boot, "EXPECTED_UP_FILE", p("expected-up.json")),
            # trigger.py
            (trigger, "EVENTS_FILE", p("events.jsonl")),
            (trigger, "TRIGGERS_FILE", p("triggers.json")),
            (trigger, "COOLDOWN_FILE", p("cooldowns.json")),
            # daemon_ops.py
            (daemon_ops, "PID_FILE", p("daemon.pid")),
            (daemon_ops, "HEARTBEAT_FILE", p("heartbeat")),
            (daemon_ops, "LOG_FILE", p("daemon.log")),
            (daemon_ops, "STATE_DIR", p("state")),
            (daemon_ops, "HSCC_DIR", base),
            # desktop.py (emit_event / notifications live under HSCC_DIR)
            (desktop, "HSCC_DIR", base),
            # hscc.py CLI module
            (hscc, "BRIDGE_FILE", p("bridge.json")),
            (hscc, "ORCH_ENDPOINT_STATE", p("orch-endpoint")),
            (hscc, "PROFILES_DIR", p("profiles")),
            # serving.py — the autouse fixture previously did NOT cover these,
            # and serving.update_orchestrator_followers() REWRITES config.yaml
            # files under ~/.hermes/profiles (a real latent leak seam). Redirect
            # every $HOME-rooted constant so a test calling any serving/health
            # path function can never reach the operator's live files. (Tests
            # that patch these themselves win via LIFO teardown.)
            (serving, "SERVING_JSON", p("serving.json")),
            (serving, "CLUSTER_JSON", p("cluster.json")),
            (serving, "PROFILES_DIR", p("profiles")),
            (serving, "ORCH_ENDPOINT_STATE", p("orch-endpoint")),
            # health.py — the worker relaunch + container-age state files.
            # The auto-heal startup grace keyed on container creation time
            # persists has-served / created_ts here, so it MUST be redirected
            # or the sandboxed no-live-leak audit trips (it appeared as a new
            # file in the planted ~/.hscc). Redirect both to the per-test base.
            (health, "_WORKER_RELATCH_FILE", p("worker_relaunch.json")),
            (health, "_WORKER_CONTAINER_STATE_FILE",
             p("worker_container_state.json")),
            # health.py (t_84381a8b) — the last-known-good fleet visibility
            # snapshot. EVERY successful sweep rewrites it, so an unredirected
            # path would litter the operator's real ~/.hscc from any test that
            # reaches _sparkrun_workloads, and — worse — a test could READ a
            # live snapshot and publish "stale (last good …)" instead of the
            # honest "never observed" verdict. Redirected like the two above.
            (health, "FLEET_LAST_SEEN_FILE", p("fleet_last_seen.json")),
            # The in-process failure tally + once-per-outage WARN latch are
            # module state; without a per-test reset a test that fails three
            # sweeps leaves the NEXT test already past the hard-loss threshold,
            # i.e. the suite would pass or fail on test ORDER. Rebinding fresh
            # values (monkeypatch restores the originals at teardown) is the
            # same pattern the two state files above use.
            (health, "_fleet_visibility_state",
             {"failures": 0, "warned": False, "last_success_at": None,
              "last_good_epoch": None, "last_good": None}),
            (health, "_fleet_last_seen_epoch", None),
            # proxy_log_archive.py (t_9713c765) — the pre-restart copy of
            # sparkrun's litellm.log. BOTH sides must be pinned. PROXY_LOG_DIR
            # is where the archives are WRITTEN (~/.hscc/proxy-logs), so an
            # unredirected path would litter the operator's real ~/.hscc from
            # any test that reaches a proxy repair. SRC_OVERRIDE is the READ
            # side: pinned to a path that does not exist, so no test can ever
            # observe — or depend on — the live proxy's log; the archive then
            # no-ops ("absent") unless a test points it at its own fake file.
            (proxy_log_archive, "PROXY_LOG_DIR", p("proxy-logs")),
            (proxy_log_archive, "SRC_OVERRIDE", p("absent-litellm.log")),
            (proxy_log_archive, "PROXY_LOG_KEEP", 5),
            (proxy_log_archive, "PROXY_LOG_CAP_BYTES", 64 * 1024 * 1024),
            # health.py (t_892378c1) — the log-on-change latch behind the
            # paused-host router WARN. In-process only (nothing on disk), but
            # without a per-test reset a test that saw a stale entry leaves the
            # NEXT test's identical WARN suppressed, so the suite would pass or
            # fail on test ORDER. Rebound fresh, exactly like the latch above.
            (health, "_paused_stale_router_state", {"signature": None}),
            # health.py (t_aab3403d) — the tracked detached gentle-relaunch
            # clients. In-process only, but a test that leaves a LIVE fake
            # client on a shared (node, port) would make the live-client
            # guard suppress the NEXT test's relaunch — the suite would pass
            # or fail on test ORDER. Rebound fresh, same reason as above.
            (health, "_worker_relaunch_proc", {}),
            # health.py (t_b5d3583d) — the per-UNIT cooldown stamps of the
            # scoped backend-drift repair. Same order-hazard as the two above:
            # a test that recreates (node, port) would stamp the NEXT test's
            # tick into "cooldown" and silently skip its repair. Rebound
            # fresh, same reason as above.
            (health, "_drift_last_scoped_repair", {}),
            # health.py (t_46f124bb) — the per-UNIT never-served cap of the
            # scoped backend-drift repair + its alert latch. Same order-hazard:
            # a test that capped (node, port) would make the NEXT test's
            # repair refuse, or a test that alerted would find notify empty.
            # Rebound fresh, same reason as above.
            (health, "_drift_repair_never_served", {}),
            (health, "_drift_repair_cap_alerted", set()),
            # health.py (t_cbc4daa7) — the dead-in-Up /v1/models refusal
            # streaks. In-process only, but a test leaving a 1..N-1 streak on
            # a shared (node, port) would make the NEXT test's first refusal
            # count as 2..N — the probe-sequence tests would run on ORDER.
            (health, "_worker_api_dead_streak", {}),
            # heal_lease.py (F2) — the durable single-flight repair lease. This
            # MUST be redirected: check_workers / check_proxy / recover now all
            # take and release it, so an unredirected path would write a LIVE
            # lease into the operator's real ~/.hscc and suppress the running
            # daemon's heals for the whole TTL.
            (heal_lease, "HEAL_LEASE_FILE", p("heal-lease.json")),
            # heal_breaker.py (F5) — the durable per-node strike ledger. Same
            # MUST-redirect rationale as the lease: check_workers / check_proxy
            # now count a strike on every heal, so an unredirected path would
            # write strikes into the operator's real ~/.hscc and could suspend
            # healing a LIVE node from the test run.
            (heal_breaker, "HEAL_BREAKER_FILE", p("heal-breaker.json")),
            # node_pauses.py (t_28caea71) — the durable node-pause overlay. Its
            # default root is one module constant, and every read AND write
            # resolves through it at CALL time, so an unsealed root would let a
            # test that forgets the `directory=` seam write a LIVE pause into the
            # operator's ~/.hscc — where the running daemon's watchdog would then
            # honour it and stop healing a real node. The seam is the primary
            # defence (test_node_pauses.py always passes it); this is the seal.
            (node_pauses, "HSCC_DIR", base),
            # update_check.py (t_a4055572) — the 24h GitHub-release cache. It
            # is the ONE file this module may ever write, and both ambient
            # surfaces (the status notice and the daemon's daily tick) reach
            # it, so an unredirected path would litter the operator's real
            # ~/.hscc from every test that renders status. The constant is
            # kept as a "~"-template precisely so the (a) expanduser redirect
            # above covers it too; rebinding here is the belt-and-braces half.
            (update_check, "CACHE_FILE", p("update-check.json")),
            # update_check.py (t_9b98e696) — the PATH shadow scan DISABLED by
            # default for the whole suite. The scan's inputs are PATH itself,
            # which conftest must NOT rewrite (subprocess lookups for bash
            # etc. depend on it); emptying SHADOW_SCAN_MODES makes every
            # default-path call return None before it walks or probes
            # anything, so no verb test can exec a real `hscc --version` off
            # the operator's live PATH. Shadow tests re-arm it explicitly
            # (monkeypatch SHADOW_SCAN_MODES) and always pass a fabricated
            # path_env + probe, never the real PATH.
            (update_check, "SHADOW_SCAN_MODES", ()),
            # launch guard (A2) — every launch path consults
            # health._launch_guard_status_fn() before starting a container.
            # Default it to "we looked, nothing foreign is running" ({}), so
            # the ~100 pre-existing heal/autoup tests keep their semantics
            # instead of failing on NO_STATUS, and freshen the guard's caches
            # so a refusal-alert cooldown from one test cannot suppress
            # another test's assertion. A2's own tests re-patch the seam.
            (health, "_launch_guard_status_fn", lambda force=False: {}),
            (health, "_LAUNCH_STATUS_CACHE", {"at": 0.0, "status": None}),
            (health, "_LAUNCH_ALERT_AT", {}),
            # dispatcher_wedge.py (t_160d306f) — the layer-1 hold classifier
            # tails the GATEWAY LOG. Redirect to a per-test path that does not
            # exist: the tail then returns None (= "no hold evidence", the
            # fail-closed default), so no test ever reads the operator's live
            # ~/.hermes/logs/gateway.log, and tests wanting hold evidence pass
            # an explicit hold_fn / write their own log file.
            (dispatcher_wedge, "GATEWAY_LOG", p("gateway.log")),
            # Layer-2 board gate (t_160d306f): the default gate consults the
            # hermes CLI. In the sandbox the binary EXISTS on this host, so
            # without this the existing restart tests would shell out to the
            # real CLI and read real boards (slow, and their outcome would
            # depend on live board state). Stub "no hermes CLI" = the gate's
            # documented fail-closed path → the restart proceeds exactly as
            # pre-fix, so every pre-existing recovery test keeps its
            # semantics. Gate tests re-patch this seam explicitly.
            (dispatcher_wedge, "_hermes_cli_argv", lambda: None),
            # ...and the same for the gate's profile probe: the real
            # hermes_cli.profiles IS importable in the test interpreter, so
            # without this, fake test assignees ("worker-a") would resolve as
            # control-plane lanes and every ready card would self-explain.
            # Default False = "unknown, assume spawnable" — the fail-closed
            # direction (stricter evidence required). Gate tests opt in via
            # monkeypatch when they exercise the nonspawnable path.
            (dispatcher_wedge, "_assignee_is_nonspawnable",
             lambda assignee: False),
            # event_driven.py (t_35d9f6ea) — the launchd/kqueue event-driven
            # surface. Its three $HOME-rooted constants are import-time
            # literals, so the (a) expanduser redirect cannot reach them:
            # (a) only rewrites paths under ``~/.hscc`` and delegates
            # everything else to the real expanduser, and
            # ``~/Library/LaunchAgents`` is not under it.
            #
            # This one is not a litter risk, it is a DELETION risk.
            # ``LaunchdJobGenerator.uninstall_job`` does
            # ``os.remove(os.path.join(PLIST_DIR, f"{label}.plist"))`` for
            # every stream in PERIODIC_STREAMS, so a test that reaches it
            # without patching PLIST_DIR removes the operator's live
            # ``com.nousresearch.hscc-periodic.*.plist`` — de-Registering
            # their periodic cluster checks — with NO subprocess involved,
            # i.e. invisible to the launchctl exec fence (t_5fd62226) and to
            # every fork spy. ``install_job``/``cmd_install_event_driven``
            # additionally ``os.makedirs(PLIST_DIR)`` + write into it.
            #
            # The values sit under the per-test tmp dir (tmp_path stands in
            # for $HOME). ``HSCC_DIR``/``STATE_DIR`` are byte-identical to what
            # test_event_driven_cli_no_ansi.py's old per-test helper patched;
            # ``PLIST_DIR`` deliberately differs from that helper, which used
            # ``<tmp>/LaunchAgents``: the seal mirrors the REAL layout
            # (``<tmp>/Library/LaunchAgents``) because that is where a plist
            # actually lands, and it is the shape the sandbox guard in
            # test_no_live_hscc_leak.py plants and byte-diffs. Either way the
            # seal replaces that per-test patching rather than layering under
            # it.
            (event_driven, "HSCC_DIR", base),
            (event_driven, "STATE_DIR", p("state")),
            (event_driven, "PLIST_DIR",
             os.path.join(str(tmp_path), "Library", "LaunchAgents")),
            # install.py + api_launchd.py (t_2f09d480) — the same class as the
            # event_driven block above, in the two modules that also WRITE and
            # REMOVE a plist under ~/Library/LaunchAgents (plus install.py's
            # systemd twin under ~/.config/systemd/user). All of these are
            # import-time $HOME literals, so (a) cannot reach them; before this
            # entry only the per-test patches kept them off the operator's real
            # directory, which means one forgetful case could rewrite or
            # ``os.remove`` the live daemon/API supervisor units — no
            # subprocess, so neither the launchctl fence nor a fork spy sees it.
            #
            # tmp_path stands in for $HOME so the values mirror the production
            # layout: ``<tmp>/Library/LaunchAgents/<label>.plist`` and
            # ``<tmp>/.config/systemd/user/<unit>``. Derived from the module's
            # own names where possible so a rename cannot leave a stale seal.
            (install, "PLIST_DIR",
             os.path.join(str(tmp_path), "Library", "LaunchAgents")),
            (install, "PLIST_FILE",
             os.path.join(str(tmp_path), "Library", "LaunchAgents",
                          os.path.basename(install.PLIST_FILE))),
            (install, "SYSTEMD_USER_DIR",
             Path(str(tmp_path)) / ".config" / "systemd" / "user"),
            (install, "SYSTEMD_UNIT_FILE",
             Path(str(tmp_path)) / ".config" / "systemd" / "user"
             / install.SYSTEMD_UNIT_NAME),
            (install, "LEGACY_SYSTEMD_UNIT_FILE",
             Path(str(tmp_path)) / ".config" / "systemd" / "user"
             / install.LEGACY_SYSTEMD_UNIT_NAME),
            (api_launchd, "API_PLIST_PATH",
             os.path.join(str(tmp_path), "Library", "LaunchAgents",
                          os.path.basename(api_launchd.API_PLIST_PATH))),
        ]

    for mod, attr, val in _module_attrs():
        monkeypatch.setattr(mod, attr, val, raising=False)

    # ── Seal pin (t_35d9f6ea) ────────────────────────────────────────────
    # Read the patched attributes BACK and guard-assert them. Why an assert
    # here rather than only in a test: the whole point of this seal is that a
    # test which FORGETS to patch is still safe, so no test can be the thing
    # that notices the seal vanished — a test that patches its own path stays
    # green forever with the seal deleted. And `monkeypatch.setattr(...,
    # raising=False)` would happily CREATE a misspelled attribute instead of
    # redirecting the real one, so only reading the production name under its
    # real spelling proves the redirect happened.
    #
    # Measured against, never against the operator's live directory: nothing
    # here creates, reads or removes anything under the real
    # ~/Library/LaunchAgents. The negative arm compares path STRINGS.
    from hscc_daemon import event_driven as _ed
    _real_home = _real_expanduser("~")
    _real_plist_dir = os.path.join(_real_home, "Library", "LaunchAgents")
    assert _ed.PLIST_DIR == os.path.join(str(tmp_path), "Library",
                                         "LaunchAgents"), (
        "the autouse seal no longer redirects event_driven.PLIST_DIR — it is "
        f"{_ed.PLIST_DIR!r}, i.e. a path outside this test's tmp dir. "
        "event_driven.LaunchdJobGenerator.uninstall_job os.remove()s "
        "<PLIST_DIR>/<label>.plist, so an unsealed value deletes the "
        "OPERATOR'S live com.nousresearch.hscc-periodic.*.plist files with no "
        "subprocess involved and no fence can see it. Re-add the entry in "
        "_module_attrs() above; the sandboxed proof is "
        "test_no_live_hscc_leak.py."
    )
    # The negative arms are BOUNDED TO THE LAUNCHD DIR, never to $HOME
    # textually. pytest's tmp_path lives under TMPDIR, and TMPDIR may
    # legitimately sit under $HOME: Hermes exports TMPDIR/TMP/TEMP at the
    # profile scratch dir (hermes_constants.apply_scratch_tmp_env, called from
    # hermes_bootstrap), and that dir is inside the home. A
    # ``_real_home not in PLIST_DIR`` substring arm therefore goes red on
    # EVERY case in this package (this fixture is autouse -- the blast radius
    # is the whole leg, not one file) on exactly the clean-env spawns (cron,
    # CI, ssh without TMPDIR) that the seal exists to cover. Measured: with
    # HOME=<sbx> TMPDIR=<sbx>/tmp the substring arm errored 5/5 cases at this
    # line, while the two exact-path arms below pass there and still catch a
    # seal aimed at the real launchd dir (mutation: PLIST_DIR pointed back at
    # expanduser("~/Library/LaunchAgents")). test_event_driven_plist_seal_
    # t_35d9f6ea.py::test_plist_dir_is_not_the_operators_launchagents states
    # the same rule; the fixture must not contradict it.
    assert _ed.PLIST_DIR != _real_plist_dir, (
        f"the seal points event_driven.PLIST_DIR at the operator's real "
        f"launchd dir ({_ed.PLIST_DIR!r})")
    assert not _ed.PLIST_DIR.startswith(_real_plist_dir + os.sep), (
        f"the seal points event_driven.PLIST_DIR inside the operator's real "
        f"launchd dir ({_ed.PLIST_DIR!r})")
    assert _ed.HSCC_DIR == base, (
        f"the autouse seal no longer redirects event_driven.HSCC_DIR "
        f"({_ed.HSCC_DIR!r}); _event_log appends to <HSCC_DIR>/daemon.log")
    assert _ed.STATE_DIR == os.path.join(base, "state"), (
        f"the autouse seal no longer redirects event_driven.STATE_DIR "
        f"({_ed.STATE_DIR!r}); the kqueue watcher makedirs it")

    # Same read-back for the two modules sealed by t_2f09d480. install.py's
    # ``_install_launchd`` makedirs + WRITES PLIST_FILE and ``_uninstall_launchd``
    # unlinks it; api_launchd.install_api_plist / uninstall_api_plist do the
    # same to API_PLIST_PATH; the systemd twin is written by emit_systemd_unit
    # and unlinked for both names by the purge/uninstall paths.
    from hscc_daemon import api_launchd as _api
    from hscc_daemon import install as _install
    _sealed_plist_dir = os.path.join(str(tmp_path), "Library", "LaunchAgents")
    assert _install.PLIST_DIR == _sealed_plist_dir, (
        "the autouse seal no longer redirects install.PLIST_DIR — it is "
        f"{_install.PLIST_DIR!r}. _install_launchd writes PLIST_FILE there and "
        "_uninstall_launchd unlinks it, so an unsealed value rewrites or "
        "removes the OPERATOR'S live daemon unit. Re-add the entry in "
        "_module_attrs(); the sandboxed proof is "
        "test_plist_seal_install_api_t_2f09d480.py.")
    assert _install.PLIST_FILE == os.path.join(
        _sealed_plist_dir, "com.hermes.hscc_daemon.plist"), (
        f"install.PLIST_FILE is not the sealed plist ({_install.PLIST_FILE!r})")
    # Bounded to the launchd dir, not `$HOME` as a substring (t_35d9f6ea
    # review B1): pytest's tmp_path may legitimately sit under TMPDIR, and
    # TMPDIR may sit under the login home. An exact-path and a not-inside
    # arm still catch a seal aimed at the operator's real launchd dir.
    assert _install.PLIST_DIR != _real_plist_dir and not \
        _install.PLIST_DIR.startswith(_real_plist_dir + os.sep), (
            "install.PLIST_DIR points at the operator's real launchd dir "
            f"({_install.PLIST_DIR!r})")
    _sealed_systemd = Path(str(tmp_path)) / ".config" / "systemd" / "user"
    assert _install.SYSTEMD_USER_DIR == _sealed_systemd, (
        f"install.SYSTEMD_USER_DIR is not sealed ({_install.SYSTEMD_USER_DIR!r});"
        " emit_systemd_unit writes the unit there and uninstall/purge unlink it")
    assert _install.SYSTEMD_UNIT_FILE == \
        _sealed_systemd / _install.SYSTEMD_UNIT_NAME, (
            f"install.SYSTEMD_UNIT_FILE is not sealed "
            f"({_install.SYSTEMD_UNIT_FILE!r})")
    assert _install.LEGACY_SYSTEMD_UNIT_FILE == \
        _sealed_systemd / _install.LEGACY_SYSTEMD_UNIT_NAME, (
            f"install.LEGACY_SYSTEMD_UNIT_FILE is not sealed "
            f"({_install.LEGACY_SYSTEMD_UNIT_FILE!r}); uninstall purges it")
    assert str(_sealed_systemd) != os.path.join(
        _real_home, ".config", "systemd", "user")
    assert _api.API_PLIST_PATH == os.path.join(
        _sealed_plist_dir, "com.hscc.api.plist"), (
        "the autouse seal no longer redirects api_launchd.API_PLIST_PATH — it "
        f"is {_api.API_PLIST_PATH!r}. uninstall_api_plist does a bare "
        "os.remove() of it, so an unsealed value deletes the OPERATOR'S live "
        "API supervisor unit with no subprocess for any fence to see. Re-add "
        "the entry in _module_attrs(); the sandboxed proof is "
        "test_plist_seal_install_api_t_2f09d480.py.")
    assert _api.API_PLIST_PATH != _real_plist_dir and not \
        _api.API_PLIST_PATH.startswith(_real_plist_dir + os.sep), (
            "api_launchd.API_PLIST_PATH points at the operator's real launchd "
            f"dir ({_api.API_PLIST_PATH!r})")

    # NOT neutered here, deliberately. desktop._notify_macos / _notify_linux
    # shell out to osascript / notify-send, so a test that reaches a real
    # notification path would push one on the operator's desktop. The obvious
    # fix -- an autouse floor replacing both -- was tried and BROKE the suite:
    # test_desktop.py tests those two functions directly (fakes subprocess.run,
    # asserts the rc-0 return), so replacing them replaces the code under test
    # (2 failures, and the no-live-leak canary failed on its nested run). A
    # global floor needs a growing carve-out list, i.e. it silently changes
    # behaviour for 1460 tests to protect against a hypothetical.
    #
    # Convention instead, already used across the suite: a test that exercises
    # a notification path patches the high-level sender itself
    # (monkeypatch.setattr(<module>, "send_macos_notification", ...)) -- see
    # test_autodown.py (30+ sites), test_cli.py, test_heal_breaker.py:332 and
    # test_launch_guard.py. Patch the sender, not the OS shim.


@pytest.fixture(autouse=True)
def _hermetic_kanban_root(tmp_path, monkeypatch):
    """Pin the KANBAN root so no test can reach the operator's live boards.

    GAP-C-1 (audit C) moved board discovery to Hermes' own
    ``kanban_db.list_boards()`` (reached through ``autodown.board_db_paths``),
    which resolves its root from ``HERMES_KANBAN_HOME`` / the real ``~/.hermes``.
    The waker used to be hermetic by accident — it listdir'd a path the test
    monkeypatched — so from that change on, EVERY test in this package needs the
    root pinned, exactly like ``_hermetic_sparkrun_resolution`` pins sparkrun.

    The pin is a path UNDER ``tmp_path`` that is deliberately NOT created here:
    an absent root enumerates as "no boards", and a test that wants boards gets
    them by asking for ``hermes_kanban_root`` (which creates it). Not creating it
    keeps this fixture's promise to tests like
    ``test_update_check.test_only_write_is_the_cache``, which assert that the ONE
    thing a test may add to ``tmp_path`` is the file under test.
    ``HERMES_KANBAN_DB`` is cleared too: it pins a *worker's* board and would
    otherwise override the root for the ``default`` slug.
    """
    root = tmp_path / "kanban-home"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    # ``get_default_hermes_root`` memoises on (native_home, HERMES_HOME); the
    # kanban root itself reads the env every call, but clear the memo anyway so
    # a test that patches HERMES_HOME cannot inherit an earlier test's root.
    try:
        import hermes_constants
        hermes_constants._default_hermes_root_memo = None
    except Exception:  # pragma: no cover — hermes_constants always importable here
        pass
    yield str(root)


# ---------------------------------------------------------------------------
# hermes_cli import isolation (t_2be3b04e)
# ---------------------------------------------------------------------------
#
# Three of these files (``test_autodown``, and — before this fixture — the two
# ad-hoc evictors) plant a FAKE ``hermes_cli`` tree under ``tmp_path`` and let
# the production resolver import it. Two leaks follow, both measured in the
# failing leg (see ``docs/audits/orch-waker-import-leak_t_2be3b04e.md``):
#
#   1. ``autodown._load_kanban_db_or_default`` / ``kanban_live._load_hermes_config``
#      ``sys.path.insert(0, <agent dir>)`` and never take it back out, so a
#      planted ``<tmp>/hermes-agent`` sits at the FRONT of ``sys.path`` for the
#      rest of the process. pytest does not delete tmp dirs until the NEXT
#      session, so the next test that resolves the lib re-imports the fake from
#      there — no test had to plant anything itself.
#   2. That re-imported fake then sits in ``sys.modules`` for the rest of the
#      process, because the evictor that planted it already ran (it is a
#      class-scoped finalizer on the class that planted it).
#
# Both are invisible to ``_has_active_work`` (a lib without ``list_boards`` is
# the documented single-board shape) but fatal to board ENUMERATION, which needs
# hermes' real ``list_boards`` — hence
# ``test_orch_waker.py::test_enumerate_includes_legacy_default_and_named_boards``
# losing ``beta`` only when the process is shared.

# The predicate itself is NOT defined here — it lives in ``hermes_cli_plant.py``
# next to this file, and this conftest binds it under the private names it has
# always exported. One definition is the point (see that module's docstring for
# why it cannot live here): a test module may not ``import conftest`` to get at
# it, because a second import of this file re-runs the sparkrun-fence loader
# above and swaps the live fence out from under the running suite. Importing
# ``hermes_cli_plant`` has no such side effect and is what every site does.
from hscc_daemon.tests.hermes_cli_plant import (  # noqa: E402
    agent_tree_root as _agent_tree_root,
    evict_planted as _evict_planted_hermes_cli,
    hermes_cli_names as _hermes_cli_names,
    is_planted_path as _is_planted_path,
    poison_reason as _hermes_cli_poison_reason,
    purge_planted as _purge_planted_hermes_cli,
    resident_under_agent_tree as _resident_under_agent_tree,
    restore_agent_tree_cache as _restore_agent_tree_cache)


@pytest.fixture(autouse=True)
def _hermetic_hermes_cli_imports():
    """Pin the ``hermes_cli`` import cache per test, like every other hermetic
    autouse fixture here pins the kanban root, the topology and sparkrun.

    Teardown does three things, all cheap (the real subtree re-imports in ~5 ms
    once the source is cached):

      * drop every ``sys.path`` entry under a pytest temp root, so a planted
        ``<tmp>/hermes-agent`` cannot be the winner for a LATER test;
      * put the ``sys.modules`` cache back to exactly what this test FOUND, so
        nothing a window imported while the test ran is handed to the next one
        (t_572b4856 — see ``hermes_cli_plant``'s second rule: a closed window
        restores ``sys.path`` but not what it imported, and a resident
        ``hermes_cli`` carries ``__path__`` into the real tree, which is how one
        ``importorskip`` line came to answer ``No module named 'hermes_cli'``
        alone and ``No module named 'utils'`` in-leg);
      * if the resident cache is poisoned by this test — a planted module, or a
        real module still holding one — purge the whole subtree and put back the
        cache as this test found it.

    A test that only ever touched the REAL library pays the re-import, nothing
    else. The point is that neither a file planting a fake nor a file that
    opened one import window can decide what a later file sees.
    """
    saved = {n: sys.modules[n] for n in _hermes_cli_names()}
    # Resolved BEFORE the test runs: a test that points HERMES_AGENT_PATH at a
    # temp tree is planting, and that is the plant rule's job, not this one's.
    agent_root = _agent_tree_root()
    saved_tree = {n: sys.modules[n] for n in _resident_under_agent_tree(agent_root)}
    yield
    strays = [p for p in sys.path if _is_planted_path(p)]
    if strays:
        sys.path[:] = [p for p in sys.path if not _is_planted_path(p)]
    _restore_agent_tree_cache(agent_root, saved_tree)
    if _hermes_cli_poison_reason() is not None:
        _purge_planted_hermes_cli(saved)


# ``_evict_planted_hermes_cli`` is the shared ``hermes_cli_plant.evict_planted``
# bound above — no second copy here. It is the *mid-test* tool (a fixture that
# needs the planted name free for one moment, before resolving the real lib
# through the production loader); the autouse fixture above is the process-wide
# guarantee. See ``hermes_cli_plant.evict_planted`` for the borrow/restore
# discipline and why evicting cannot repair a contaminated real module.


@pytest.fixture
def real_hermes_cli():
    """The REAL ``hermes_cli`` kanban library, or a loud skip.

    For the tests that must drive the actual seam chain
    (``board_enumeration`` -> ``autodown.board_db_paths`` -> hermes
    ``list_boards``/``kanban_db_path``) — GAP-C-1's enumeration proof. Evicts a
    planted fake first (see ``_evict_planted_hermes_cli``), resolves through the
    production loader, and skips when hermes is not installed here (same
    posture as ``test_autodown.TestLoadKanbanDb.test_calls_real_kanban_connect``).
    """
    _evict_planted_hermes_cli()
    from hscc_daemon import autodown
    lib = autodown._load_kanban_db_or_default()
    if lib is None:
        pytest.skip("real hermes_cli not present in this environment")
    if not hasattr(lib, "list_boards") or not hasattr(lib, "kanban_db_path"):
        pytest.skip("resolved kanban lib predates list_boards/kanban_db_path")
    return lib


@pytest.fixture
def hermes_kanban_root(tmp_path):
    """A throwaway multi-board kanban root, pinned via ``HERMES_KANBAN_HOME``.

    Yields ``(root, boards_dir)`` and CREATES both. Boards planted as
    ``<root>/kanban/boards/<slug>/kanban.db`` plus the v0.23.0 ``board.json``
    identity marker are then visible to Hermes' own ``list_boards()`` — i.e. to
    ``autodown.board_db_paths`` and therefore to ``orch_waker`` — with no
    monkeypatching of private constants. A DB-only directory is a stale stub
    that discovery deliberately skips
    (``hermes_cli/kanban_db_boards.py::_dir_holds_board``). The legacy
    ``default`` board is ``<root>/kanban.db`` (Hermes' resolution rule).

    Used by the tests that must drive REAL board enumeration (GAP-C-1); the
    autouse fixture above already set the env var to the same directory.
    """
    root = tmp_path / "kanban-home"
    (root / "kanban" / "boards").mkdir(parents=True, exist_ok=True)
    return root, root / "kanban" / "boards"


@pytest.fixture(autouse=True)
def _hermetic_topology():
    """Pin serving's LAZY topology to the documented defaults for every test.

    serving.py resolves cluster topology on the first READ of a topology name
    (t_8d2eb400 — import must execute nothing). Tests that patch one name
    (``monkeypatch.setattr(serving, "VLLM_HEALTH_URL", ...)``) and let a check
    read another (``serving.PRIMARY_NODE``) would otherwise trigger a REAL
    resolution inside the test — including the ``sparkrun cluster list --json``
    fallback shell-out (since t_be4b94ca a list argv built by
    ``sparkrun_bin.argv``, so ``HSCC_SPARKRUN_BIN`` DOES cover it now, but a
    test that never intended to resolve topology must still not reach even the
    hermetic fake). Materialising the defaults here costs no I/O, keeps
    ``setattr``-style patches (raising=True) working, and teardown hands the
    names back to the lazy mechanism so every test starts unresolved. Tests
    that want resolution call ``resolve_cluster_config()`` themselves (or
    delete these globals explicitly).
    """
    from hscc_daemon import serving

    serving._materialize_topology_defaults()
    yield
    serving.reset_resolution_cache()


@pytest.fixture(autouse=True)
def _hermetic_sparkrun_resolution(tmp_path, monkeypatch):
    """Pin sparkrun resolution so no test can reach the operator's real CLI.

    t_b543e530 made the daemon resolve ``sparkrun`` from the FILESYSTEM (PATH,
    then a candidate list) instead of only PATH — so an unpinned test would
    resolve the developer machine's real ``~/.local/bin/sparkrun``, and any test
    asserting on the resolved argv would pass here and fail on a host without
    sparkrun. Default EVERY test to a per-test fake CLI (an ``exit 0`` shell
    script named ``sparkrun``) via the ``HSCC_SPARKRUN_BIN`` override, which is
    also hermetic by construction: no test ever execs the real CLI, the real
    venv python, or the fleet.

    A test that wants a different environment simply re-points the override:
    a path that does not exist == "sparkrun is not installed anywhere"
    (the degraded shape), or its own script whose shebang names the
    interpreter it wants. Always call ``sparkrun_bin.reset_cache()`` after
    changing the override — resolution is cached per process.
    """
    from hscc_daemon import sparkrun_bin

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    fake_cli = fake_bin / "sparkrun"
    fake_cli.write_text("#!/bin/sh\nexit 0\n")
    fake_cli.chmod(0o755)
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", str(fake_cli))
    sparkrun_bin.reset_cache()
    yield str(fake_cli)
    sparkrun_bin.reset_cache()


@pytest.fixture(autouse=True)
def _hermetic_process_table(monkeypatch):
    """No parent readable by default: no test walks the operator's real PIDs.

    "Is this PID ours?" (:func:`hscc_daemon.health._pid_ancestry_walk`,
    t_0df7fc35) answers with an UPWARD ``ps -o ppid= -p`` walk — this machine's
    process table, ambient state on exactly the same footing as the real
    ``sparkrun`` CLI pinned directly above. Fence the seam to "no parent can be
    read", which is the tri-state's NOT-EVALUABLE answer: a test that forgot to
    install its own tree can therefore never turn green (the repair verifier
    reports UNVERIFIED) and can never become a kill either (the reap refuses on
    ``None``) — failing closed is the whole point of the third state.

    t_640be7a2 fenced the DOWNWARD seam (``_proc_children``) for the same
    reason. That walk is deleted, so the fence moved onto the one seam left;
    there is now exactly ONE process-table seam to fake, never one per direction.
    A test that cares about process identity installs its own parent map.
    """
    from hscc_daemon import health

    monkeypatch.setattr(health, "_proc_ppid", lambda pid: None)
    yield


@pytest.fixture(autouse=True)
def _hermetic_gateway_leak_sampling(monkeypatch):
    """The gateway-leak guard never samples the real host by default (t_9a199369).

    ``gateway_leak``'s default sampling reads the host the gateway lives on
    (launchctl/ps/footprint/sysctl on macOS, /proc on Linux). Stub them to
    the fail-closed answer — ``None`` = UNKNOWN — so a test that forgot its
    own seam lands in the guard's own ``sampling-unavailable`` branch and
    acts on NOTHING (a restart needs a confirmed sample; UNKNOWN never
    qualifies). The mutation path needs no default stub here:
    ``gateway_leak._default_kickstart`` carries the production
    ``suite_fence.under_pytest()`` refusal, which also crosses into
    spawned children — a fence, and a fence is not a seam to erase.
    A test that wants to sample installs its own fakes for the
    ``*_fn`` parameters of ``check_gateway_leak``.
    """
    from hscc_daemon import gateway_leak

    for attr, value in (("_default_pid", lambda: None),
                        ("_default_threads", lambda pid: None),
                        ("_default_footprint_gb", lambda pid: None),
                        ("_default_swap_free_mb", lambda: None)):
        if getattr(gateway_leak, attr) is value:
            raise AssertionError(f"seal did not stick: {attr} already stubbed")
        monkeypatch.setattr(gateway_leak, attr, value)
    yield


@pytest.fixture(autouse=True)
def _hermetic_board_handback(monkeypatch):
    """A queue hand-back never reaches the operator's board from a test.

    ``merge_queue.default_handback`` shells out to ``hermes kanban`` against the
    live board, and since t_bcc4e414 the per-tick wait-list drain can reach it —
    a test that parks a red PR in the wait list would otherwise comment on (and
    reassign) a real card. The fix-card probe/create (t_30dfe9fe) is a second,
    independent route to the same CLI. Both go through ``_hermes_cli``, so
    stubbing that one seam to None makes the real production handback answer
    exactly as a machine with no hermes install does: nothing landed, no board
    touched. A test that cares passes its own ``handback=`` callable or CLI
    runner, which the production code prefers over this one.
    """
    from hscc_daemon import merge_queue

    monkeypatch.setattr(merge_queue, "_hermes_cli", lambda: None)
    yield


class _SubprocessResult:
    """Fake subprocess.CompletedProcess for controlling command output."""

    def __init__(self, stdout="", stderr="", returncode=0,
                 timeout_exc=False, file_not_found=False):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self._timeout_exc = timeout_exc
        self._file_not_found = file_not_found


class _FakeSubprocess:
    """Patch subprocess.run and provide set_result() for the next call."""

    def __init__(self, monkeypatch):
        self._queue = []

    def _fake_run(self, *args, **kwargs):
        if self._queue:
            result = self._queue.pop(0)
        else:
            result = _SubprocessResult()
        if result._timeout_exc:
            raise subprocess.TimeoutExpired(
                cmd=args[0] if args else "cmd",
                timeout=kwargs.get("timeout", 30)
            )
        if result._file_not_found:
            raise FileNotFoundError(
                args[0][0] if args and isinstance(args[0], list) else "cmd"
            )
        return result

    def set_result(self, stdout="", stderr="", returncode=0,
                   timeout_exc=False, file_not_found=False):
        self._queue.append(_SubprocessResult(
            stdout=stdout, stderr=stderr, returncode=returncode,
            timeout_exc=timeout_exc, file_not_found=file_not_found
        ))


@pytest.fixture(autouse=True)
def _sealed_memori_db(tmp_path, monkeypatch):
    """Pin the memori store to a path that never exists (t_d1276904).

    ``memory_capture.resolve_db`` reads ``HSCC_MEMORI_DB_PATH`` at CALL time;
    unsealed, a cmd_status test on the operator's own box would resolve the
    LIVE ``~/.hermes/memori_byodb.db``, print the memory-capture line, and
    break the status byte-comparison pins — the exact environment-flakiness
    class the twin-scan ``_SCAN_OVERRIDE`` pin exists for. Tests that want a
    store set the env var themselves to a seeded tmp_path db.
    """
    monkeypatch.setenv("HSCC_MEMORI_DB_PATH",
                       str(tmp_path / "memori-sealed-absent.db"))


@pytest.fixture
def tmp_hfcc_dir(tmp_path):
    """Return a path to use as HSCC_DIR / state dir for a single test."""
    d = tmp_path / "hscc"
    d.mkdir(parents=True)
    return d


@pytest.fixture(autouse=True)
def _isolated_dgx_verdict():
    """Keep the process-wide DGX verdict (health._DGX_VERDICT) from leaking
    between tests (proxy-stall c8-3).

    It is module-global state shared by the dgx check and the watchdog's default
    DGX signal, so a test that ran `check_dgx` would otherwise hand its verdict
    to the next test's `pipeline_watchdog` tick — that tick would then read a
    DGX signal from a previous test instead of its own fixture, green for the
    wrong reason. Reset before AND after; the after-half is what catches a test
    that imported health itself.

    Deliberately does not import health when no test has: the guard keeps this
    autouse fixture from adding an import (and any import-time behaviour) to
    tests that never touch the health module.
    """
    import sys

    def _reset():
        mod = sys.modules.get("hscc_daemon.health")
        if mod is not None:
            mod.reset_dgx_verdict()
            # Same law for the 2.23.0 stuck-clock rings: per-GPU sample
            # history is module-global, so a test that ran check_dgx would
            # otherwise hand its streak to the next test's tick.
            mod.reset_gpu_clock_state()

    _reset()
    yield
    _reset()


@pytest.fixture
def state_dir(tmp_hfcc_dir):
    """Create an empty state directory."""
    d = tmp_hfcc_dir / "state"
    d.mkdir(parents=True)
    return d


@pytest.fixture
def sample_state(state_dir):
    """Write a sample state file and return (path, data_dict)."""
    data = {
        "timestamp": "2026-06-09T12:00:00+00:00",
        "stream": "dgx",
        "ok": True,
        "details": {"gpu_count": 8, "ssh_reachable": True},
    }
    path = state_dir / "dgx.json"
    path.write_text(json.dumps(data, indent=2))
    return path, data


@pytest.fixture
def agents_json(tmp_hfcc_dir):
    """Create an agents.json with known content. Returns (path, data_dict)."""
    data = {
        "agents": [
            {"id": "agent-001", "model": "auto", "endpoint": "", "status": "idle"},
            {"id": "agent-002", "model": "auto", "endpoint": "", "status": "working"},
        ]
    }
    path = tmp_hfcc_dir / "agents.json"
    path.write_text(json.dumps(data, indent=4))
    return path, data


@pytest.fixture
def workers_json(tmp_hfcc_dir):
    """Create a workers.json with known content. Returns (path, data_dict)."""
    data = {
        "workers": [
            {"node": "192.0.2.246", "status": "online"},
            {"node": "192.0.2.247", "status": "offline"},
        ]
    }
    path = tmp_hfcc_dir / "workers.json"
    path.write_text(json.dumps(data, indent=4))
    return path, data


@pytest.fixture
def fake_subprocess(monkeypatch):
    """Patch subprocess.run to control command output.

    Patches the top-level subprocess module AND all hscc_daemon submodules
    that import subprocess, since they each hold their own reference.

    Returns an object with ``.set_result(**kwargs)`` that overrides the default
    subprocess.run behaviour for the *next* call.

    Example::

        fake_subprocess.set_result(stdout="hello", returncode=0)
        fake_subprocess.set_result(timeout_exc=True)
    """
    import hscc_daemon.util as util_mod
    import hscc_daemon.desktop as desktop_mod
    import hscc_daemon.serving as serving_mod
    import hscc_daemon.health as health_mod
    import hscc_daemon.daemon_ops as daemon_ops_mod
    import hscc_daemon.lifecycle as lifecycle_mod

    fs = _FakeSubprocess(monkeypatch)
    monkeypatch.setattr(subprocess, "run", fs._fake_run)
    for mod in (util_mod, desktop_mod, serving_mod, health_mod, daemon_ops_mod, lifecycle_mod):
        if hasattr(mod, "subprocess"):
            monkeypatch.setattr(mod.subprocess, "run", fs._fake_run)
    return fs
