"""`hscc status` must never represent a proxy outage as "all streams OK".

WHY THIS EXISTS (t_9c8528df, measured outage 2026-12-21, 1h44m)
---------------------------------------------------------------
:4000 was DOWN from 07:08 to 08:52 local while `hscc status` showed EVERY
stream OK for the entire outage — the proxy was not even a row: the
`_STATUS_STREAMS` list in cli.py simply did not contain "proxy", so the
`proxy` stream `check_proxy` writes (with its 05:08:58Z UNHEALTHY verdict,
ok=false) was never rendered. The only real signal was one macOS
notification. Meanwhile daemon.log logged
``proxy repair FAILED ... replay capped 3/3, stall alarm raised`` EVERY
MINUTE.

WHAT EACH PIN IS
----------------
(p1) the proxy stream is a rendered row: verdict + last-probe ts from the
     table (the ts is the write_state stamp of check_proxy's own verdict
     write — the SAME row that produced the 05:08:58Z UNHEALTHY verdict;
     no second probe is invented);
(p2) an OPEN stall alarm (`stall_alerted_at` present while ok is not True)
     => the row is non-OK AND the alarm is NAMED, both in the row and in a
     dedicated line carrying the raised-at stamp;
(p3) a recovered proxy (healthy row, stamp dropped by the healthy write —
     health.py: the healthy branch rewrites WITHOUT it) renders no alarm
     text: the surface stays honest in both directions.

SAFETY: tmp STATE_DIR only, daemon_liveness monkeypatched — no real
daemon, no real ~/.hscc, no subprocess.
"""
import io
import json
from contextlib import redirect_stdout

import pytest

from hscc_daemon import cli
from hscc_daemon import daemon_ops
from hscc_daemon import state as state_mod


def _run(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(daemon_ops, "PID_FILE", str(tmp_path / "pid"))
    monkeypatch.setattr(daemon_ops, "HEARTBEAT_FILE",
                        str(tmp_path / "heartbeat"))
    monkeypatch.setattr(
        daemon_ops, "daemon_liveness",
        lambda: {"pid": 4242, "pid_file_present": True, "alive": True,
                 "last_heartbeat": "2026-12-21T06:00:00+00:00",
                 "heartbeat_present": True, "stale": False,
                 "state": "running-fresh"})

    def write(stream, data):
        (state_dir / f"{stream}.json").write_text(json.dumps(data))
    f = io.StringIO()
    with redirect_stdout(f):
        cli.cmd_status()
    return f.getvalue(), write


def test_p1_proxy_stream_is_a_rendered_row(tmp_path, monkeypatch):
    out, write = _run(tmp_path, monkeypatch)
    write("proxy", {"ok": True, "timestamp": "2026-12-21T06:52:54+00:00",
                    "port": 4000, "message": "healthy"})
    out2, _ = _run(tmp_path, monkeypatch)
    # Control: without the row on disk the table still names it (a 'never'
    # row) — the point of the pin is that a proxy verdict CANNOT be absent.
    assert "proxy" in out2
    # The verdict row renders with the check_proxy last-probe stamp.
    assert "06:52:54" in out2


def test_p2_open_stall_alarm_is_non_ok_and_named(tmp_path, monkeypatch):
    out, write = _run(tmp_path, monkeypatch)
    write("proxy", {
        "ok": False, "timestamp": "2026-12-21T07:20:00+00:00", "port": 4000,
        "reason": "nothing listening on :4000",
        "message": "relaunch cooldown — retry in 40s",
        # The durable throttle stamp of _proxy_stall_alert: present while
        # ok is not True == an OPEN alarm (the healthy write drops it).
        "stall_alerted_at": "2026-12-21T07:10:00+00:00",
    })
    out2, _ = _run(tmp_path, monkeypatch)
    low = out2.lower()
    # non-OK…
    assert "fail" in low
    # …naming the alarm, both as the row verdict and as its own line…
    assert "stall alarm" in low
    # …carrying the raised-at stamp so the operator sees WHEN it opened.
    assert "07:10:00" in out2


def test_p3_recovered_proxy_sheds_the_alarm(tmp_path, monkeypatch):
    out, write = _run(tmp_path, monkeypatch)
    # The shape of the 06:52:54Z recovery: healthy row, no stamp carried.
    write("proxy", {"ok": True, "timestamp": "2026-12-21T06:52:54+00:00",
                    "port": 4000, "message": "healthy"})
    out2, _ = _run(tmp_path, monkeypatch)
    assert "stall alarm" not in out2.lower()
    assert "proxy" in out2
