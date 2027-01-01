"""t_3b31491c — a refused kickstart must not consume the 6 h rate window.

LAW (card t_3b31491c item 2, against the 2.24.0 shape):
  * the restart attempt still CLAIMS the window first (claim-before-action:
    a crash anywhere mid-sequence counts against the window — the
    loop-forever class stays closed);
  * but when the drain concludes as a REFUSAL (workers still running /
    boards UNKNOWN), the claim is RETIRED at the end: the durable record
    says ``last_refused_at``, NOT ``last_restart_at``;
  * a new attempt is allowed once ``refused_retry_s`` (default 1800,
    floor 300) has passed since the refusal — the guard is blind for at
    most 30 min, not 6 h, while the gateway keeps growing;
  * ``last_restart_at`` therefore means a REAL restart only.

Plus the config-provenance reader the ``hscc gateway-leak status`` command
sits on, and the no-restart-needed proof: a tick re-reads the file each
tick (no cache), so a CLI ``set`` lands on the very next tick.
"""

import json

import pytest

from hscc_daemon import gateway_leak as gl


def _cfg(**over):
    cfg = dict(gl.CONFIG_DEFAULTS)
    cfg.update(over)
    return cfg


class Recorder:
    def __init__(self, running_seq=None):
        self.calls = []
        self._running = list(running_seq or [0])

    def hold(self, reason):
        self.calls.append("hold")
        return {"alpha-board": ["t_1"]}

    def running(self):
        self.calls.append("running")
        return self._running.pop(0) if len(self._running) > 1 else \
            self._running[0]

    def release(self, held):
        self.calls.append("release")
        return []

    def kickstart(self):
        self.calls.append("kickstart")
        return {"success": True, "cmd": ["fake", "kickstart"]}

    def green(self):
        return True

    def sleep(self, s):
        self.calls.append(f"sleep:{s}")


def _restart(tmp_path, rec, now=1000.0, ceiling=False, cfg=None, save_fn=None,
              **over):
    r = over.pop("r", None) or Recorder(**over)
    saved = []
    path = str(tmp_path / "state.json") if tmp_path else None

    def _save(record, p=None):
        if save_fn:
            save_fn(record, p)   # may raise to arm a save failure
        saved.append(dict(record))

    out = gl.run_restart(
        cfg or _cfg(), rec, "threads 4489 > 1500", now=now, ceiling=ceiling,
        hold_fn=r.hold, running_fn=r.running, release_fn=r.release,
        kickstart_fn=r.kickstart, gateway_ok_fn=r.green, sleep_fn=r.sleep,
        emit_fn=lambda *a, **k: None, save_fn=_save, record_path=path)
    return out, r, saved


# ------------------------------------------------------------- the new knob

def test_refused_retry_default_and_floor_are_the_spec(tmp_path):
    assert gl.CONFIG_DEFAULTS["refused_retry_s"] == 1800.0
    assert gl._KNOB_FLOOR["refused_retry_s"] == 300.0
    # a sub-floor hand value falls back to the default (module law);
    # the CLI is the surface that REFUSES instead (test_gateway_leak_cli).
    f = tmp_path / "gl.json"
    f.write_text(json.dumps({"refused_retry_s": 10}))
    assert gl.load_config(path=str(f))["refused_retry_s"] == 1800.0


def test_refused_retry_legal_override_survives(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text(json.dumps({"refused_retry_s": 600}))
    assert gl.load_config(path=str(f))["refused_retry_s"] == 600


# ------------------------------------------- the refusal releases the claim

def test_refusal_retires_the_claim_and_stamps_last_refused(tmp_path):
    # saved[0] is the CLAIM (claim-first stays: it is what a crash mid-
    # drain leaves behind); saved[-1] is the refusal transition: the
    # claim key is GONE, last_refused_at took its place.
    out, r, saved = _restart(tmp_path, {}, running_seq=[3],
                             cfg=_cfg(planned_drain_s=30.0,
                                      drain_poll_s=10.0))
    assert out["action"] == "kickstart-refused"
    assert saved[0]["last_restart_at"] == 1000.0          # claim, before acting
    assert "last_restart_at" not in saved[-1], (
        "a refusal left a restart claim on record — 6 h of blindness")
    assert saved[-1]["last_refused_at"] == 1000.0
    assert saved[-1]["last_refused_kind"] == "workers-still-running"


def test_refusal_of_unknown_drain_stamps_workers_unknown(tmp_path):
    out, r, saved = _restart(tmp_path, {}, running_seq=[None],
                             cfg=_cfg(planned_drain_s=30.0,
                                      drain_poll_s=10.0))
    assert out["action"] == "kickstart-refused"
    assert saved[-1]["last_refused_kind"] == "workers-unknown"
    assert "last_restart_at" not in saved[-1]


def test_retry_window_gates_the_next_attempt(tmp_path):
    # 600 s after a refusal (default refused_retry_s = 1800): RATE-LIMITED,
    # with the remaining wait named.
    out, r, saved = _restart(tmp_path, {"last_refused_at": 400.0}, now=1000.0)
    assert out["action"] == "rate-limited"
    assert out["seconds_until_next"] == 1200.0
    assert not saved                     # nothing ran, nothing was claimed


def test_retry_window_expiry_attempts_again_within_the_restart_window(tmp_path):
    # THE POINT of the card: 1800 s after a refusal the guard re-attempts
    # even though no restart has happened in this 6 h window — and the
    # attempt gets all the way to the kickstart.
    out, r, saved = _restart(tmp_path, {"last_refused_at": 1000.0 - 1800.0},
                             now=1000.0)
    assert out["action"] == "confirmed-restart"
    assert "kickstart" in r.calls


def test_success_claims_the_window_and_refused_gate_is_independent(tmp_path):
    # last_restart_at keeps its 6 h job even when an older refusal sits
    # beside it (that gate has expired anyway at 1800 s).
    out, r, saved = _restart(tmp_path, {"last_refused_at": 1000.0 - 5000.0,
                                    "last_restart_at": 990.0}, now=1000.0)
    assert out["action"] == "rate-limited"


def test_claim_without_refusal_blocks_the_full_window(tmp_path):
    # Crash between claim and restart: the disk carries ONLY the claim
    # (last_restart_at), no refusal record. That blocks for the full
    # rate window — claim-first for the crash-in-the-middle stays.
    out, r, saved = _restart(tmp_path, {"last_restart_at": 1000.0 - 60.0},
                             now=1000.0)
    assert out["action"] == "rate-limited"
    assert out["seconds_until_next"] == pytest.approx(21600.0 - 60.0)


def test_garbage_timestamps_fail_open_like_the_restart_gate(tmp_path):
    # A garbage last_refused_at must not wedge the guard (same posture the
    # last_restart_at gate has: a broken value reads as "never").
    out, r, saved = _restart(tmp_path, {"last_refused_at": "yesterday"},
                             now=1000.0)
    assert out["action"] == "confirmed-restart"


def test_failed_refusal_save_keeps_the_claim_and_never_raises(tmp_path):
    # The 2nd save (the refusal transition) is the only thing that
    # retires the claim. If it fails, the claim stays — the conservative
    # direction: the OLD 6 h blindness rather than an un-persisted retry
    # that could double-restart.
    def _boom(record, path=None):
        if "last_refused_at" in record:
            raise OSError("disk gone")
    out, r, saved = _restart(tmp_path, {}, running_seq=[3], save_fn=_boom,
                             cfg=_cfg(planned_drain_s=30.0,
                                      drain_poll_s=10.0))
    assert out["action"] == "kickstart-refused"      # never raises
    assert "kickstart" not in r.calls


# --------------------------------- refusal + the DEFAULT gate releases all

class _FakeProc:
    def __init__(self):
        self.returncode = 0
        self.stdout = ""


class _BoardCli:
    """Fake hermes CLI: one READY card; block -> blocked, unblock -> ready."""

    def __init__(self, cards):
        self.cards = {b: dict(v) for b, v in cards.items()}
        self.reasons = {}
        self.calls = []

    def __call__(self, argv, env=None):
        self.calls.append(list(argv))
        board, verb = argv[1], argv[2]
        r = _FakeProc()
        if verb == "list":
            r.stdout = json.dumps([{"id": i, "status": s} for i, s in
                                   self.cards.get(board, {}).items()])
        elif verb == "show":
            cid = argv[3]
            evs = []
            if cid in self.reasons:
                evs = [{"kind": "blocked", "run_id": None,
                        "payload": {"kind": "dependency",
                                    "reason": self.reasons[cid]}}]
            r.stdout = json.dumps({"task": {"id": cid}, "events": evs})
        elif verb == "unblock":
            self.cards[board][argv[3]] = "ready"
        elif verb == "block":
            self.cards[board][argv[5]] = "blocked"
            self.reasons[argv[5]] = argv[6]
        return r


def test_refusal_with_default_gate_releases_every_held_card(
        tmp_path, monkeypatch):
    """Card item 3: each attempt holds the READY cards for up to
    planned_drain_s — and a REFUSAL must give every one of them back.
    Whole-sequence through the DEFAULT gate: the card really goes
    blocked, the drain times out, the kickstart is refused, and the
    card ends READY again with the holds trail cleared."""
    from hscc_daemon import kanban_pause as kp
    monkeypatch.setattr(gl, "_enum_boards_ok",
                        lambda: (True, ["alpha-board"]))
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    path = str(tmp_path / "gateway-leak-state.json")
    cli = _BoardCli({"alpha-board": {"t_1": "ready", "t_2": "ready"}})
    monkeypatch.setattr(kp, "_run_hermes", cli)

    def _running():
        # never drains: 2 workers stay RUNNING past the whole grace
        return 2

    out = gl.run_restart(
        _cfg(planned_drain_s=30.0, drain_poll_s=10.0), {},
        "threads 4489 > 1500", now=1.0, ceiling=False,
        running_fn=_running, kickstart_fn=lambda: {"success": True},
        gateway_ok_fn=lambda: True, sleep_fn=lambda s: None,
        emit_fn=lambda *a, **k: None, record_path=path)
    assert out["action"] == "kickstart-refused"
    assert out["held"] == {"alpha-board": ["t_1", "t_2"]}
    # the blocks really happened (the drain held them for the window)
    blocks = [c for c in cli.calls if c[2] == "block"]
    assert sorted(c[5] for c in blocks) == ["t_1", "t_2"]
    # EVERY held card is back to ready — none may survive the refusal
    assert cli.cards["alpha-board"] == {"t_1": "ready", "t_2": "ready"}
    unblocks = [c for c in cli.calls if c[2] == "unblock"]
    assert sorted(c[3] for c in unblocks) == ["t_1", "t_2"]
    doc = gl._load_record(path)
    assert gl.HOLDS_KEY not in doc, "holds trail must clear on a clean release"
    # and the durable record carries the REFUSAL, not a restart claim
    assert "last_restart_at" not in doc
    assert doc["last_refused_at"] == 1.0
    assert doc["last_refused_kind"] == "workers-still-running"


# ------------------------------------------------- config source tracking

def test_config_with_sources_absent_file_is_all_default(tmp_path):
    cfg, src = gl.load_config_with_sources(path=str(tmp_path / "gone.json"))
    assert cfg == dict(gl.CONFIG_DEFAULTS)
    assert set(src) == set(gl.CONFIG_DEFAULTS)
    assert all(v == "default" for v in src.values())


def test_config_with_sources_labels_file_and_invalid(tmp_path):
    f = tmp_path / "gl.json"
    f.write_text(json.dumps({"threads_threshold": 999,
                             "footprint_gb_threshold": 0.2,   # under floor
                             "enabled": False}))
    cfg, src = gl.load_config_with_sources(path=str(f))
    assert cfg["threads_threshold"] == 999 and src["threads_threshold"] == "file"
    # an invalid file value resolves to the DEFAULT but must LABEL as
    # the file — "today a bad value silently becomes the default" is
    # exactly what status has to surface.
    assert cfg["footprint_gb_threshold"] == 8.0
    assert src["footprint_gb_threshold"] == "file-invalid"
    assert cfg["enabled"] is False and src["enabled"] == "file"
    assert src["planned_drain_s"] == "default"


# ------------------------------------------------------------- uptime parse

@pytest.mark.parametrize("text,secs", [
    ("30:15", 1815),                    # mm:ss
    ("20:30:15", 73815),                # hh:mm:ss
    ("11-20:30:15", 1024215),           # dd-hh:mm:ss (11*86400 + 73815)
    ("05", None),                       # bare number: not our shapes
    ("", None), (None, None), ("junk", None),
])
def test_parse_etime_shapes(text, secs):
    assert gl._parse_etime(text) == secs


# --------------------------------- the daemon re-reads the file every tick

def test_tick_rereads_the_file_each_tick_no_restart_needed(
        tmp_path, monkeypatch):
    """Card item 1's proof: 'no restart needed, the daemon reads the file
    each tick'. Nothing is passed as config_fn — the tick takes the
    DEFAULT config path (~/.hscc/gateway-leak.json, redirected into
    tmp), so a value written between two ticks is visible on the very
    next one. The pre-CLI file shape is a plain json.dump here; the CLI
    file writes through the SAME path (see the CLI suite)."""
    monkeypatch.setattr(gl, "_hscc_file",
                        lambda name: str(tmp_path / name))
    stamps = []

    def _tick(threads):
        gl.check_gateway_leak(
            pid_fn=lambda: 7, threads_fn=lambda p: threads,
            footprint_fn=lambda p: 1.0, swap_free_fn=lambda: None,
            write_state_fn=lambda s, d: stamps.append(d),
            load_record_fn=lambda path=None: {},
            executor_fn=lambda *a, **k: {"action": "rate-limited"},
            # Deterministic quiet gate — never the ambient board
            # (CI-red 53192065819: a runner without a board is UNKNOWN
            # and the gate lawfully holds at waiting-for-a-quiet-moment).
            running_fn=lambda: 0,
            now=100.0)
        return stamps[-1]

    assert _tick(40)["thresholds"]["threads"] == 1500    # default
    (tmp_path / "gateway-leak.json").write_text(
        json.dumps({"threads_threshold": 999}))
    st = _tick(1200)                                     # 1200 > 999 -> breach
    assert st["thresholds"]["threads"] == 999, (
        "the tick cached the old file — a config change would need a "
        "daemon restart, which the card forbids")
    assert st["status"] in ("breach-rate-limited", "kickstart-refused",
                            "confirmed-restart") or "action" in st


def test_both_gates_waiting_reports_the_longer_wait(tmp_path):
    """A real restart 10 s ago and a refusal 100 s ago: the answer is the
    time until BOTH gates are open, never the shorter one."""
    out, _r, _saved = _restart(
        tmp_path, {"last_restart_at": 990.0, "last_refused_at": 900.0},
        now=1000.0)
    assert out["seconds_until_next"] == pytest.approx(21600.0 - 10.0)


def test_a_refusal_keeps_the_last_real_restart_on_record(tmp_path):
    long_ago = 1000.0
    now = long_ago + 7 * 3600
    _out, _r, saved = _restart(
        tmp_path, {"last_restart_at": long_ago,
                   "last_restart_reason": "footprint"},
        now=now, running_seq=[3],
        cfg=_cfg(planned_drain_s=30.0, drain_poll_s=10.0))
    assert saved[0]["last_restart_at"] == now
    assert saved[-1]["last_restart_at"] == long_ago
    assert saved[-1]["last_restart_reason"] == "footprint"
    assert saved[-1]["last_refused_at"] == now
