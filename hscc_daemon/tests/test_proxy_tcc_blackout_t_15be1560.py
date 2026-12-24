"""t_15be1560 — TCC proxy blackout: detected, NAMED, grant-keeping relaunch.

The class (4 sightings: this morning's outage, 11-10, 11-18, the
post-2.21.0 bootstrap one): macOS "Local Network" TCC revocation leaves a
LIVE proxy on :4000 that macOS will not let dial the LAN. litellm.log fills
with `OSError: [Errno 65] No route to host`, every chat 500s, and the
health surfaces stay green or generically red — which is exactly why the
class survived three outages unnamed.

The GATE this file pins (card, verbatim):
  * Errno-65 log fixture            -> NAMED alarm
  * Connection-error + 200-health   -> the same alarm
  * healthy completion              -> green
  * models-200 but completion fails -> NOT green
  * relaunch picks the grant-keeping path (daemon's own LaunchAgent
    context; the foreign-provenance detached replay is bypassed), verified
    by a real completion, never by port-up or rc-0.

All hosts are TEST-NET-1 (RFC 5737). No test here reads the operator's
litellm.log — the conftest hermetic floor points proxy_log_archive's
SRC_OVERRIDE at an absent path; log-fixture tests redirect it into their
own tmp dir explicitly.
"""

import os
import time

import pytest

from hscc_daemon import health
from hscc_daemon import serving
from hscc_daemon import state as state_mod
from hscc_daemon import proxy_log_archive


ERRNO65_LINE = ("ERROR:2026-12-16-01:37:11:litellm: Exception calling "
                "async_service api_base:192.0.2.2:8001 - "
                "OSError: [Errno 65] No route to host")
NOROUTE_LINE = ("WARNING litellm_router: 192.0.2.3:8001 health check "
                "failed: No route to host")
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


@pytest.fixture(autouse=True)
def _no_real_alerts(monkeypatch):
    """No osascript, no events.jsonl into the operator's home — ever.

    The named TCC alert is a REAL macOS notification by design; a test that
    forgot this seam would page the operator's desktop every run (the
    proxy-seam skill names this exact trap for failed repairs).
    """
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
    """check_proxy with EVERY live surface stubbed (the TestCheckProxy
    pattern from test_health.py: catalogue probe, /v1/model/info + /health
    sweep, the through-proxy completion, the port listener, sparkrun's
    record, the router-drift probe, and run_cmd — all fakes).

    The TCC post-relaunch verify window is ZERO'd for every test in this
    file (the production default is a 120 s real-time envelope — a test
    that reaches a relaunch must not sit in it). That is sound exactly
    because the window is read at CALL time from the module constant; the
    `test_verify_recovery_deadline_is_bounded` case proves the loop
    terminates AT the deadline rather than because it was zeroed."""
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
    health.reset_proxy_verdict_memory()
    return {"logs": logs, "run_cmd": calls}


def _log_fixture(tmp_hfcc_dir, monkeypatch, line=ERRNO65_LINE,
                 age_s=0.0):
    """A live litellm.log carrying `line`, mtime nudged `age_s` old."""
    path = tmp_hfcc_dir / "litellm.log"
    path.write_text(BENIGN_LINE + "\n" + line + "\n", encoding="utf-8")
    if age_s:
        past = time.time() - age_s
        os.utime(path, (past, past))
    monkeypatch.setattr(proxy_log_archive, "SRC_OVERRIDE", str(path))
    return str(path)


# ── classifier units ────────────────────────────────────────────────────────

class TestScan:
    def test_scan_finds_each_card_signature(self):
        assert health._proxy_tcc_log_scan(ERRNO65_LINE) == "[Errno 65]"
        assert health._proxy_tcc_log_scan(NOROUTE_LINE) == "No route to host"

    def test_scan_is_silent_on_benign_log(self):
        assert health._proxy_tcc_log_scan(BENIGN_LINE) == ""
        assert health._proxy_tcc_log_scan(None) == ""


class TestVerdict:
    def test_probe_shape_requires_backends_true_not_unknown(self):
        """'Never asked' is NOT 'every backend 200' — the tri-state gate."""
        ok, _ = health._proxy_tcc_verdict(True, None, "")
        assert ok is False
        ok, detail = health._proxy_tcc_verdict(True, True, "")
        assert ok is True
        assert health.PROXY_TCC_ALARM in detail

    def test_probe_shape_needs_the_completion_failure_too(self):
        ok, _ = health._proxy_tcc_verdict(False, True, "")
        assert ok is False

    def test_log_sig_alone_decides(self):
        ok, detail = health._proxy_tcc_verdict(False, False, "[Errno 65]")
        assert ok is True
        assert health.PROXY_TCC_ALARM in detail


class TestDetectWindow:
    def test_fresh_sig_counts_stale_sig_does_not(self):
        ok, _ = health._proxy_tcc_detect(
            False, None, window_s=600,
            tail_fn=lambda: (ERRNO65_LINE, 5.0, "x"))
        assert ok is True
        ok, _ = health._proxy_tcc_detect(
            False, None, window_s=600,
            tail_fn=lambda: (ERRNO65_LINE, 700.0, "x"))
        assert ok is False

    def test_undateable_sig_is_not_live(self):
        ok, _ = health._proxy_tcc_detect(
            False, None, window_s=600,
            tail_fn=lambda: (ERRNO65_LINE, None, "x"))
        assert ok is False

    def test_log_tail_reads_the_override_fixture_and_bounds_the_tail(
            self, tmp_hfcc_dir, monkeypatch):
        path = tmp_hfcc_dir / "litellm.log"
        path.write_text(("x" * 5000 + "\n").join([BENIGN_LINE, ERRNO65_LINE]),
                        encoding="utf-8")
        monkeypatch.setattr(proxy_log_archive, "SRC_OVERRIDE", str(path))
        tail, age, got = health._proxy_tcc_log_tail()
        assert got == str(path)
        assert tail.endswith(ERRNO65_LINE)
        assert age is not None and age < 60
        # Bounded: a 45-byte tail cannot reach the first line, and the
        # signature still lands — the read is a TAIL, not the whole log.
        small, _age, _p = health._proxy_tcc_log_tail(max_bytes=45)
        assert BENIGN_LINE not in small
        assert health.PROXY_TCC_LOG_SIGNATURES[0] in small

    def test_missing_log_is_no_evidence_not_health(self, tmp_hfcc_dir,
                                                   monkeypatch):
        monkeypatch.setattr(proxy_log_archive, "SRC_OVERRIDE",
                            str(tmp_hfcc_dir / "absent.log"))
        tail, age, _p = health._proxy_tcc_log_tail()
        assert tail == "" and age is None


# ── the named alarm through check_proxy ─────────────────────────────────────

class TestNamedAlarm:
    def test_errno65_log_fixture_raises_named_alarm(self, tmp_hfcc_dir,
                                                    monkeypatch,
                                                    _no_real_alerts):
        """GATE HALF 1. The log route ALONE decides: the /health sweep never
        ran (backend probe stubbed to 'could not ask'), so without the log
        signature this tick could only be a generic red — tonight's shape
        before this fix. The alarm must name the condition anyway."""
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        rig = _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["tcc_blackout"] is True
        assert health.PROXY_TCC_ALARM in st["reason"]
        assert health.PROXY_TCC_ALARM in st["tcc_detail"]
        titles = [t for t, _m in _no_real_alerts["notifications"]]
        assert any(health.PROXY_TCC_ALARM in t for t in titles), titles
        msg = _no_real_alerts["notifications"][0][1]
        assert "Local Network" in msg and "foreign" in msg
        names = [n for n, _p, _kw in _no_real_alerts["events"]]
        assert "proxy.tcc.blackout" in names
        assert st["tcc_alerted_at"]

    def test_connection_error_plus_all_200_health_raises_same_alarm(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """GATE HALF 2 — the reachable-but-denied shape: a completion 500s
        while EVERY backend /health answers 200 (healthy set covers the
        fleet set, the live router carries them — no drift)."""
        # NO log fixture: the probe shape alone must decide.
        _rig(tmp_hfcc_dir, monkeypatch,
             completion=COMPLETION_500,
             backend={"ok": True, "backends": {_HP}},
             healthy_units={_HP}, fleet_hp={_HP})
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["tcc_blackout"] is True
        assert health.PROXY_TCC_ALARM in st["reason"]
        assert "reachable-but-denied" in st["reason"]
        assert len(_no_real_alerts["notifications"]) == 1

    def test_alarm_fires_on_detection_not_at_the_streak(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """The stall alarm needs PROXY_RELAUNCH_MAX_CONSECUTIVE attempts;
        the NAMED alarm must not — that gating is how 3 outages passed
        unnamed. One tick, zero prior streak, notification out."""
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        health.check_proxy()
        assert len(_no_real_alerts["notifications"]) == 1

    def test_throttle_carries_the_stamp_forward(self, tmp_hfcc_dir,
                                                monkeypatch,
                                                _no_real_alerts):
        """Two consecutive TCC ticks: ONE notification, the throttle stamp
        survives the second write (the stall-alert carry rule, reused)."""
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        health.check_proxy()
        assert len(_no_real_alerts["notifications"]) == 1
        health.check_proxy()
        assert len(_no_real_alerts["notifications"]) == 1
        st = state_mod.read_state("proxy") or {}
        assert st["tcc_alerted_at"]

    def test_intentional_autodown_window_raises_no_notification(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """Down by design is not the operator's alarm channel — same
        discipline as the stall alert. The row still NAMES the condition."""
        monkeypatch.setattr(health, "_intentional_window", lambda: True)
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        health.check_proxy()
        assert _no_real_alerts["notifications"] == []
        st = state_mod.read_state("proxy") or {}
        assert st["tcc_blackout"] is True


# ── the green/red pair (card 4c re-pinned, plus the anti-naming control) ────

class TestGreenRed:
    def test_healthy_completion_is_green_and_clears_a_prior_blackout(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        state_mod.write_state("proxy", {"tcc_blackout": True,
                                        "last_check": "stale"})
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_200,
             backend={"ok": True, "backends": {_HP}},
             healthy_units={_HP}, fleet_hp={_HP})
        assert health.check_proxy() is True
        st = state_mod.read_state("proxy") or {}
        assert st["ok"] is True
        assert "tcc_blackout" not in st
        assert _no_real_alerts["notifications"] == []

    def test_models_200_completion_500_is_never_green(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """Card 4c (t_f0b8051b law, re-pinned): the catalogue answered, the
        completion died — the tick is red on the COMPLETION alone."""
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500,
             backend={"ok": True, "backends": {_HP}},
             healthy_units={_HP}, fleet_hp={_HP})
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["completion_ok"] is False

    def test_generic_red_without_a_tcc_shape_stays_unnamed(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """OPPOSITE CONTROL — the same failing completion, but with NO
        evidence for the TCC shape: no log signature, and the /health
        sweep never completed (backend probe 'could not ask' → tri-state
        None, not True). This tick must go red WITHOUT the TCC name.
        Without this pin the classifier could pass by naming TCC on every
        unhealthy tick."""
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500)
        # The repair must FAIL, or a successful repair closes the tick ok
        # and the row never shows the fault we are pinning the name on.
        monkeypatch.setattr(health, "run_cmd",
                            lambda argv, **kw: {"ok": False,
                                                "output": "stub refused"})
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert st["completion_ok"] is False
        assert "tcc_blackout" not in st
        assert "proxy.tcc.blackout" not in [
            n for n, _p, _kw in _no_real_alerts["events"]]


# ── the grant-keeping relaunch (card 3b) ────────────────────────────────────

class TestGrantKeepingRelaunch:
    def test_tcc_bypasses_foreign_replay_and_stops_before_starting(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """Dead port + a recorded foreign argv + the Errno-65 log: the
        detached replay is BYPASSED (its provenance is an interactive
        shell — a foreign relaunch re-loses the grant, the TCC-blind
        orphan class). The daemon's own path runs, and since t_f92fc770
        it is STOP-then-plain-START — `--restart` at a running proxy is
        what left the corpse pid in state.yaml (outage #3). The message
        only claims recovery on a REAL completion."""
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        rig = _rig(tmp_hfcc_dir, monkeypatch,
                   completion=COMPLETION_500,
                   listener=None, tracked=None)
        monkeypatch.setattr(health, "_proxy_recorded_argv",
                            lambda: ["sparkrun", "proxy", "start",
                                     "--hosts", "192.0.2.2"])
        replayed = []
        monkeypatch.setattr(health, "_proxy_replay_and_verify",
                            lambda *a, **k: replayed.append(a))
        seq = {"n": 0}

        def completion(url=None, model=None, timeout=None):
            # A DEAD-liveness tick never reaches the health-phase
            # completion probe (liveness flips the verdict first), so the
            # FIRST call here is the post-relaunch VERIFY — and it is the
            # only evidence that may close the tick green.
            seq["n"] += 1
            return dict(COMPLETION_200)
        monkeypatch.setattr(health, "_proxy_completion_probe", completion)
        assert health.check_proxy() is True  # verified repair closes the tick
        assert seq["n"] == 1, (
            "the relaunch must re-ask for a completion — a green tick on "
            "port-up alone is exactly the card's prohibition")
        assert replayed == [], "TCC tick must NOT replay a foreign argv"
        starts = [c for c in rig["run_cmd"] if c[1:3] == ["proxy", "start"]]
        assert starts, f"expected a daemon-owned proxy start, got {rig['run_cmd']}"
        for c in rig["run_cmd"]:
            assert "--restart" not in c, (
                f"the TCC path may never pass --restart (t_f92fc770): {c}")
        joined = " ".join(m for _l, m in rig["logs"])
        assert "NOT replaying" not in joined  # replay branch silently skipped
        assert "grant-keeping" in joined
        st = state_mod.read_state("proxy") or {}
        assert "verified by a real completion" in st["message"]

    def test_rc0_and_port_up_are_not_recovery_completion_decides(
            self, tmp_hfcc_dir, monkeypatch, _no_real_alerts):
        """A relaunch whose command exits 0 but whose verification
        completion still 500s is NOT declared recovered — rc-0 over a
        still-denied process is precisely tonight's failed shape."""
        _log_fixture(tmp_hfcc_dir, monkeypatch)
        _rig(tmp_hfcc_dir, monkeypatch, completion=COMPLETION_500,
             listener=None, tracked=None)
        monkeypatch.setattr(health, "_proxy_recorded_argv",
                            lambda: ["sparkrun", "proxy", "start"])
        assert health.check_proxy() is False
        st = state_mod.read_state("proxy") or {}
        assert "recovery NOT declared" in st["message"]
        assert st["tcc_blackout"] is True
        # The relaunch_error names the condition end-to-end — an operator
        # grepping the repair failure (the ERROR line check_proxy logs)
        # sees WHY, not a bare rc.
        assert health.PROXY_TCC_ALARM in st["relaunch_error"]
        assert st["relaunch_failed"] is True

    def test_verify_recovery_skipped_probe_is_never_green(self):
        """'Could not ask' is not 'answered' — a skipped completion probe
        inside the recovery verification can never declare recovery,
        even though _proxy_completion_healthy reports it as a pass-shape."""
        out = health._proxy_tcc_verify_recovery(
            model="worker-model", wait_s=0.0,
            sleep_fn=lambda s: None,
            time_fn=lambda: 0.0,
            probe_fn=lambda model=None, timeout=None:
            dict(COMPLETION_SKIPPED))
        assert out["ok"] is False

    def test_verify_recovery_deadline_is_bounded(self):
        """A never-green completion must terminate AT the deadline, not
        loop: one clock value keeps returning 0.0 — the deadline is
        0.0 + wait_s and any call at deadline closes the loop."""
        calls = []

        def clock():
            calls.append(1)
            return 0.0 if len(calls) < 2 else 999.0

        out = health._proxy_tcc_verify_recovery(
            model="m", wait_s=1.0,
            sleep_fn=lambda s: None, time_fn=clock,
            probe_fn=lambda model=None, timeout=None: dict(COMPLETION_500))
        assert out["ok"] is False
        assert len(calls) <= 4  # bounded — no unbounded spin


# ── the verify row (card 5, W4 doctrine) ────────────────────────────────────

class TestVerifyRow:
    def test_fail_names_the_condition(self):
        from hscc_daemon.verify import check_proxy_tcc
        row = check_proxy_tcc(state_read_fn=lambda name: {
            "last_check": "2026-12-16T01:37:11",
            "tcc_blackout": True, "tcc_detail": "litellm.log carries it"})
        assert row["ok"] is False
        assert health.PROXY_TCC_ALARM in row["detail"]
        assert "Local Network" in row["next_step"]

    def test_green_and_unverified_states(self):
        from hscc_daemon.verify import check_proxy_tcc
        # A row where the completion probe RAN and recorded no blackout is
        # positive evidence of none — green.
        green = check_proxy_tcc(state_read_fn=lambda name: {
            "last_check": "2026-12-16T02:00:00",
            "completion": "completion through :4000 answered HTTP 200"})
        assert green["ok"] is True
        # A row predating the classifier (no tcc_blackout, no completion)
        # is no evidence either way — UNVERIFIED, never a silent pass.
        predates = check_proxy_tcc(state_read_fn=lambda name: {
            "last_check": "2026-11-01T00:00:00"})
        assert predates["ok"] is None
        absent = check_proxy_tcc(state_read_fn=lambda name: None)
        assert absent["ok"] is None
        boom = check_proxy_tcc(
            state_read_fn=lambda name: (_ for _ in ()).throw(OSError("io")))
        assert boom["ok"] is None

    def test_row_is_registered_in_run_all(self):
        import inspect
        from hscc_daemon.verify import run_all
        src = inspect.getsource(run_all)
        assert "check_proxy_tcc" in src
