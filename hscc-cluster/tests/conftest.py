import json
import os, sys

# Put the plugin dir on sys.path so `import clusterlib` resolves without
# importing the plugin package (whose hyphenated dir name isn't importable).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
# This tests/ dir too, so suites (and other plugins' conftests) can import the
# shared sparkrun fence by name.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import pytest

import clusterlib
import sparkrun_fence

# ---------------------------------------------------------------------------
# RT-10 spawn guard (t_d3567f87) — the module behind the ROOT conftest's
# autouse wrapper, exposed to this leg's tests as a fixture. The live
# install/teardown is the root conftest's `_spawn_guard` autouse fixture;
# this block only loads the shared source (repo-root spawn_guard.py —
# never widened onto sys.path, loaded by absolute path like
# sparkrun_fence.py above) so this leg carries its own copy of the pin
# tests (test_spawn_guard.py). A leg that cannot load the guard fails its
# pins loudly — a silently-unapplied guard is the failure class RT-10
# exists for.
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
def _pin_lifecycle_logs_to_tmp(monkeypatch, tmp_path):
    """Defense-in-depth (same doctrine as ``_pin_serving_json_to_tmp``): NO test
    may append to the operator's LIVE ``~/.hscc/{task_completions,blocked_tasks}.jsonl``.

    LIVE INCIDENT (t_1497a937, 2026-11-02): 797 of 851 completion rows — and
    797 of 894 blocked rows — were all-null, unattributable junk. They were not
    a hook bug: they were this suite's own two "noop without context" tests
    (``test_lifecycle_hooks.py::test_blocked_handler_noop_without_context`` and
    ``::test_completed_handler_noop_without_context``), which call the handlers
    with no args and, unlike every sibling test, did NOT patch the module log
    path. Each run of ``scripts/run_tests.sh`` therefore appended 2 junk rows to
    the operator's real ledgers — 73 rows on 2026-11-01 alone against 1 real
    completion. ``hscc_daemon/stats.py`` counts any row with a parseable
    timestamp, so the fleet check's ``completions.total`` was reading 200 junk
    rows against 2 real ones over 7 days (99% inflation), and the null task_ids
    made every one of them unjoinable to a card.

    Per-test patches were the bug: 7 of 9 tests in that file remembered, and the
    2 that forgot wrote to production. This fixture makes the default a tmp path
    by construction for EVERY test in this suite. A test that wants a specific
    path still ``patch.object``/``monkeypatch.setattr``es it itself — that runs
    after this fixture and wins.
    """
    import workflow as wf

    monkeypatch.setattr(wf, "_COMPLETION_LOG", str(tmp_path / "task_completions.jsonl"))
    monkeypatch.setattr(wf, "_BLOCKED_LOG", str(tmp_path / "blocked_tasks.jsonl"))
    # ``on_pre_tool_call`` appends to a third live ledger with the same shape of
    # leak (profile_name="test" rows are visible in the operator's tool_events).
    monkeypatch.setattr(wf, "_TOOL_EVENT_LOG", str(tmp_path / "tool_events.jsonl"))


@pytest.fixture(autouse=True)
def _fence_sparkrun_argv(monkeypatch):
    """Fence literal-argv sparkrun calls for EVERY test in this suite.

    LIVE INCIDENT (t_be4b94ca, 2026-10-22): the operator's inference proxy on
    :4000 was SIGTERM'd twice while this suite ran. ``sparkrun proxy stop`` is
    exactly that, and ``hscc-cluster`` reaches it with literal argv —
    ``subprocess.run(["sparkrun", "proxy", "stop"], ...)`` in cluster_template.py
    (:225/:252/:381/:530 area) and ``SPARKRUN = "sparkrun"`` in clusterlib.py:21
    / hscc.py:34 / discovery.py:31 / recipe_cost.py:18 — raw calls that the
    daemon's ``HSCC_SPARKRUN_BIN`` autouse fence (hscc_daemon/tests/conftest.py:
    ``_hermetic_sparkrun_resolution``) cannot see at all. Fencing here was
    per-test (``patch.object(subprocess, "run", ...)``), so any test, helper or
    teardown that reached one of those sites without its own patch exec'd the
    operator's real CLI, which is on PATH on this host.

    This fixture makes that impossible by construction: the wrapper raises
    ``SparkrunFenceViolation`` instead of exec'ing the live CLI. Tests that patch
    ``subprocess.run``/``Popen`` themselves intercept first and are unaffected
    (they never reach exec); tests that want a sparkrun *command* point argv at a
    fake script under ``tmp_path``, which resolves elsewhere.
    """
    sparkrun_fence.install(monkeypatch)


#: argv signatures already surfaced by the guard fixture, so one leak fails
#: once instead of cascading into every later test.
_fence_reported = set()


@pytest.fixture(autouse=True)
def _record_sparkrun_calls():
    """Per-test fence recorder + the session guard's enforcement point.

    After the test (and its other fixtures' teardowns, which run first) no
    call may have been blocked unless a fence test asked for it. Failing HERE
    — a real test failure with traceback — rather than in a session-finish hook
    is deliberate: a blocked call in a fixture or teardown used to reach the
    operator's live proxy silently, and rewriting pytest's exitstatus that
    late is unreliable. Distinct leaks are reported once each so one leak does
    not cascade into 300 failures.
    """
    sparkrun_fence.SEEN.clear()
    yield sparkrun_fence.SEEN
    fresh = []
    for e in sparkrun_fence.unexpected_blocked():
        key = (tuple(e["argv"]), e["why"])
        if key not in _fence_reported:
            _fence_reported.add(key)
            fresh.append(e)
    if fresh:
        raise AssertionError(
            "SPARKRUN FENCE GUARD: a test/fixture tried to exec the operator's "
            f"live sparkrun CLI ({len(fresh)} call(s)). Without the fence this "
            "would have run for real — t_be4b94ca: literal-argv "
            "`sparkrun proxy stop` SIGTERM'd the live :4000 proxy. Offending "
            f"argv: {[e['argv'] for e in fresh]}. Point the test at a fake "
            "script under tmp_path, or patch subprocess.run / "
            "sparkrun_bridge.remote_cmd."
        )


def pytest_terminal_summary(terminalreporter):
    """Say out loud, at the end of every run of this suite, what the fence saw.

    A silent fence is indistinguishable from a suite that never tried: the
    operator's proxy was down for hours before anyone noticed. This line makes
    "no sparkrun-shaped call reached exec" part of the visible output.
    """
    lines = sparkrun_fence.report().splitlines()
    terminalreporter.write_sep("=", lines[0])
    for line in lines[1:]:
        terminalreporter.write_line(line)



@pytest.fixture(autouse=True)
def _pin_serving_json_to_tmp(monkeypatch, tmp_path):
    """Defense-in-depth: redirect EVERY module-level ``SERVING_JSON`` to a
    per-test tmp file so NO test can read or write fixture data through the
    operator's LIVE ~/.hscc/serving.json (t_501fb7f1 — the fourth live-state
    leak in this project).

    ``_provision_models`` stamps a unit's serve_cmd into SERVING_JSON whenever a
    launch returns 0. Several test helpers call it directly with mock subprocess
    and, historically, did NOT redirect SERVING_JSON — leaking fixture
    serve_cmds (e.g. recipe ~/recipes/orch.yaml → its absolute expansion,
    hosts 10.0.0.x, port 9000) into the real serving.json. Tests that need a
    SPECIFIC serving.json still override it themselves (monkeypatch.setattr);
    this fixture only guarantees the default is never the live path.

    ``clusterlib.SERVING_JSON`` joined the pin with F13 (t_b21a939e): the
    reaper's staleness guard reads that constant, and a guard that silently reads
    the operator's real serving.json makes every reap test order-dependent on the
    host's fleet — the same "test read production" shape as the leak above, in the
    read direction. Unpinned it answers whatever the live fleet happens to declare.
    """
    import cluster_template as ct
    import clusterlib as cl
    monkeypatch.setattr(ct, "SERVING_JSON", tmp_path / "serving.json")
    monkeypatch.setattr(cl, "SERVING_JSON", str(tmp_path / "serving.json"))


@pytest.fixture(autouse=True)
def _pin_expected_up_marker_to_tmp(monkeypatch, tmp_path):
    """Defense-in-depth (same doctrine as _pin_serving_json_to_tmp): a real
    ``cmd_cluster_up`` / ``cmd_cluster_down`` now records/clears the
    post-boot expected_up marker (t_576964d5), so NO test may leave a live
    marker in ~/.hscc — an unredirected marker would arm a real post-boot
    relaunch decision AND trip the no-live-leak audits. Redirect the daemon
    module constant to the per-test tmp dir (best-effort: if hscc_daemon is
    not importable in this leg, the CLI's own fail-soft import already
    returns None and nothing is written).
    """
    try:
        from hscc_daemon import post_boot
    except Exception:
        return
    monkeypatch.setattr(post_boot, "EXPECTED_UP_FILE",
                        str(tmp_path / "expected-up.json"))
    # post_boot binds daemon_ops.log at import (the same reason _load_cli
    # patches health.log / daemon_ops.log): a marker record/clear from a CLI
    # test must not append a line to the operator's LIVE ~/.hscc/daemon.log.
    monkeypatch.setattr(post_boot, "log", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _stub_sparkrun_proxy_write(monkeypatch):
    """Defense-in-depth (same doctrine as _pin_serving_json_to_tmp): NO test may
    drive the real sparkrun proxy.yaml write path.

    ``_apply_proxy_declaration``'s default writer shells into sparkrun's venv
    and merges into ``~/.config/sparkrun/proxy.yaml`` — the operator's LIVE
    balancer config. On this host sparkrun IS on PATH, so an apply-integration
    test on a uniform_pool template would otherwise write the real file. Here the
    default writer is a no-op recorder that reports "already in effect" (changed
    False — no restart_required, apply stays successful); a test that wants a
    different outcome monkeypatches ``ct._sparkrun_proxy_write`` (or passes
    ``_write=``) itself, which runs after this fixture and wins.
    """
    import cluster_template as ct
    calls = []

    def _stub(regions):
        calls.append(regions)
        return {"ok": True, "error": None, "mode": "direct", "changed": False,
                "before": None, "after": None}

    monkeypatch.setattr(ct, "_sparkrun_proxy_write", _stub)
    monkeypatch.setattr(ct, "_SPARKRUN_WRITE_CALLS", calls)


@pytest.fixture(autouse=True)
def _pin_proxy_log_archive_to_tmp(monkeypatch, tmp_path):
    """Defense-in-depth (same doctrine as ``_pin_serving_json_to_tmp``): NO test
    may read the operator's LIVE sparkrun ``litellm.log`` or create/write
    ``~/.hscc/proxy-logs``.

    t_569fb349: ``install_proxy`` now takes a pre-start copy of sparkrun's
    gateway log — the same preservation seam t_9713c765 wired into the daemon's
    repair path. The apply tests exercise ``install_proxy`` with only
    ``subprocess.run`` patched out, so unpinned that copy would run for real on
    every one of them: reading the operator's live log and creating
    ``~/.hscc/proxy-logs`` on a host where the proxy is up. Pin both sides the
    way ``hscc_daemon/tests/conftest.py`` pins them for its own leg —
    ``PROXY_LOG_DIR`` is the WRITE side, ``SRC_OVERRIDE`` the READ side, pointed
    at a path that does not exist so the default is a no-op by construction.
    A test that wants a real archive points ``SRC_OVERRIDE`` at its own tmp file
    (its monkeypatch runs after this fixture and wins).

    Also resets the once-per-process archive guard, so no test inherits another
    test's "already copied" state.
    """
    try:
        import cluster_template as ct
        ct._reset_proxy_log_archive_once()
    except Exception:
        pass
    try:
        from hscc_daemon import proxy_log_archive as pla
    except Exception:
        return  # hscc_daemon not importable in this leg; the seam is fail-soft
    monkeypatch.setattr(pla, "PROXY_LOG_DIR", str(tmp_path / "proxy-logs"))
    monkeypatch.setattr(pla, "SRC_OVERRIDE", str(tmp_path / "absent-litellm.log"))
    monkeypatch.setattr(pla, "PROXY_LOG_KEEP", 5)
    monkeypatch.setattr(pla, "PROXY_LOG_CAP_BYTES", 64 * 1024 * 1024)


#: clusterlib's topology names are LAZY (module ``__getattr__`` -> discovery).
_TOPOLOGY_NAMES = ("HEAD", "NODES", "NAS_HOST")


#: What `sparkrun cluster list --json` answers for EVERY test in this suite
#: (the sanctioned documentation range, same IPs as _pin_topology above). The
#: real I/O boundary is pinned by _pin_discovery_io below; this is its payload.
FIXTURE_CLUSTER_JSON = json.dumps([{
    "name": "hscc",
    "hosts": ["192.0.2.10", "192.0.2.11", "192.0.2.12", "192.0.2.13"],
    "user": "spark", "cache_dir": "/mnt/nas", "default": True,
}])


@pytest.fixture(autouse=True)
def _pin_discovery_io(monkeypatch, tmp_path):
    """Pin discovery's ENTIRE I/O boundary: no live sparkrun, no live files.

    Same doctrine as `_stub_sparkrun_proxy_write` and the daemon's
    `_hermetic_topology` (t_be4b94ca added this after the sparkrun fence caught
    it): `ops.cluster_status` calls `discovery.discover()` best-effort, and
    discover() shells out to a REAL `sparkrun cluster list --json` and writes
    the operator's `~/.hscc/discovery_cache.json` — on EVERY test that touches
    cluster_status. Here:

      * the three ~/.hscc files discovery reads point at per-test tmp paths,
      * `_run` answers the fixture cluster for `cluster list` and fails anything
        else (so a curl/ssh probe can never reach a node),
      * `_write_cache` is a recorder, never the real file.

    A test that wants different answers patches `discovery._run` itself — its
    monkeypatch runs after this fixture and wins.
    """
    import discovery as d

    calls = []

    def _inert_run(args, timeout=20):
        calls.append(list(args))
        if len(args) >= 3 and args[1:3] == ["cluster", "list"]:
            return {"ok": True, "stdout": FIXTURE_CLUSTER_JSON, "stderr": ""}
        return {"ok": False, "stdout": "", "stderr": "inert test default"}

    monkeypatch.setattr(d, "CLUSTER_JSON", str(tmp_path / "cluster.json"))
    monkeypatch.setattr(d, "DISCOVERY_CACHE", str(tmp_path / "discovery_cache.json"))
    monkeypatch.setattr(d, "SERVING_JSON", str(tmp_path / "serving.json"))
    monkeypatch.setattr(d, "_run", _inert_run)
    monkeypatch.setattr(d, "_write_cache", lambda topo: calls.append(["_write_cache"]))


@pytest.fixture
def fake_serving(monkeypatch, tmp_path):
    """Plant a FAKE serving.json (TEST-NET-1 nodes only) and hand back the planter.

    The reaper's whole notion of "orphan" comes from this file, so the reap tests
    state it as content rather than monkeypatching a reader: the guard branches are
    file-state branches (absent / unparseable / unit-less), and a stubbed reader
    cannot express them. ``_pin_serving_json_to_tmp`` has already moved the default
    path into ``tmp_path``, which is where this writes.

        fake_serving([{"name": "orch", "nodes": ["192.0.2.11"]}])  # a fleet that serves .11
        fake_serving(raw="not json{{{")                              # corrupt on purpose
        fake_serving(path=some_dir)                                  # an unreadable path

    Returns the path written. Calling it with no arguments writes
    ``{"units": []}`` — the "parsed but declared nothing" shape.
    """
    import clusterlib as cl

    def _plant(units=(), *, raw=None, path=None):
        target = str(path or tmp_path / "serving.json")
        body = raw if raw is not None else json.dumps({"units": list(units)})
        with open(target, "w") as fh:
            fh.write(body)
        monkeypatch.setattr(cl, "SERVING_JSON", target)
        return target

    return _plant


@pytest.fixture(autouse=True)
def _reset_recipe_cost_caches():
    """recipe_cost keeps two MODULE-LEVEL caches keyed by recipe string
    (`_CACHE`, `_EXISTS_CACHE`). They survive monkeypatched runners, so without
    this a test that injects a fake cost/probe leaks its answer into every later
    test that asks about the same recipe — order-dependent green.
    """
    import recipe_cost as rc
    rc._CACHE.clear()
    rc._EXISTS_CACHE.clear()
    yield
    rc._CACHE.clear()
    rc._EXISTS_CACHE.clear()


@pytest.fixture
def fake_sparkrun_cli(tmp_path):
    """A FAKE sparkrun CLI for tests that must exercise the real argv path.

    The sparkrun fence blocks the operator's live CLI (see sparkrun_fence.py);
    this is the sanctioned way to still run code that builds `sparkrun ...`
    argv: write an executable under tmp_path and point the module's SPARKRUN
    name at it. Records argv per call in `fake.calls`.
    """
    script = tmp_path / "sparkrun"
    binlog = tmp_path / "calls.txt"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{binlog}'\n"
        "cat \"${SPARKRUN_FAKE_STDOUT:-/dev/null}\"\n"
        "exit ${SPARKRUN_FAKE_RC:-0}\n")
    script.chmod(0o755)
    script.calls = lambda: (binlog.read_text().splitlines()  # noqa: no-live-argv
                            if binlog.exists() else [])
    return script


@pytest.fixture(autouse=True)
def _pin_topology():
    """Pin cluster topology to fixed example IPs so tests are independent of
    the machine's live ~/.hscc/cluster.json (which clusterlib resolves from at
    import). Tests assert against these documentation-range addresses.

    Deliberately NOT ``monkeypatch.setattr(clusterlib, "HEAD", ...)``: setattr
    READS the old value first to build its undo, and reading those names
    triggers clusterlib's lazy ``__getattr__`` -> ``discovery.discover()`` ->
    a REAL ``sparkrun cluster list --json`` (plus a discovery_cache write) on
    EVERY test in this suite. The sparkrun fence (t_be4b94ca) caught it on its
    first run. Writing straight into ``module.__dict__`` shadows ``__getattr__``
    without invoking it, and teardown deletes the pins so the lazy mechanism is
    handed back — same doctrine as hscc_daemon/tests/conftest.py::_hermetic_topology.
    """
    saved = {n: clusterlib.__dict__[n] for n in _TOPOLOGY_NAMES
             if n in clusterlib.__dict__}
    clusterlib.__dict__.update({
        "HEAD": "192.0.2.10",
        "NODES": ["192.0.2.11", "192.0.2.12", "192.0.2.13"],
        "NAS_HOST": "192.0.2.20",
    })
    yield
    for name in _TOPOLOGY_NAMES:
        clusterlib.__dict__.pop(name, None)
    clusterlib.__dict__.update(saved)


@pytest.fixture(autouse=True)
def _no_real_unit_probe(monkeypatch):
    """apply's already-serving skip probes each span node's /v1/models; tests
    use placeholder hosts, so default to "not serving" (the pre-skip behaviour:
    --ensure runs) and never open a socket. Tests that exercise the skip patch
    ``cluster_template._unit_models_probe`` themselves."""
    try:
        import cluster_template as _ct
    except Exception:
        return
    monkeypatch.setattr(_ct, "_unit_models_probe",
                        lambda url, timeout=2: {"ok": False, "models": [], "error": "test"})


@pytest.fixture(scope="session", autouse=True)
def _hermetic_kanban_home(tmp_path_factory):
    """Pin the KANBAN root so no test in this leg reaches the live boards dir.

    Same fence as ``hscc-project/conftest.py::_hermetic_kanban_home`` and the
    daemon leg's ``_hermetic_kanban_root``. This leg needs it because
    ``workflow.py``'s kanban-truth probes read task rows/comments through the
    real kanban library whenever a case does not inject a fake — a straggler
    read then lands on the operator's live boards.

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
    ``pytest hscc-cluster/tests`` run, which has no runner.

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


# t_598fae61: the apply-side caps DIRECTIVES (HSCC_MAX_IN_PROGRESS /
# _PER_PROFILE) are read at CALL time by cluster_template
# ._caps_directives_from_env — an operator value inherited from a
# gateway-spawned shell would silently move existing caps inside tests.
# Every test starts directive-free; the tests that pass a directive setenv
# it themselves.
@pytest.fixture(autouse=True)
def _caps_directive_scrub(monkeypatch):
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS", raising=False)
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", raising=False)
