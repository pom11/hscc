"""`hscc status` names a GPU low-power wedge per NODE, measured, with the fix.

WHY THIS EXISTS (t_b3264d8c, incident class 2026-12-24)
-------------------------------------------------------
Two nodes sat wedged near 513 / 800 MHz at 12 / 14 W under full load for at
least SEVEN DAYS while every surface said OK. The detector (t_4b4460ef) can
declare the condition — this file pins that the STATUS surface then actually
says it: one line per wedged node, with the measured clock/W, and the
verbatim fix ("shut down, pull the power for a minute — a reboot is NOT
enough, per community reports").

Traces are SYNTHETIC (``node-a``/``node-b``, incident-shaped numbers only —
no real hostnames or addresses, public-repo rule) and rendered through the
REAL ``cmd_status`` with a tmp STATE_DIR only.
"""
import io
import json
from contextlib import redirect_stdout

from hscc_daemon import cli
from hscc_daemon import daemon_ops
from hscc_daemon import gpu_low_power_wedge as gw
from hscc_daemon import state as state_mod

WEDGE_STAMP = {
    "ok": False, "status": "wedge", "condition": gw.CONDITION,
    "timestamp": "2026-12-24T09:00:00+00:00",
    "wedged": ["node-a"], "watching": [], "suppressed": [],
    "latched": {"node-a": {"since_ts": 1, "wedge_until_ts": 2,
                           "raised_ts": 3}},
    "measured": {"node-a": {"clock_mhz": 513.0, "power_w": 12.0,
                            "util_pct": 95.0, "window_min": 10080}},
    "history": "ok", "degradation": None,
    "last_check": "2026-12-24T09:00:00+00:00", "message": "…",
}


def _run(tmp_path, monkeypatch, stamp):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(daemon_ops, "PID_FILE", str(tmp_path / "pid"))
    monkeypatch.setattr(daemon_ops, "HEARTBEAT_FILE",
                        str(tmp_path / "heartbeat"))
    monkeypatch.setattr(
        daemon_ops, "daemon_liveness",
        lambda: {"pid": 4242, "pid_file_present": True, "alive": True,
                 "last_heartbeat": "2026-12-24T09:00:00+00:00",
                 "heartbeat_present": True, "stale": False,
                 "state": "running-fresh"})
    if stamp is not None:
        # A real stream writer's file shape: state.write_state keeps a
        # top-level "timestamp" the table reads; render straight through.
        (state_dir / "gpu_low_power_wedge.json").write_text(json.dumps(stamp))
    f = io.StringIO()
    with redirect_stdout(f):
        cli.cmd_status()
    # Non-tty Rich wraps long lines at 80 columns — the pins ask about
    # PHRASES, so fold all whitespace runs before matching.
    return " ".join(f.getvalue().split())


def test_wedged_node_is_named_measured_with_the_fix(tmp_path, monkeypatch):
    out = _run(tmp_path, monkeypatch, WEDGE_STAMP)
    low = out.lower()
    assert "gpu-low-power-wedge" in out          # the NAMED condition
    assert "node-a" in out                       # per NODE
    assert "513" in out and "12" in out           # measured clock + W
    assert "shut down, pull the power for a minute" in low
    assert "a reboot is not enough, per community reports" in low


def test_healthy_stamp_adds_no_wedge_text(tmp_path, monkeypatch):
    healthy = dict(WEDGE_STAMP, ok=True, status="healthy",
                   wedged=[], latched={}, measured={},
                   message="healthy — no host holds the wedge signature")
    out = _run(tmp_path, monkeypatch, healthy)
    assert "gpu-low-power-wedge" not in out


def test_no_stamp_at_all_is_silent_not_crashing(tmp_path, monkeypatch):
    out = _run(tmp_path, monkeypatch, None)
    assert "gpu-low-power-wedge" not in out      # absent stamp: nothing to say
    assert "STOPPED" in out or "RUNNING" in out  # the surface still rendered


def test_host_name_with_markup_cannot_inject(tmp_path, monkeypatch):
    # The stamp is a file on disk — its host field is DATA. A `[blink]` in
    # it must reach the terminal as literal text, never as live markup.
    stamp = json.loads(json.dumps(WEDGE_STAMP))
    stamp["wedged"] = ["node-[bold]a"]
    stamp["measured"]["node-[bold]a"] = stamp["measured"].pop("node-a")
    out = _run(tmp_path, monkeypatch, stamp)
    assert "node-[bold]a" in out                 # literal, escaped through
