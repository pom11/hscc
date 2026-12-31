"""Finding 9 (card t_17f62cd0): the last hard-coded guard trip points gain
an operator knob each, read through ``guard_env`` like every other daemon
setting (finding 8's law), with the historical value as the DEFAULT — an
operator retunes by setting an env, never by editing shipped code, and a
wrong value can neither crash the import nor move a trip point silently.

THE KNOBS (name -> module.constant, default):
    HSCC_DISK_WARN_FREE_BYTES        disk_pressure.WARN_FREE_BYTES    15 GB
    HSCC_DISK_REFUSE_FREE_BYTES      disk_pressure.REFUSE_FREE_BYTES   5 GB
    HSCC_GATE_HOLD_ALERT_AFTER_S     gate_holds.HOLD_ALERT_AFTER_S     6 h
    HSCC_GPU_WEDGE_UTIL_GT           gpu_low_power_wedge.UTIL_GT       80.0
    HSCC_GPU_WEDGE_CLOCK_LT          gpu_low_power_wedge.CLOCK_LT      1500.0
    HSCC_GPU_WEDGE_SUSTAIN_S         gpu_low_power_wedge.SUSTAIN_S     600.0

The disk REFUSE floor is read by TWO processes (the hscc daemon surface and
hermes' dispatch gate, carrier 0019/0022), so both read the SAME name;
test_disk_refuse_gate.py (hscc-bootstrap) pins the pairing.

Subprocess idiom from test_guard_env_law_t_ed79b832.py: a fresh interpreter
with a sealed HOME proves the IMPORT-TIME read, which is where a bare
int()/float() used to crash the whole daemon (finding 8).
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

DAEMON_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DAEMON_DIR.parent

WARN_DEFAULT = 15 * 1024 ** 3
REFUSE_DEFAULT = 5 * 1024 ** 3
HOLD_DEFAULT = 6 * 3600

PROBE = """
import json, sys
import hscc_daemon.disk_pressure as dp
import hscc_daemon.gate_holds as gh
import hscc_daemon.gpu_low_power_wedge as gw
print(json.dumps({
    "warn": dp.WARN_FREE_BYTES,
    "refuse": dp.REFUSE_FREE_BYTES,
    "hold": gh.HOLD_ALERT_AFTER_S,
    "util": gw.UTIL_GT,
    "clock": gw.CLOCK_LT,
    "sustain": gw.SUSTAIN_S,
}))
"""


def _probe(monkeypatch, env_extra, tmp_path):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),           # never touch the real ~/.hscc
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(REPO_ROOT),
    }
    env.update({k: str(v) for k, v in env_extra.items()})
    r = subprocess.run([sys.executable, "-c", PROBE], env=env,
                       cwd=str(tmp_path), capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0, f"import died with env {env_extra}:\n{r.stderr}"
    return json.loads(r.stdout)


def test_defaults_are_the_historical_trip_points(monkeypatch, tmp_path):
    """No env set -> every trip point sits exactly where it always did."""
    got = _probe(monkeypatch, {}, tmp_path)
    assert got["warn"] == WARN_DEFAULT
    assert got["refuse"] == REFUSE_DEFAULT
    assert got["hold"] == HOLD_DEFAULT
    assert got["util"] == 80.0
    assert got["clock"] == 1500.0
    assert got["sustain"] == 600.0


def test_env_overrides_move_the_trip_points(monkeypatch, tmp_path):
    """One documented setting per value moves it — no code edit."""
    got = _probe(monkeypatch, {
        "HSCC_DISK_WARN_FREE_BYTES": str(20 * 1024 ** 3),
        "HSCC_DISK_REFUSE_FREE_BYTES": str(8 * 1024 ** 3),
        "HSCC_GATE_HOLD_ALERT_AFTER_S": "10800",
        "HSCC_GPU_WEDGE_UTIL_GT": "90",
        "HSCC_GPU_WEDGE_CLOCK_LT": "1200.5",
        "HSCC_GPU_WEDGE_SUSTAIN_S": "900",
    }, tmp_path)
    assert got["warn"] == 20 * 1024 ** 3
    assert got["refuse"] == 8 * 1024 ** 3
    assert got["hold"] == 10800
    assert got["util"] == 90.0
    assert got["clock"] == 1200.5
    assert got["sustain"] == 900.0


def test_bad_text_keeps_the_default_and_the_process_lives(monkeypatch, tmp_path):
    """Finding 8's contract on the new knobs: garbage text = default kept,
    exit 0, one WARN naming the setting — never a crash, never a silent move."""
    got = _probe(monkeypatch, {
        "HSCC_DISK_WARN_FREE_BYTES": "15g",
        "HSCC_DISK_REFUSE_FREE_BYTES": "",          # empty = unset
        "HSCC_GATE_HOLD_ALERT_AFTER_S": "6h",
        "HSCC_GPU_WEDGE_UTIL_GT": "nan",
        "HSCC_GPU_WEDGE_CLOCK_LT": "inf",
        "HSCC_GPU_WEDGE_SUSTAIN_S": "10m",
    }, tmp_path)
    assert got["warn"] == WARN_DEFAULT
    assert got["refuse"] == REFUSE_DEFAULT
    assert got["hold"] == HOLD_DEFAULT
    assert got["util"] == 80.0          # nan/inf PARSE — they must be rejected
    assert got["clock"] == 1500.0
    assert got["sustain"] == 600.0


def test_gate_hold_alert_titles_name_the_configured_patience():
    """The alert title says 'past 6h' — it must say the patience the operator
    actually configured, never a stale 6h while a different threshold gates."""
    from hscc_daemon import gate_holds

    assert gate_holds._past_label(6 * 3600) == "6h"          # default spelling
    assert gate_holds._past_label(10800) == "3h"
    assert gate_holds._past_label(90) == "90s"
