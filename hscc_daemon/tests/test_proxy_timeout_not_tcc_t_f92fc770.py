"""t_f92fc770 — a TimeoutError through :4000 is SLOW, never a TCC verdict.

SEND-BACK r2 (this file's second half): ONE slow tick stays green, but
consecutive timeouts COUNT in the proxy stream state file; at N (default 3,
env HSCC_PROXY_COMPLETION_HUNG_STREAK) the verdict becomes a NAMED `HUNG` —
never TCC — the status row goes non-OK, and the remedy is the verified
stop -> stale-clear -> plain start, never --restart. Any non-timeout answer
resets the streak; the bookkeeping is durable by design (state file, not
memory) and a single slow completion must never fire it.

The third proxy outage of 2026-12-21 (reviewer-measured, 1h40, fixed by hand):
a completion probe through :4000 hit TimeoutError at 18:01:08 UTC, the
classifier named it "proxy lost Local Network permission (TCC)", the TCC path
issued `proxy start --restart` against a RUNNING proxy, the relaunch failed,
sparkrun's state.yaml was left holding a dead PID, and three detached replays
each refused "Proxy is already running" — :4000 stayed down while
`hscc status` read OK.

The law this file pins (card, verbatim):
  (a) TimeoutError from the completion probe -> no restart, no TCC verdict,
      logged as slow with duration;
  (b) errno-65/EHOSTUNREACH with backend-answering signal -> TCC path taken;
  (c) TCC path calls stop BEFORE start and never passes --restart.

Measured the same evening: through :4000, 0.7-16 s is NORMAL after a restart
(direct to nodes 0.3-2.8 s) — a 16 s completion today would mis-trip the
pre-fix classifier.

Same rig discipline as test_proxy_tcc_blackout_t_15be1560.py: TEST-NET-1
hosts only, every live surface (probe, listener, sparkrun record, run_cmd)
stubbed — no argv from these tests may ever reach a real binary.
"""

import email.message
import urllib.error
import urllib.request

import pytest

from hscc_daemon import health
from hscc_daemon import serving
from hscc_daemon import state as state_mod
from hscc_daemon import proxy_log_archive


ERRNO65_LINE = ("ERROR:2026-12-21-18:01:08:litellm: Exception calling "
                "async_service api_base:192.0.2.2:8001 - "
                "OSError: [Errno 65] No route to host")
BENIGN_LINE = ("INFO: Uvicorn running on http://0.0.0.0:4000 "
               "Application startup complete. 200 GET /v1/models")

_UNIT = {"id": "w1", "role": "worker", "keepalive": True,
         "nodes": ["192.0.2.2"], "port": 8001, "recipe": "r"}
_SERVING = {"version": 2, "units": [dict(_UNIT)]}
_HP = "192.0.2.2:8001"
_CATALOGUE_OK = {"ok": True, "models": ["worker-model"], "error": ""}

COMPLETION_500 = {"ok": False, "status": 500, "skipped": False,
                  "error": "HTTP 500"}
COMPLETION_200 = {"ok": True, "status": 200, "skipped": False, "error": ""}
COMPLETION_SKIPPED = {"ok": True, "status": None, "skipped": True,
                      "error": "", "detail": "no model id"}

# Post-fix probe shapes: the probe itself classifies its own failure.
TIMEOUT_SLOW = {"ok": False, "status": None, "skipped": False,
                "error": "TimeoutError: The read operation timed out",
                "kind": "timeout", "errno": None, "elapsed_s": 16.2}
DENIAL_65 = {"ok": False, "status": None, "skipped": False,
             "error": "OSError: [Errno 65] No route to host",
             "kind": "denial", "errno": 65, "elapsed_s": 0.05}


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


def _rig(tmp_hfcc_dir, monkeypatch, *, completion=None, backend=None,
         healthy_units=None, fleet_hp=None, probe=None,
         listener=(4242, "litellm --config /tmp/stub.yaml"),
         tracked=4242, serving_data=_SERVING):
    """check_proxy with every live surface stubbed — the
    test_proxy_tcc_blackout_t_15be1560.py rig, same shape and seams."""
    monkeypatch.setattr(health, "PROXY_TCC_VERIFY_WAIT_S", 0.0,
                        raising=False)
    logs = []
    monkeypatch.setattr(health, "log",
                        lambda msg, level="INFO": logs.append((level, msg)))
    state_dir = tmp_hfcc_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(serving, "KEEPALIVE_NODES", {"192.0.2.2"})
    monkeypatch.setattr(serving, "load_serving", lambda *a, **k: serving_data)
    monkeypatch.setattr(health, "_proxy_listener",
                        lambda: (None, None) if listener is None
                        else listener)
    monkeypatch.setattr(health, "_proxy_tracked_pid",
                        lambda: (None if tracked is None else tracked))
    monkeypatch.setattr(
        health, "_router_drift_probe",
        lambda: {"status": "skip", "warn": False, "detail": "stubbed"})
    monkeypatch.setattr(health, "_proxy_models_probe",
                        lambda url, timeout=5: dict(
                            probe if probe is not None else _CATALOGUE_OK))
    if backend is None:
        backend = {"ok": False, "backends": set(),
                   "error": "stubbed — drift check skipped"}
    monkeypatch.setattr(health, "_proxy_backend_probe",
                        lambda url=None, timeout=5: dict(backend))
    monkeypatch.setattr(health, "_fleet_unit_backends",
                        lambda serving_data=None, probe=None:
                        (set(healthy_units if healthy_units is not None
                             else []),
                         set(fleet_hp if fleet_hp is not None else [])))
    monkeypatch.setattr(health, "_proxy_completion_probe",
                        lambda url=None, model=None, timeout=None:
                        dict(completion if completion is not None
                             else COMPLETION_SKIPPED))
    calls = []
    monkeypatch.setattr(
        health, "run_cmd",
        lambda argv, **kw: calls.append(list(argv)) or
        {"ok": True, "output": "relaunched (stub)"})
    # Hard guard (t_f92fc770 review r1): a rig may never signal a real
    # PID on the operator's host (conftest law: no os.kill against pids
    # here). Every honest-stop leg models liveness itself, so nothing in
    # this file escalates — a future rig default that reaches the
    # escalation must fail HERE, loudly, not SIGTERM a stranger.
    def _no_real_signal(pid, sig):
        raise AssertionError(
            f"test guard: real _proxy_signal called for pid {pid} sig {sig} "
            "— stub liveness like the other rigs do")
    monkeypatch.setattr(health, "_proxy_signal", _no_real_signal)
    # The stubbed pid must not be looked up in the OS: a host that happens to
    # run a real process with that number would reach the guard above.
    monkeypatch.setattr(health, "_proc_alive", lambda pid: False)
    health.reset_proxy_verdict_memory()
    return {"logs": logs, "run_cmd": calls}


def _log_fixture(tmp_hfcc_dir, monkeypatch, line=ERRNO65_LINE):
    """A live litellm.log carrying `line` (fresh mtime = a live condition)."""
    path = tmp_hfcc_dir / "litellm.log"
    path.write_text(BENIGN_LINE + "\n" + line + "\n", encoding="utf-8")
    monkeypatch.setattr(proxy_log_archive, "SRC_OVERRIDE", str(path))
    return str(path)


# ── (FIX 1) the probe classifies its own failure kind ───────────────────────

class TestProbeClassification:
    """The real :func:`_proxy_completion_probe` against a fake urlopen.

    Tonight's misfire happened INSIDE this function's single except-handler:
    every exception collapsed to error text, so a TimeoutError and an
    errno-65 denial arrived at the classifier indistinguishable. These
    tests drive the real code path with injected exceptions.
    """

    def _drive(self, monkeypatch, exc=None, resp=None):
        def fake_urlopen(req, timeout=None):
            if exc is not None:
                raise exc
            return resp
        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        return health._proxy_completion_probe(
            url="http://192.0.2.9:4000/v1/chat/completions",
            model="worker-model", timeout=1)

    def test_timeout_error_is_kind_timeout_not_a_fault_shape(self, monkeypatch):
        out = self._drive(monkeypatch, exc=TimeoutError(
            "The read operation timed out"))
        assert out["ok"] is False
        assert out["status"] is None
        assert out["kind"] == "timeout"
        assert isinstance(out["elapsed_s"], float)
        assert "TimeoutError" in out["error"]

    def test_oserror_errno65_is_kind_denial_with_the_errno(self, monkeypatch):
        out = self._drive(monkeypatch,
                          exc=OSError(65, "No route to host"))
        assert out["ok"] is False
        assert out["status"] is None
        assert out["kind"] == "denial"
        assert out["errno"] == 65

    def test_http_500_is_kind_http(self, monkeypatch):
        err = urllib.error.HTTPError(
            "http://192.0.2.9:4000", 500, "Internal Server Error",
            email.message.Message(), None)
        out = self._drive(monkeypatch, exc=err)
        assert out["status"] == 500
        assert out["kind"] == "http"

    def test_connect_phase_urlerror_wrapping_timeout_is_kind_timeout(
            self, monkeypatch):
        """t_f92fc770 review r1: a CONNECT-phase timeout surfaces as
        ``URLError(reason=TimeoutError)`` — ``.errno`` is None and
        URLError is not a TimeoutError instance — so a stall in connect
        used to mis-grade "transport", leaving tonight's TCC name one
        tick away from a merely slow proxy. The reason is classified too:
        a timeout is a timeout whichever phase raised it."""
        out = self._drive(monkeypatch, exc=urllib.error.URLError(
            TimeoutError("timed out")))
        assert out["ok"] is False
        assert out["kind"] == "timeout"
        assert "URLError" in out["error"]

    def test_plain_urlerror_stays_kind_transport(self, monkeypatch):
        """OPPOSITE CONTROL for the pin above: a URLError whose reason
        is NOT a timeout stays a fault — the timeout pardon may not
        swallow every transport failure."""
        out = self._drive(monkeypatch, exc=urllib.error.URLError(
            ConnectionRefusedError(61, "Connection refused")))
        assert out["ok"] is False
        assert out["kind"] == "transport"

    def test_ok_answer_carries_kind_and_duration(self, monkeypatch):
        class _Resp:
            status = 200

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        out = self._drive(monkeypatch, resp=_Resp())
        assert out["ok"] is True
        assert out["kind"] == "ok"
        assert isinstance(out["elapsed_s"], float)


class TestSlowVerdict:
    """(PIN a) a timeout reads as SLOW: healthy, logged, never a fault."""

    def test_healthy_judgment_says_slow_with_the_duration(self):
        healthy, detail = health._proxy_completion_healthy(
            dict(TIMEOUT_SLOW))
        assert healthy is True
        assert "SLOW" in detail
        assert "16.2s" in detail

    def test_a_slow_completion_is_green_no_cmd_and_never_tcc(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """check_proxy with ONLY a slow completion: the tick closes green,
        NO sparkrun command is issued, and no TCC name touches the row —
        tonight's first domino removed."""
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=TIMEOUT_SLOW)
        assert health.check_proxy() is True
        assert rig["run_cmd"] == [], (
            f"a timeout must not reach any command, got {rig['run_cmd']}")
        st = state_mod.read_state("proxy") or {}
        assert st["ok"] is True
        assert "tcc_blackout" not in st
        assert _no_real_alerts["notifications"] == []
        joined = " ".join(m for _l, m in rig["logs"])
        assert "SLOW" in joined and "16.2s" in joined

    def test_generic_transport_failure_is_still_a_fault(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """OPPOSITE CONTROL for pin (a): a ConnectionResetError (kind
        'transport', nothing answered) is NOT pardoned — only a timeout
        is. Red with no restart-pardon: the repair path still runs."""
        reset = {"ok": False, "status": None, "skipped": False,
                 "error": "ConnectionResetError: [Errno 54] Connection "
                          "reset by peer",
                 "kind": "transport", "errno": 54, "elapsed_s": 0.1}
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=reset)
        monkeypatch.setattr(health, "run_cmd",
                            lambda argv, **kw: {"ok": False,
                                                "output": "stub refused"})
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["completion_ok"] is False

    def test_slow_completion_never_verifies_recovery(self):
        """A SLOW completion inside the TCC recovery window is 'not yet',
        never 'recovered' — the verify loop polls on."""
        calls = {"n": 0}

        def clock():
            calls["n"] += 1
            return 0.0 if calls["n"] < 2 else 999.0

        out = health._proxy_tcc_verify_recovery(
            model="worker-model", wait_s=1.0,
            sleep_fn=lambda s: None, time_fn=clock,
            probe_fn=lambda model=None, timeout=None: dict(TIMEOUT_SLOW))
        assert out["ok"] is False


class TestDenialStillNamesTcc:
    """(PIN b) errno-65 denial + backend-answering signal -> TCC path.

    The denial shape that was ALREADY correct before this fix must stay
    correct after it: the slow-pardon may not widen into a pardon for
    every transport failure.
    """

    def test_errno65_denial_plus_all_200_health_takes_the_tcc_path(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """No log fixture — the probe-shape classifier alone must name it:
        a completion denied on the connection (errno 65) while EVERY
        backend /health answered 200."""
        _rig(tmp_hfcc_dir, monkeypatch,
             completion=DENIAL_65,
             backend={"ok": True, "backends": {_HP}},
             healthy_units={_HP}, fleet_hp={_HP})
        # Honest stop, same model as pin (c): the TCC leg stops first,
        # and liveness is a FAKE here — without this the recorded
        # tracked pid from the rig is probed (and at runtime, signalled)
        # for real via os.kill on the operator's host (review r1
        # blocker).
        monkeypatch.setattr(health, "_proc_alive", lambda pid: False)
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["tcc_blackout"] is True
        assert health.PROXY_TCC_ALARM in st["reason"]
        assert "reachable-but-denied" in st["reason"]
        assert len(_no_real_alerts["notifications"]) == 1


# ── (FIX 2) the TCC action: stop BEFORE start, never --restart ──────────────

class TestTccStopThenStart:
    """(PIN c) tonight's SECOND defect: the TCC verdict fired
    `proxy start --restart` at a RUNNING proxy. The restart failed and
    state.yaml was left holding a dead pid, which made every later plain
    start (the detached replays) refuse 'Proxy is already running' —
    capped 3/3 with :4000 dead the whole time. The TCC path's action is
    the stop-then-start order 1037 introduced for replay: stop, clear,
    plain start."""

    def test_tcc_stops_before_starting_and_never_passes_restart(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        # Tonight's dead-record shape made the stop escalation touch real
        # PID tables — model an HONEST stop: the recorded pid exits when
        # `proxy stop` runs, so nothing escalates.
        stopped = {"v": False}
        monkeypatch.setattr(health, "_proc_alive",
                            lambda pid: not stopped["v"])

        real_run = rig["run_cmd"]

        def run(argv, **kw):
            real_run.append(list(argv))
            if argv[1:3] == ["proxy", "stop"]:
                stopped["v"] = True
            return {"ok": True, "output": "stub"}
        monkeypatch.setattr(health, "run_cmd", run)

        seq = {"n": 0}

        def completion(url=None, model=None, timeout=None):
            seq["n"] += 1
            # call 1 = the health-phase probe that flips the tick;
            # call 2 = the post-relaunch recovery verify — the green only
            # the completion may give.
            return dict(COMPLETION_500 if seq["n"] == 1 else COMPLETION_200)
        monkeypatch.setattr(health, "_proxy_completion_probe", completion)

        assert health.check_proxy() is True
        stops = [i for i, c in enumerate(rig["run_cmd"])
                 if c[1:3] == ["proxy", "stop"]]
        starts = [i for i, c in enumerate(rig["run_cmd"])
                  if c[1:3] == ["proxy", "start"]]
        assert stops, f"TCC path must stop first: {rig['run_cmd']}"
        assert starts, f"TCC path must start after: {rig['run_cmd']}"
        assert min(stops) < min(starts), (
            f"the stop must PRECEDE the start, got {rig['run_cmd']}")
        for c in rig["run_cmd"]:
            assert "--restart" not in c, (
                f"the TCC path may never pass --restart: {c}")
        joined = " ".join(m for _l, m in rig["logs"])
        assert "grant-keeping" in joined
        st = state_mod.read_state("proxy") or {}
        assert "verified by a real completion" in st["message"]

    def test_control_generic_red_tick_may_still_plain_start(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """OPPOSITE CONTROL: a non-TCC failing completion with the port
        still up does NOT take the stop-first path — the TCC-specific stop
        may not leak into the generic repair, which owns its own
        cooldown/plain-start law."""
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            return {"ok": False, "output": "stub refused"}
        monkeypatch.setattr(health, "run_cmd", run)
        assert health.check_proxy() is False
        for c in calls:
            assert c[1:3] != ["proxy", "stop"], (
                f"the TCC stop-first leg leaked into a generic tick: {c}")
        st = state_mod.read_state("proxy") or {}
        assert "tcc_blackout" not in st


# ── SEND-BACK r2: consecutive timeouts are COUNTED, and at N they are HUNG ──
#
# Reviewer law (PR comment, pin list d-g): a timeout stays green for the
# tick, BUT consecutive timeouts count in the proxy stream STATE FILE (not
# memory — daemon restarts must not reset it); at N consecutive (default 3,
# env-tunable) the verdict becomes a NAMED `HUNG` (never TCC): unhealthy,
# status row non-OK, remedy = the same verified stop -> stale-clear ->
# plain start, never --restart. Any non-timeout answer resets the streak.
# Measured normal 0.7-16 s through :4000 — a single slow completion must
# never fire it (that is pins (d)/(f)'s green half).

import importlib  # noqa: E402  (pin (g) reloads the state module)


def _honest_relaunch(health_mod, monkeypatch, calls):
    """Model the honest stop used by the pin-(c) rig: the recorded pid
    exits when `proxy stop` runs, so nothing escalates and no real PID is
    ever signalled (the file-wide `_proxy_signal` guard stays armed)."""
    stopped = {"v": False}
    monkeypatch.setattr(health_mod, "_proc_alive",
                        lambda pid: not stopped["v"])

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[1:3] == ["proxy", "stop"]:
            stopped["v"] = True
        return {"ok": True, "output": "stub"}
    monkeypatch.setattr(health_mod, "run_cmd", run)
    return calls


class TestTimeoutStreak:
    """(PINS d-g) the durable timeout streak + the NAMED HUNG verdict."""

    STREAK = "completion_timeout_streak"

    def test_two_timeouts_stay_green_and_count_streak_two(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """(PIN d) two slow ticks: both green, no command — but the state
        file already says 2. This is the 'must not fire on one slow
        completion' half of the law, plus the counting half."""
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=TIMEOUT_SLOW)
        assert health.check_proxy() is True
        st = state_mod.read_state("proxy") or {}
        assert st.get(self.STREAK) == 1, (
            f"first timeout must be counted durably, got row {st}")
        assert rig["run_cmd"] == []
        assert health.check_proxy() is True
        st = state_mod.read_state("proxy") or {}
        assert st.get(self.STREAK) == 2
        assert rig["run_cmd"] == []
        assert st["ok"] is True

    def test_third_timeout_names_hung_stops_before_starts_and_never_restarts(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """(PIN e) the 3rd consecutive timeout: NAMED HUNG, non-OK row,
        the verified stop -> stale-clear -> plain start remedy, and NO TCC
        wording anywhere — a never-answer is its own named condition."""
        _log_fixture(tmp_hfcc_dir, monkeypatch, line=BENIGN_LINE)
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=TIMEOUT_SLOW)
        assert health.check_proxy() is True   # streak 1
        assert health.check_proxy() is True   # streak 2
        calls = _honest_relaunch(health, monkeypatch, [])
        assert health.check_proxy() is False, (
            "the 3rd consecutive timeout must go non-OK")
        st = state_mod.read_state("proxy") or {}
        assert st["ok"] is False
        assert st.get(self.STREAK) == 3
        assert "HUNG" in st["reason"], (
            f"the verdict must be NAMED: {st['reason']}")
        assert health.PROXY_TCC_ALARM not in st["reason"]
        assert "tcc_blackout" not in st
        stops = [i for i, c in enumerate(calls) if c[1:3] == ["proxy", "stop"]]
        starts = [i for i, c in enumerate(calls) if c[1:3] == ["proxy", "start"]]
        assert stops and starts, f"HUNG remedy is stop-then-start: {calls}"
        assert min(stops) < min(starts), (
            f"the stop must PRECEDE the start, got {calls}")
        for c in calls:
            assert "--restart" not in c, (
                f"the HUNG remedy may never pass --restart: {c}")
        joined = " ".join(m for _l, m in rig["logs"])
        assert "HUNG" in joined
        assert health.PROXY_TCC_ALARM not in joined

    def test_a_200_between_timeouts_resets_the_streak(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """(PIN f) timeout, 200, timeout: the answer resets the count —
        the third tick is streak 1 and green, not HUNG."""
        seq = {"n": 0}

        def completion(url=None, model=None, timeout=None):
            seq["n"] += 1
            return dict(COMPLETION_200 if seq["n"] == 2 else TIMEOUT_SLOW)
        rig = _rig(tmp_hfcc_dir, monkeypatch)
        monkeypatch.setattr(health, "_proxy_completion_probe", completion)
        assert health.check_proxy() is True
        assert (state_mod.read_state("proxy") or {}).get(self.STREAK) == 1
        assert health.check_proxy() is True
        st = state_mod.read_state("proxy") or {}
        assert not st.get(self.STREAK), (
            f"a non-timeout answer must reset the streak, got {st}")
        assert health.check_proxy() is True
        st = state_mod.read_state("proxy") or {}
        assert st.get(self.STREAK) == 1
        assert rig["run_cmd"] == []

    def test_streak_survives_a_state_module_reload(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """(PIN g) the bookkeeping is the STATE FILE, not memory: reload
        the state module between ticks 2 and 3 (a daemon-restart proxy)
        and the 3rd timeout still sees 2 and still fires HUNG."""
        _rig(tmp_hfcc_dir, monkeypatch, completion=TIMEOUT_SLOW)
        assert health.check_proxy() is True   # streak 1
        assert health.check_proxy() is True   # streak 2
        state_dir = tmp_hfcc_dir / "state"
        importlib.reload(state_mod)
        monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
        assert (state_mod.read_state("proxy") or {}).get(self.STREAK) == 2, (
            "the streak must live in the state file, not the module")
        calls = _honest_relaunch(health, monkeypatch, [])
        assert health.check_proxy() is False, (
            "the 3rd timeout after a state-module reload must still count 3")
        st = state_mod.read_state("proxy") or {}
        assert st.get(self.STREAK) == 3
        assert "HUNG" in st["reason"]

    def test_hung_threshold_is_tunable(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """The N is env-tunable — HSCC_PROXY_COMPLETION_HUNG_STREAK at 2
        must fire HUNG on the 2nd timeout, not the 3rd."""
        monkeypatch.setattr(health, "PROXY_COMPLETION_HUNG_STREAK", 2)
        _rig(tmp_hfcc_dir, monkeypatch, completion=TIMEOUT_SLOW)
        assert health.check_proxy() is True   # streak 1 < 2, green
        assert health.check_proxy() is False  # streak 2 >= 2, HUNG
        st = state_mod.read_state("proxy") or {}
        assert "HUNG" in st["reason"]
