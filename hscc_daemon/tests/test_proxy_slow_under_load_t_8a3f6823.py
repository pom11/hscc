"""t_8a3f6823 — SLOW-under-load is not HUNG: never relaunch a busy proxy.

Incident class (reviewer 22:00-22:1x evidence, 2026-12-24): the fleet
oversaturated, litellm answered the completion probe slowly, the daemon
graded 3 consecutive 10 s timeouts as HUNG and relaunched a MERELY-SLOW
proxy — and every relaunch killed the calls in flight, deepening the very
queue it was meant to cure.

The law this file pins:
  (a) busy-and-slow -> NO relaunch, NO HUNG verdict; the stream carries the
      NAMED state `SLOW-under-load` (running/waiting counters > 0 means the
      engines are alive and serving — the proxy is waiting behind them);
  (b) the episode is logged ONCE, not once per tick;
  (c) empty-and-timeout (every node reports 0 running + 0 waiting) keeps the
      current path: the 3rd timeout is HUNG and fires the
      stop -> stale-clear -> plain start remedy (opposite control — the
      guard may never silence a true never-answer);
  (d) when the episode ENDS (nodes drain to idle while timeouts continue),
      HUNG fires then, on the drained evidence.

Rig discipline identical to test_proxy_timeout_not_tcc_t_f92fc770.py:
TEST-NET-1 hosts only, every live surface (completion probe, listener,
sparkrun record, run_cmd, _proxy_signal) stubbed — no argv from these
tests may ever reach a real binary. The node counters themselves are
stubbed at throughput.fetch_node_metrics — the SAME Prometheus parser the
G/T/E streams trust, never a second /metrics implementation.
"""

import pytest

from hscc_daemon import health
from hscc_daemon import serving
from hscc_daemon import state as state_mod
from hscc_daemon import throughput

_UNIT = {"id": "w1", "role": "worker", "keepalive": True,
         "nodes": ["192.0.2.2"], "port": 8001, "recipe": "r"}
_UNIT2 = {"id": "w2", "role": "worker", "keepalive": True,
          "nodes": ["192.0.2.3"], "port": 8001, "recipe": "r"}
_SERVING = {"version": 2, "units": [dict(_UNIT), dict(_UNIT2)]}
_CATALOGUE_OK = {"ok": True, "models": ["worker-model"], "error": ""}

TIMEOUT_SLOW = {"ok": False, "status": None, "skipped": False,
                "error": "TimeoutError: The read operation timed out",
                "kind": "timeout", "errno": None, "elapsed_s": 16.2}

STREAK = "completion_timeout_streak"
SLOW_KEY = "slow_under_load"


@pytest.fixture(autouse=True)
def _no_real_alerts(monkeypatch):
    """No osascript, no events.jsonl into the operator's home — ever."""
    sent, events = [], []
    monkeypatch.setattr(
        health, "send_macos_notification",
        lambda title, msg, **kw: sent.append((title, msg)))
    monkeypatch.setattr(
        health, "emit_event",
        lambda name, payload=None, **kw: events.append((name, payload, kw)))
    yield {"notifications": sent, "events": events}


def _rig(tmp_hfcc_dir, monkeypatch, *, metrics=None):
    """check_proxy with every live surface stubbed (t_f92fc770 rig shape).

    `metrics` maps node -> the /metrics dict fetch_node_metrics returns
    (running/waiting keys), None entries model an unreachable endpoint.
    """
    monkeypatch.setattr(health, "PROXY_TCC_VERIFY_WAIT_S", 0.0,
                        raising=False)
    logs = []
    monkeypatch.setattr(health, "log",
                        lambda msg, level="INFO": logs.append((level, msg)))
    state_dir = tmp_hfcc_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(serving, "KEEPALIVE_NODES",
                        {"192.0.2.2", "192.0.2.3"})
    monkeypatch.setattr(serving, "load_serving",
                        lambda *a, **k: dict(_SERVING))
    monkeypatch.setattr(health, "_proxy_listener",
                        lambda: (4242, "litellm --config /tmp/stub.yaml"))
    monkeypatch.setattr(health, "_proxy_tracked_pid", lambda: 4242)
    monkeypatch.setattr(health, "_router_drift_probe",
                        lambda: {"status": "skip", "warn": False,
                                 "detail": "stubbed"})
    monkeypatch.setattr(health, "_proxy_models_probe",
                        lambda url, timeout=5: dict(_CATALOGUE_OK))
    monkeypatch.setattr(health, "_proxy_backend_probe",
                        lambda url=None, timeout=5: {
                            "ok": False, "backends": set(),
                            "error": "stubbed — drift check skipped"})
    monkeypatch.setattr(health, "_fleet_unit_backends",
                        lambda serving_data=None, probe=None:
                        (set(), set()))
    monkeypatch.setattr(health, "_proxy_completion_probe",
                        lambda url=None, model=None, timeout=None:
                        dict(TIMEOUT_SLOW))
    calls = []
    monkeypatch.setattr(
        health, "run_cmd",
        lambda argv, **kw: calls.append(list(argv)) or
        {"ok": True, "output": "relaunched (stub)"})

    def _no_real_signal(pid, sig):
        raise AssertionError(
            f"test guard: real _proxy_signal called for pid {pid} sig {sig}")
    monkeypatch.setattr(health, "_proxy_signal", _no_real_signal)
    # 4242 is a stub, but the relaunch path asks the OS whether it is alive:
    # on a host that happens to run a real pid 4242 the test then reached the
    # signal guard above. Tests that need a live pid override this.
    monkeypatch.setattr(health, "_proc_alive", lambda pid: False)

    def fetch(url, timeout=4):
        for node, m in (metrics or {}).items():
            if node in url:
                return None if m is None else dict(m)
        return None
    monkeypatch.setattr(throughput, "fetch_node_metrics", fetch)
    health.reset_proxy_verdict_memory()
    return {"logs": logs, "run_cmd": calls}


def _joined(rig):
    return " ".join(m for _l, m in rig["logs"])


def _honest_relaunch(monkeypatch, calls):
    """Model an honest stop: the recorded pid exits when `proxy stop` runs."""
    stopped = {"v": False}
    monkeypatch.setattr(health, "_proc_alive",
                        lambda pid: not stopped["v"])

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[1:3] == ["proxy", "stop"]:
            stopped["v"] = True
        return {"ok": True, "output": "stub"}
    monkeypatch.setattr(health, "run_cmd", run)
    return calls


# ── (a) busy-and-slow: NO relaunch, NAMED state ─────────────────────────────

BUSY = {"192.0.2.2": {"running": 2, "waiting": 0},
        "192.0.2.3": {"running": 0, "waiting": 1}}


def test_busy_and_slow_never_relaunches_and_names_the_state(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """3 consecutive timeouts while nodes report requests running/waiting:
    no sparkrun command, no HUNG — the named SLOW-under-load state instead."""
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics=BUSY)
    assert health.check_proxy() is True   # streak 1
    assert health.check_proxy() is True   # streak 2
    assert health.check_proxy() is True, (
        "busy-and-slow must stay green — a relaunch kills the calls in "
        "flight")
    assert rig["run_cmd"] == [], (
        f"a busy proxy must never be relaunched, got {rig['run_cmd']}")
    st = state_mod.read_state("proxy") or {}
    assert st["ok"] is True
    assert st.get(STREAK) == 3, "the timeouts are still counted"
    slow = st.get(SLOW_KEY)
    assert isinstance(slow, dict) and slow.get("active") is True, (
        f"the stream must carry the NAMED slow-under-load state, got {st}")
    joined = _joined(rig)
    assert "SLOW-under-load" in joined
    assert health.PROXY_HUNG_ALARM not in joined, "a busy proxy is never HUNG"
    assert _no_real_alerts["notifications"] == []


def test_busy_suppression_logged_once_per_episode(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """(b) Episode discipline: 4 busy timeout ticks name the state once,
    not once per tick."""
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics=BUSY)
    for _ in range(4):
        assert health.check_proxy() is True
    names = [m for _l, m in rig["logs"] if "SLOW-under-load" in m]
    assert len(names) == 1, (
        f"expected ONE named episode line, got {len(names)}: {names}")
    st = state_mod.read_state("proxy") or {}
    assert st.get(STREAK) == 4, "counting continues while suppressed"


def test_busy_episode_carries_since_across_ticks(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """The episode record is durable: a second busy-suppressed tick keeps
    the original `since`, so an audit can measure the episode length."""
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics=BUSY)
    for _ in range(3):
        assert health.check_proxy() is True
    since = (state_mod.read_state("proxy") or {})[SLOW_KEY]["since"]
    assert health.check_proxy() is True
    assert (state_mod.read_state("proxy") or {})[SLOW_KEY]["since"] == since
    assert rig["run_cmd"] == []


# ── (c) empty-and-timeout: the current HUNG path stays armed ────────────────

IDLE = {"192.0.2.2": {"running": 0, "waiting": 0},
        "192.0.2.3": {"running": 0, "waiting": 0}}


def test_empty_and_timeout_relaunch_fires(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """OPPOSITE CONTROL (the fence law's opposite-control rule): every node
    reports 0 running + 0 waiting and the completion never answers — the
    3rd timeout is the true HUNG and the stop -> start remedy runs."""
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics=IDLE)
    assert health.check_proxy() is True   # streak 1
    assert health.check_proxy() is True   # streak 2
    calls = _honest_relaunch(monkeypatch, [])
    assert health.check_proxy() is False, (
        "0 running + 0 waiting + a never-answer is HUNG — the current path "
        "must keep firing")
    st = state_mod.read_state("proxy") or {}
    assert st["ok"] is False
    assert "HUNG" in st["reason"]
    assert SLOW_KEY not in st or not st[SLOW_KEY].get("active"), (
        "a relaunch tick is not a slow-under-load episode")
    stops = [i for i, c in enumerate(calls) if c[1:3] == ["proxy", "stop"]]
    starts = [i for i, c in enumerate(calls) if c[1:3] == ["proxy", "start"]]
    assert stops and starts
    assert min(stops) < min(starts)
    for c in calls:
        assert "--restart" not in c


def test_unreadable_metrics_keep_the_hung_path(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """No /metrics signal proves nothing — with zero evidence of work in
    flight, HUNG keeps its current path (guard must not become a mute
    button for a truly dead proxy)."""
    rig = _rig(tmp_hfcc_dir, monkeypatch,
               metrics={"192.0.2.2": None, "192.0.2.3": None})
    assert health.check_proxy() is True   # streak 1
    assert health.check_proxy() is True   # streak 2
    calls = _honest_relaunch(monkeypatch, [])
    assert health.check_proxy() is False
    st = state_mod.read_state("proxy") or {}
    assert "HUNG" in st["reason"]
    assert any(c[1:3] == ["proxy", "stop"] for c in calls)


def test_guard_consulted_only_at_the_threshold(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """One slow tick stays free: no metrics fetch is paid before the
    streak proves the never-answer shape."""
    seen = []

    def fetch(url, timeout=4):
        seen.append(url)
        return {"running": 0, "waiting": 0}
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics={})
    monkeypatch.setattr(throughput, "fetch_node_metrics", fetch)
    assert health.check_proxy() is True   # streak 1
    assert health.check_proxy() is True   # streak 2
    assert seen == [], "no load-signal fetch below the HUNG threshold"
    assert health.check_proxy() is False  # streak 3 -> HUNG (idle signal)
    assert seen, "the HUNG tick must consult the node counters"


# ── (d) episode end: nodes drain while the proxy still never answers ────────

def test_suppressed_episode_ends_when_nodes_drain(
        tmp_hfcc_dir, monkeypatch, _no_real_alerts):
    """Busy for ticks 1-3 (suppressed), drained to 0/0 by tick 4: the
    never-answer is now a proven HUNG and the remedy fires on THAT
    evidence — suppression is load-scoped, never permanent."""
    state = {"busy": True}
    metrics = {}

    def fetch(url, timeout=4):
        for node in ("192.0.2.2", "192.0.2.3"):
            if node in url:
                return ({"running": 1, "waiting": 0} if state["busy"]
                        else {"running": 0, "waiting": 0})
        return None
    rig = _rig(tmp_hfcc_dir, monkeypatch, metrics=metrics)
    monkeypatch.setattr(throughput, "fetch_node_metrics", fetch)
    assert health.check_proxy() is True   # streak 1
    assert health.check_proxy() is True   # streak 2
    assert health.check_proxy() is True   # streak 3 — busy: suppressed
    assert rig["run_cmd"] == []
    state["busy"] = False
    calls = _honest_relaunch(monkeypatch, [])
    assert health.check_proxy() is False, (
        "drained engines + a continued never-answer = HUNG")
    st = state_mod.read_state("proxy") or {}
    assert "HUNG" in st["reason"]
    assert any(c[1:3] == ["proxy", "start"] for c in calls)
