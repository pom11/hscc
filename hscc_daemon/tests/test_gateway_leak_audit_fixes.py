"""AUDIT t_f73d5f21 repros — one test per CONFIRMED finding.

Each test asserts the CORRECT law (never the bug), so it is red at the
audited revision and green once the finding is fixed. The markers are
deleted finding-by-finding as the fixes land; a marker whose test passes
is a strict-xfail failure, so a fix can never leave a stale marker
behind.

The audit's own drivers were fenced one-shot rigs (subprocess stubbed,
HOME sealed) that were deleted after the run; these are the in-repo,
hermetic forms of the same probes — no argv reaches a real binary.
"""

import importlib.util
import io
import sys
import json
from datetime import datetime, timedelta, timezone

import pytest

from hscc_daemon import gateway_leak as gl
from hscc_daemon.tests import test_gateway_leak as base

_CFG = base._cfg
_TICK = base._tick
_holds_state = base._holds_state
_StartCli = base._StartCli

AUDIT = "t_f73d5f21"

NO_SWAP_MAC = "total = 0.00M used = 0.00M free = 0.00M"
NO_SWAP_LINUX = "MemTotal:  32768 kB\nSwapTotal:       0 kB\nSwapFree:         0 kB\n"


# ── F1 / F3 — a host with NO swap configured is not a swap-exhausted host ──

def test_no_swap_host_reads_as_unknown_not_zero(tmp_path, monkeypatch):
    """`_default_swap_free_mb` must return None (UNKNOWN), never 0.0, when
    the host has no swap at all.

    "Free swap" has no meaning on a host with zero swap capacity, and
    UNKNOWN acts on nothing is this module's own discipline (every parse
    failure path returns None). Reading it as 0 makes the ceiling arm
    permanently true: on main a healthy gateway is kickstarted WITHOUT
    the drain once per rate window, and even under the materiality gate a
    4-8 GB gateway still is (F3).

    The leg's autouse seal replaces the default samplers with `None`
    stubs (conftest._hermetic_gateway_leak_sampling), so this case drives
    a FRESH, unsealed copy of the module — top-level import has no side
    effects, and the sampling only ever reaches the monkeypatched probe
    and the StringIO below. No host read happens either way.
    """
    spec = importlib.util.spec_from_file_location("hscc_daemon._gl_unsealed",
                                                 gl.__file__)
    real = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = real                    # resolves the relative imports
    try:
        spec.loader.exec_module(real)
    finally:
        sys.modules.pop(spec.name, None)
    assert real._default_swap_free_mb is not gl._default_swap_free_mb

    seen = {}

    def _probe(argv, timeout=None):
        seen["argv"] = list(argv)
        return NO_SWAP_MAC

    monkeypatch.setattr(real, "_probe_argv", _probe)
    assert real._default_swap_free_mb() is None
    assert seen["argv"], "the probe never ran — the None is not the fix"

    monkeypatch.setattr("sys.platform", "linux")     # restored by the mark
    opener_seen = {}

    def _open(path, *a, **k):
        opener_seen["path"] = str(path)
        return io.StringIO(NO_SWAP_LINUX)

    monkeypatch.setattr("builtins.open", _open)
    assert real._default_swap_free_mb() is None
    assert opener_seen["path"].endswith("/proc/meminfo")

    # A host WITH swap capacity keeps the exhausted reading (the fix is
    # about capacity, not about the number 0).
    monkeypatch.setattr(real, "_probe_argv", lambda argv, timeout=None:
                        "total = 2.00G used = 2.00G free = 0.00M")
    monkeypatch.setattr("sys.platform", "darwin")
    assert real._default_swap_free_mb() == 0.0


# ── F2 — the host-pressure stamp must not put a string in ok ─────────────

def test_host_pressure_stamp_ok_stays_boolean(tmp_path):
    """ok is a BOOLEAN contract field; the WARN lives in the detail.

    Fixed on this branch (AUDIT t_f73d5f21 F2): the marker was deleted the
    run this repro reported XPASS(strict) against the fix.

    The package's established warn shape (verify.py's own convention, as
    documented by cron_watchers / proxy_router) is `ok: True` plus a
    "WARN:"-prefixed detail, precisely so no consumer has to learn a
    third state. A string in `ok` is invisible to verify's
    `ok is False` sweep and truthy to trigger's `not ok` test.
    """
    _ok, st = _TICK(tmp_path, footprint=1.7, swap=303.0)
    assert st["status"] == "host-pressure-swap-low"
    assert isinstance(st["ok"], bool), f"ok is {type(st['ok']).__name__}"
    assert st["host_pressure"].startswith("WARN:")


# ── F2 consumers — the three surfaces agree the episode is a WARN ────────
#
# The finding was not only the field's TYPE, it was the DISAGREEMENT: one
# surface showed the raw string, the other two said HEALTHY. A fix that made
# `ok` boolean and touched nothing else would have made all three say HEALTHY
# — consistent, and a worse lie. These three cases pin the verdict each
# consumer now owes the same episode.

def _host_pressure_state_dir(tmp_path, ok=None):
    """One real host-pressure tick stamped to a tmp state dir (the FIXED
    shape); ``ok`` overrides the stamp for a control row.
    """
    state = tmp_path / "state"
    state.mkdir()

    def _write(stream, data):
        row = dict(data)
        row["last_check"] = datetime.now(timezone.utc).isoformat()
        if ok is not None:
            row["ok"] = ok
        (state / f"{stream}.json").write_text(json.dumps(row))
        return row

    gl.check_gateway_leak(
        pid_fn=lambda: 74857, threads_fn=lambda p: 40,
        footprint_fn=lambda p: 1.7, swap_free_fn=lambda: 303.0,
        config_fn=lambda: _CFG(),
        executor_fn=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("a host-pressure episode must never reach the executor")),
        write_state_fn=_write,
        load_record_fn=lambda path=None: {},
        emit_fn=lambda *a, **k: None,
        now=1000.0)
    return state


def test_f2_verify_names_the_warn_instead_of_reporting_healthy(tmp_path):
    """Consumer 1 — verify: a WARN row is never a RED, and never silent."""
    from hscc_daemon import verify

    state = _host_pressure_state_dir(tmp_path)
    res = verify.check_daemon_streams(state_dir=str(state))
    # The guard itself is healthy: a warn is not a fault (that IS the warn
    # shape). But the episode may no longer be flattened into "all N
    # streams healthy" — the stream is named, with its own WARN detail.
    assert res["ok"] is True, res["detail"]
    assert "gateway_leak.json" in res["detail"], res["detail"]
    assert "WARN:" in res["detail"], res["detail"]

    # Control: the same dir with an honest green row says nothing about a
    # warn — the naming is not a blanket suffix.
    (state / "gateway_leak.json").write_text(json.dumps({
        "ok": True, "status": "ok",
        "last_check": datetime.now(timezone.utc).isoformat()}))
    clean = verify.check_daemon_streams(state_dir=str(state))
    assert clean["ok"] is True and "WARN" not in clean["detail"], clean


def test_f2_hscc_status_renders_warn_never_ok():
    """Consumer 2 — `hscc status`: the surface that noticed must still notice."""
    from hscc_daemon import cli

    warn_row = {"ok": True, "status": "host-pressure-swap-low",
                "host_pressure": "WARN: swap free 303.0 MB < 500.0 MB floor"}
    assert cli._status_for(warn_row) == ("WARN", "!")

    # Controls: an honest green row and a real failure are unaffected.
    assert cli._status_for({"ok": True, "status": "ok"}) == ("OK", "✓")
    assert cli._status_for({"ok": False, "status": "breach"}) == ("FAIL", "✗")


def test_f2_trigger_fires_no_degraded_event_for_a_warn_but_does_for_a_fault(
        tmp_path, monkeypatch):
    """Consumer 3 — trigger: a warn is NOT a degradation; a fault still is.

    Non-vacuity is the control: the same rig with ok=False fires, so the
    warn case's silence is a verdict, not a rig that never worked.
    """
    from hscc_daemon import trigger

    fired = []
    rule = {"id": "t_204daadc-f2", "trigger_type": "event",
            "condition": {"metric": "event_type", "op": "==",
                          "value": "state.gateway_leak.degraded"},
            "action": {"type": "notify", "message": "degraded"}}
    monkeypatch.setattr(trigger, "load_triggers", lambda: [rule])
    monkeypatch.setattr(trigger, "load_cooldowns", lambda: {})
    monkeypatch.setattr(trigger, "save_cooldowns", lambda c: None)
    monkeypatch.setattr(trigger, "read_events_tail", lambda limit=100: [])
    monkeypatch.setattr(trigger, "write_state", lambda *a, **k: {})
    monkeypatch.setattr(trigger, "fire_trigger_action",
                        lambda rule, target, **k: fired.append(
                            target["event_type"]))

    row = json.loads((_host_pressure_state_dir(tmp_path)
                      / "gateway_leak.json").read_text())
    monkeypatch.setattr(trigger, "read_all_states",
                        lambda: {"gateway_leak": row})
    trigger.trigger_engine()
    assert fired == [], "a WARN must not page as a degradation"

    row["ok"] = False                        # control: a real fault
    trigger.trigger_engine()
    assert fired == ["state.gateway_leak.degraded"], fired


# ── F4 — a second episode may never clobber a KEPT (unreleased) trail ────

def test_second_episode_plan_merges_the_kept_trail(tmp_path, monkeypatch):
    """Episode 2's plan-persist must UNION with a trail it does not own.

    The trail is the ONLY thing release_recorded_holds can replay, and
    the release path logs the promise "the holds entry is KEPT, so the
    next daemon start retries the same list" that this write destroys.
    Cards blocked on a reason ending "resumes automatically" with no
    trail are the forever-block class.
    """
    from hscc_daemon import kanban_pause as kp

    reason = f"{gl.HOLD_REASON_PREFIX} (threads 4489 > 1500) — do not " \
             "dispatch; resumes automatically"
    path = str(tmp_path / "gateway-leak-state.json")
    gl._save_record({"last_restart_at": 900.0,
                     "holds": gl._holds_doc(reason,
                                            {"alpha-board": ["t_episode_1"]})},
                    path)

    cli = _StartCli({"beta-board": {"t_new": "ready"}}, {})
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    monkeypatch.setattr(kp, "list_cards_ok",
                        lambda board, run=None: (True, [
                            {"id": "t_new", "status": "ready"}]))
    monkeypatch.setattr(gl, "_enum_boards_ok", lambda: (True, ["beta-board"]))

    held = gl._default_hold_dispatch(reason, run_hermes=cli, record_path=path)
    assert held == {"beta-board": ["t_new"]}

    doc = json.loads(open(path).read())[gl.HOLDS_KEY]
    assert sorted(doc["boards"].get("alpha-board", [])) == ["t_episode_1"], \
        "episode 1's unreleased trail was clobbered"
    assert sorted(doc["boards"].get("beta-board", [])) == ["t_new"]
    assert doc["reason"] == reason and doc["armed_at"]  # the trail's identity

    # An entry that is NOT ours is never rewritten — and an
    # un-persistable plan blocks NOTHING.
    gl._save_record({"holds": {"reason": "someone else", "boards":
                               {"alpha-board": ["t_mine"]}}}, path)
    before = len(cli.calls)
    assert gl._default_hold_dispatch(reason, run_hermes=cli,
                                     record_path=path) == {}
    assert json.loads(open(path).read())[gl.HOLDS_KEY]["reason"] == \
        "someone else"
    assert not [c for c in cli.calls[before:] if c[2] == "block"], \
        "blocked despite an un-mergeable trail (the forever-block class)"


# ── F5 — a full drain window must not read as a stale stream ────────────

def test_full_drain_window_is_not_reported_stale(tmp_path):
    """verify must tolerate a stamp aged past 600 s on this stream.

    The sequence is drain_timeout 600 + kickstart up to 30 + restart
    verify 60 + the release loop, all before the tail stamp. A guard
    executing its one designed duty is the case the cadence comment
    promises verify "never cries wolf" on.
    """
    from hscc_daemon import verify

    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway_leak.json").write_text(json.dumps({
        "ok": True, "status": "restarted",
        "last_check": (datetime.now(timezone.utc)
                       - timedelta(seconds=700)).isoformat(),
    }))
    res = verify.check_daemon_streams(state_dir=str(state))
    assert res["ok"] is True, res["detail"]
    assert "gateway_leak" not in res["detail"]


def test_worst_case_tick_s_is_the_declared_mutation_budget():
    """The declaration is the SUM of what the mutation path actually spends
    — drain grace + kickstart argv bound + restart-verify poll — computed
    from the config, never a restated literal. Raise drain and the
    bound moves with it; that config coupling is the whole point of (F5).
    """
    cfg = {"drain_timeout_s": 600.0, "restart_verify_timeout_s": 60.0}
    assert gl.worst_case_tick_s(cfg) == (
        600.0 + gl._MUTATION_ARGV_TIMEOUT_S + 60.0)
    cfg["drain_timeout_s"] = 1800.0
    assert gl.worst_case_tick_s(cfg) == 1890.0


def test_mutation_argv_default_is_the_named_constant():
    """_run_argv's default timeout IS the constant the budget sums. A
    drifted literal here would silently shrink the declared bound below
    the time the kickstart can actually take — re-opening F5 at the
    declaration site."""
    import inspect
    default = inspect.signature(gl._run_argv).parameters["timeout"].default
    assert default == gl._MUTATION_ARGV_TIMEOUT_S


def test_registry_declares_the_gateway_leak_value():
    """daemon_ops is the ONE registry name->module map (no second one in
    verify/report_audit); the registry value is the stream's own live
    computation."""
    from hscc_daemon import daemon_ops
    declared = daemon_ops.stream_worst_case_ticks()
    assert declared["gateway_leak"] == gl.worst_case_tick_s()


def test_declared_tick_bounds_the_limit_exactly(tmp_path):
    """The widened limit for a declared stream is
    ``tick + interval + jitter`` = 690 + 60 + 90 = 840 s: a stamp inside
    it is fresh, a stamp past it is stale — the declaration is a BOUND,
    not a free pass."""
    from hscc_daemon import verify

    def stamp_dir(age_s):
        state = tmp_path / f"state-{age_s}"
        state.mkdir()
        (state / "gateway_leak.json").write_text(json.dumps({
            "ok": True,
            "last_check": (datetime.now(timezone.utc)
                           - timedelta(seconds=age_s)).isoformat(),
        }))
        return str(state)

    kw = {"stream_intervals": {"gateway_leak": 60},
          "stream_worst_case_s": {"gateway_leak": 690.0}}
    res = verify.check_daemon_streams(state_dir=stamp_dir(839), **kw)
    assert res["ok"] is True, res["detail"]
    res = verify.check_daemon_streams(state_dir=stamp_dir(841), **kw)
    assert res["ok"] is False
    assert "gateway_leak.json: stale" in res["detail"]


def test_undeclared_streams_keep_the_cadence_only_rule(tmp_path):
    """A declaration is per-stream law, not a global amnesty: a sibling
    stream on the same 60 s cadence with no declaration is still stale
    past the 600 s floor."""
    from hscc_daemon import verify

    state = tmp_path / "state"
    state.mkdir()
    (state / "dgx.json").write_text(json.dumps({
        "ok": True,
        "last_check": (datetime.now(timezone.utc)
                       - timedelta(seconds=610)).isoformat(),
    }))
    res = verify.check_daemon_streams(
        state_dir=str(state),
        stream_intervals={"gateway_leak": 60, "dgx": 60},
        stream_worst_case_s={"gateway_leak": 690.0})
    assert res["ok"] is False
    assert "dgx.json: stale" in res["detail"]


# ── F7 — the rate window must bound the lockout, not just re-entry ───────

def test_clock_step_back_does_not_stretch_the_lockout():
    """1 h of forward clock skew must not inflate a 6 h window to 7 h."""
    cfg = _CFG()
    now = 1_000_000.0
    out = gl.run_restart(cfg, {"last_restart_at": now + 3600.0}, "threads",
                         now=now, ceiling=False,
                         hold_fn=lambda r: {}, running_fn=lambda: 0,
                         release_fn=lambda h: [], kickstart_fn=lambda: {},
                         gateway_ok_fn=lambda: True, sleep_fn=lambda s: None,
                         emit_fn=lambda *a, **k: None,
                         save_fn=lambda rec, path=None: None,
                         record_path=None)
    assert out["action"] == "rate-limited"
    assert out["seconds_until_next"] <= cfg["rate_limit_s"], out
