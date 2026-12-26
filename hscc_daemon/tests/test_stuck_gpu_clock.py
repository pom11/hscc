"""2.23.0 — stuck-GPU-clock WARN: READ-ONLY detection in the dgx stream.

Reviewer law, verbatim:
  trigger: MEDIAN GPU clock < 1000 MHz while utilisation >= 80 percent,
  over 3 consecutive samples. WARN text exactly:
  'full power drain needed, a reboot does not help'.
  NEVER auto-reboot, never auto-action anything — detection only.

The rule therefore has exactly three gates, all checked on the LAST three
samples a GPU produced:
  1. three consecutive samples exist (a 2-of-3 streak never fires);
  2. every sample in the window carries utilisation >= 80 %;
  3. the MEDIAN clock of the window is strictly < 1000 MHz (one high
     outlier cannot rescue a stuck GPU; two clocks at/above the floor
     mean the GPU is not stuck).

Any missing/unparseable value inside the window means "no evidence" —
fail-closed to silence, never to a WARN.

Everything here is detection. These tests additionally pin the negative:
a firing tick writes one WARN log line and one state key, and touches
nothing else — no subprocess, no restart, no change to the stream's ok.
"""

import json

import pytest

from hscc_daemon import health, state as state_mod


# ── synthetic sample helpers ─────────────────────────────────────────────────

def s(clock_mhz, util_pct):
    return {"clock_mhz": clock_mhz, "util_pct": util_pct}


STUCK = [s(900, 95), s(850, 92), s(880, 90)]
NORMAL = [s(2100, 95), s(2050, 91), s(2150, 88)]


# ── the rule (pure) ──────────────────────────────────────────────────────────

class TestRule:
    def test_stuck_triggers(self):
        assert health.detect_stuck_gpu_clock(STUCK) is True

    def test_normal_clock_does_not_trigger(self):
        assert health.detect_stuck_gpu_clock(NORMAL) is False

    def test_two_of_three_does_not_trigger(self):
        # A streak of two is not three consecutive samples.
        assert health.detect_stuck_gpu_clock(STUCK[:2]) is False

    def test_low_util_does_not_trigger(self):
        # Low clock at LOW utilisation is a healthy idle GPU, not a fault.
        assert health.detect_stuck_gpu_clock(
            [s(900, 95), s(850, 92), s(880, 79)]
        ) is False

    def test_one_high_clock_outlier_does_not_rescue(self):
        # median(900, 1500, 950) = 950 < 1000 → still stuck.
        assert health.detect_stuck_gpu_clock(
            [s(900, 95), s(1500, 92), s(950, 90)]
        ) is True

    def test_two_clocks_at_or_above_floor_do_not_trigger(self):
        # median(900, 1500, 1500) = 1500 → not stuck.
        assert health.detect_stuck_gpu_clock(
            [s(900, 95), s(1500, 92), s(1500, 90)]
        ) is False

    def test_median_exactly_at_floor_does_not_trigger(self):
        # "< 1000" is strict: median(1000, 990, 1010) = 1000 → no fire.
        assert health.detect_stuck_gpu_clock(
            [s(1000, 95), s(990, 92), s(1010, 90)]
        ) is False

    def test_util_exactly_at_floor_counts(self):
        # ">= 80" includes 80.
        assert health.detect_stuck_gpu_clock(
            [s(900, 80), s(850, 92), s(880, 80)]
        ) is True

    def test_longer_history_only_last_window_decides(self):
        # Normal history followed by a stuck streak still fires — the rule
        # reads the LAST window, not the whole history.
        assert health.detect_stuck_gpu_clock(NORMAL + STUCK) is True

    def test_stuck_history_then_one_normal_sample_clears(self):
        # And the reverse: a healthy tail window means no fire.
        assert health.detect_stuck_gpu_clock(STUCK + NORMAL) is False

    def test_missing_value_in_window_does_not_trigger(self):
        assert health.detect_stuck_gpu_clock(
            [s(900, 95), s(None, 92), s(880, 90)]
        ) is False
        assert health.detect_stuck_gpu_clock(
            [s(900, 95), s(850, None), s(880, 90)]
        ) is False


# ── wiring into check_dgx ────────────────────────────────────────────────────

GPU_CSV_8COL = "0, GB10, 122880 MiB, 60000 MiB, 55 C, 120 W, 95 %, {clock} MHz"
GPU_CSV_6COL = "0, GB10, 122880 MiB, 60000 MiB, 55 C, 120 W"


@pytest.fixture
def dgx(tmp_hfcc_dir, monkeypatch):
    """Hermetic check_dgx sandbox: canned nvidia-smi answers, recorded logs,
    zero subprocesses. `set_gpu` picks the clock the fake reports per tick."""
    state_dir = tmp_hfcc_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))

    logs = []
    monkeypatch.setattr(health, "log", lambda msg, level="INFO": logs.append((level, str(msg))))

    holder = {"csv": GPU_CSV_8COL.format(clock=900)}

    def fake_ssh_cmd(host, cmd, timeout=None):
        if "nvidia-smi" in cmd:
            return {"ok": True, "output": holder["csv"], "stderr": ""}
        return {"ok": True, "output": "reachable", "stderr": ""}

    monkeypatch.setattr(health, "ssh_cmd", fake_ssh_cmd)
    monkeypatch.setattr(health, "http_check", lambda url, timeout=5: {"ok": True, "status": 200})
    monkeypatch.setattr(health, "_sparkrun_workloads", lambda: ([], False, "ok"))

    runs = []
    monkeypatch.setattr(health, "run_cmd", lambda args, **k: runs.append(list(args)))
    # Any other exec seam is already fenced suite-wide by tests/conftest.py's
    # fork spy; `runs` additionally pins the module's own run_cmd seam to zero
    # calls on a firing tick (detection-only law: never auto-action).

    health.reset_gpu_clock_state()
    return {"logs": logs, "runs": runs, "state_dir": state_dir, "holder": holder}


def dgx_state(dgx_fixture):
    with open(dgx_fixture["state_dir"] / "dgx.json") as f:
        return json.load(f)


class TestWiring:
    def test_three_stuck_ticks_warn_exactly_once(self, dgx):
        # 2.23.0: the stream WARNs on the 3rd consecutive stuck sample, once,
        # and stays quiet while the condition persists (lit edge only).
        for _ in range(4):
            assert health.check_dgx() is True
        warns = [m for lvl, m in dgx["logs"] if lvl == "WARN"]
        assert len(warns) == 1
        assert "full power drain needed, a reboot does not help" in warns[0]

    def test_state_details_carry_the_warning(self, dgx):
        for _ in range(3):
            health.check_dgx()
        st = dgx_state(dgx)
        # WARN is a WARN: the stream stays ok — detection never flips a
        # healthy-read verdict, and nothing downstream can "act" on it.
        assert st["ok"] is True
        stuck = st["details"]["stuck_gpu_clock"]
        assert stuck["warn"] == "full power drain needed, a reboot does not help"
        assert stuck["gpus"] == ["0"]

    def test_normal_ticks_never_warn(self, dgx):
        dgx["holder"]["csv"] = GPU_CSV_8COL.format(clock=2100)
        for _ in range(5):
            assert health.check_dgx() is True
        assert [m for lvl, m in dgx["logs"] if lvl == "WARN"] == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_two_stuck_ticks_do_not_warn(self, dgx):
        health.check_dgx()
        health.check_dgx()
        assert [m for lvl, m in dgx["logs"] if lvl == "WARN"] == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_legacy_six_column_shape_produces_no_samples(self, dgx):
        # Old stubs / old nvidia-smi without the new columns: no util or
        # clock means no evidence, which means no WARN, ever.
        dgx["holder"]["csv"] = GPU_CSV_6COL
        for _ in range(5):
            assert health.check_dgx() is True
        assert [m for lvl, m in dgx["logs"] if lvl == "WARN"] == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_firing_tick_launches_nothing(self, dgx):
        # NEVER auto-reboot, never auto-action: a firing tick's only side
        # effects are one WARN log line and the state file.
        for _ in range(3):
            health.check_dgx()
        assert dgx["runs"] == []
        assert sum(1 for lvl, _ in dgx["logs"] if lvl == "WARN") == 1

    def test_recovery_clears_state_and_rearms(self, dgx):
        # Stuck window → WARN; then the GPU recovers → the state key goes
        # away, and a NEW stuck streak is allowed to WARN again.
        for _ in range(3):
            health.check_dgx()
        assert "stuck_gpu_clock" in dgx_state(dgx)["details"]
        dgx["holder"]["csv"] = GPU_CSV_8COL.format(clock=2100)
        for _ in range(3):
            health.check_dgx()
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]
        dgx["holder"]["csv"] = GPU_CSV_8COL.format(clock=880)
        for _ in range(3):
            health.check_dgx()
        warns = [m for lvl, m in dgx["logs"] if lvl == "WARN"]
        assert len(warns) == 2

    def test_reset_forgets_history(self, dgx):
        health.check_dgx()
        health.check_dgx()
        health.reset_gpu_clock_state()
        health.check_dgx()
        # After the reset the window restarts: three fresh ticks are needed.
        assert [m for lvl, m in dgx["logs"] if lvl == "WARN"] == []
        health.check_dgx()
        assert [m for lvl, m in dgx["logs"] if lvl == "WARN"] == []
        health.check_dgx()
        assert len([m for lvl, m in dgx["logs"] if lvl == "WARN"]) == 1
