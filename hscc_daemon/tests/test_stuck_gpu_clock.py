"""2.23.0 — stuck-GPU-clock WARN: READ-ONLY, per-NODE, off the ONE collector.

Reviewer law, verbatim:
  trigger: MEDIAN GPU clock < 1000 MHz while utilisation >= 80 percent,
  over 3 consecutive samples. WARN text exactly:
  'full power drain needed, a reboot does not help'.
  NEVER auto-reboot, never auto-action anything — detection only.

Reviewer follow-up (01:0x, on the first shape of this PR): the node stuck in
the incident was a WORKER, so the check samples EVERY node of the cluster —
and it reuses the existing throughput collector (metrics_history's ONE
``sparkrun cluster monitor`` child: per-node clock + utilisation, zero new
ssh per tick) instead of a second ssh loop. The WARN names the node. A
stuck GPU draws about 10 W, not full power.

The rule therefore has exactly three gates, checked per node over the
node's LAST three samples:
  1. three consecutive samples exist (a 2-of-3 streak never fires);
  2. every sample in the window carries utilisation >= 80 %;
  3. the MEDIAN clock of the window is strictly < 1000 MHz (one high
     outlier cannot rescue a stuck node; two clocks at/above the floor
     mean the GPU is not stuck).

Any missing/unparseable value inside the window — including a node that
dropped out of the collector's newest record — means "no evidence":
fail-closed to silence, never to a WARN.

Everything here is detection. These tests additionally pin the negative:
a firing tick writes one WARN log line per stuck node and one state key,
and touches nothing else — no subprocess, no restart, no change to the
stream's ok.
"""

import json

import pytest

from hscc_daemon import health, metrics_history, state as state_mod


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


# ── the collector read (tier-0 ring -> per-node samples) ─────────────────────

class _FakeRecorder:
    """The tier-0 surface the read uses: tier0_points() -> ring, oldest first."""

    def __init__(self, points=None):
        self.points = points or []

    def tier0_points(self, host=None):
        return list(self.points)


def _point(hosts):
    """hosts: {node: (clock_mhz, util_pct)} / None (no reading) -> one
    tier-0 record in the collector's own shape."""
    entry = {}
    for node, val in hosts.items():
        clock, util = val if val is not None else (None, None)
        entry[node] = {"gpu_clock_mhz": clock, "gpu_util_pct": util,
                       "error": None}
    return {"hosts": entry}


class TestCollectorRead:
    def test_no_recorder_is_no_evidence(self, monkeypatch):
        # A process that hosts no sampler answers {}, and NEVER constructs
        # one (resident_recorder is the sanctioned seam; get_sampler would
        # spawn the sparkrun child).
        monkeypatch.setattr(metrics_history, "resident_recorder",
                            lambda: None)
        assert health._collector_node_samples() == {}

    def test_empty_ring_is_no_evidence(self, monkeypatch):
        monkeypatch.setattr(metrics_history, "resident_recorder",
                            lambda: _FakeRecorder([]))
        assert health._collector_node_samples() == {}

    def test_newest_record_decides(self, monkeypatch):
        monkeypatch.setattr(
            metrics_history, "resident_recorder",
            lambda: _FakeRecorder([
                _point({"dgx": (500, 50)}),
                _point({"dgx": (900, 95), "node-b": (2100, 90)}),
            ]))
        assert health._collector_node_samples() == {
            "dgx": {"clock_mhz": 900, "util_pct": 95},
            "node-b": {"clock_mhz": 2100, "util_pct": 90},
        }

    def test_field_never_reported_reads_as_none(self, monkeypatch):
        monkeypatch.setattr(
            metrics_history, "resident_recorder",
            lambda: _FakeRecorder([_point({"dgx": None})]))
        assert health._collector_node_samples() == {
            "dgx": {"clock_mhz": None, "util_pct": None},
        }


# ── wiring into check_dgx (per-node, collector-fed) ─────────────────────────

GPU_CSV_6COL = "0, GB10, 122880 MiB, 60000 MiB, 55 C, 10 W"
# The pre-2.23.0 8-column shape a stale probe might still answer; columns
# 7-8 are inventory output only now — detection never reads them.
GPU_CSV_8COL = "0, GB10, 122880 MiB, 60000 MiB, 55 C, 10 W, 95 %, 900 MHz"


@pytest.fixture
def dgx(tmp_hfcc_dir, monkeypatch):
    """Hermetic check_dgx sandbox: a fake collector + canned ssh answers,
    recorded logs, zero subprocesses. `stuck(nodes)` / `clear(nodes)` append
    one collector record per call, mirroring one tick arriving."""
    state_dir = tmp_hfcc_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))

    logs = []
    monkeypatch.setattr(health, "log", lambda msg, level="INFO": logs.append((level, str(msg))))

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

    holder = {"csv": GPU_CSV_6COL, "recorder": _FakeRecorder([])}
    monkeypatch.setattr(metrics_history, "resident_recorder",
                        lambda: holder["recorder"])

    def tick(hosts):
        """hosts: {node: (clock, util) | None} — one collector record."""
        holder["recorder"].points.append(_point(hosts))

    health.reset_gpu_clock_state()
    return {"logs": logs, "runs": runs, "state_dir": state_dir,
            "holder": holder, "tick": tick}


def dgx_state(dgx_fixture):
    with open(dgx_fixture["state_dir"] / "dgx.json") as f:
        return json.load(f)


def warns(dgx_fixture):
    return [m for lvl, m in dgx_fixture["logs"] if lvl == "WARN"]


class TestWiring:
    def test_stuck_worker_warns_naming_the_node(self, dgx):
        # THE regression the incident proved: the WORKER is stuck, the
        # primary is healthy, and the WARN must name the worker.
        for _ in range(4):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (900, 92)})
            assert health.check_dgx() is True
        w = warns(dgx)
        assert len(w) == 1
        assert "node-b" in w[0]
        assert "full power drain needed, a reboot does not help" in w[0]
        st = dgx_state(dgx)["details"]["stuck_gpu_clock"]
        assert st["nodes"] == ["node-b"]

    def test_every_stuck_node_warns_once_each(self, dgx):
        # Per-node latches: two stuck WORKERS are two lines, each naming
        # one; the healthy primary must stay out of both.
        for _ in range(3):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (850, 92),
                         "node-c": (880, 90)})
            health.check_dgx()
        w = warns(dgx)
        assert len(w) == 2
        assert all("dgx" not in m.replace("node-b", "").replace("node-c", "")
                   for m in w)
        assert dgx_state(dgx)["details"]["stuck_gpu_clock"]["nodes"] == \
            ["node-b", "node-c"]

    def test_normal_cluster_never_warns(self, dgx):
        for _ in range(5):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (2050, 92)})
            assert health.check_dgx() is True
        assert warns(dgx) == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_two_of_three_ticks_do_not_warn(self, dgx):
        for _ in range(2):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (900, 92)})
            health.check_dgx()
        assert warns(dgx) == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_no_collector_means_silence_and_zero_action(self, dgx):
        # No sampler in this process (or an empty ring) is NO EVIDENCE: the
        # detection says nothing and acts nothing — never a guess.
        dgx["holder"]["recorder"] = None
        for _ in range(5):
            assert health.check_dgx() is True
        assert warns(dgx) == []
        assert dgx["runs"] == []

    def test_dropped_node_breaks_the_streak(self, dgx):
        # A node missing from the newest record records None: the window
        # [stuck, stuck, None] cannot fire, and the streak restarts.
        for _ in range(2):
            dgx["tick"]({"node-b": (900, 92)})
            health.check_dgx()
        dgx["tick"]({})
        health.check_dgx()
        for _ in range(2):
            dgx["tick"]({"node-b": (880, 90)})
            health.check_dgx()
        assert warns(dgx) == []

    def test_primary_gpu_columns_are_not_a_source(self, dgx):
        # The retired primary-only path, pinned shut: an 8-column
        # nvidia-smi answer with a stuck-looking clock while the collector
        # says healthy must NOT fire — the csv is inventory, nothing else.
        dgx["holder"]["csv"] = GPU_CSV_8COL
        for _ in range(3):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (2050, 92)})
            health.check_dgx()
        assert warns(dgx) == []
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]

    def test_firing_tick_launches_nothing(self, dgx):
        # NEVER auto-reboot, never auto-action: a firing tick's only side
        # effects are WARN log lines and the state file.
        for _ in range(3):
            dgx["tick"]({"dgx": (2100, 95), "node-b": (900, 92)})
            health.check_dgx()
        assert dgx["runs"] == []
        assert len(warns(dgx)) == 1

    def test_state_ok_untouched_by_a_lit_node(self, dgx):
        for _ in range(3):
            dgx["tick"]({"node-b": (900, 92)})
            assert health.check_dgx() is True
        # WARN is a WARN: the stream stays ok — detection never flips a
        # healthy-read verdict, and nothing downstream can "act" on it.
        assert dgx_state(dgx)["ok"] is True

    def test_recovery_clears_and_rearms(self, dgx):
        # Stuck window → WARN; the node recovers → the state key goes
        # away, and a NEW stuck streak is allowed to WARN again.
        for _ in range(3):
            dgx["tick"]({"node-b": (900, 92)})
            health.check_dgx()
        assert "stuck_gpu_clock" in dgx_state(dgx)["details"]
        for _ in range(3):
            dgx["tick"]({"node-b": (2150, 92)})
            health.check_dgx()
        assert "stuck_gpu_clock" not in dgx_state(dgx)["details"]
        for _ in range(3):
            dgx["tick"]({"node-b": (880, 90)})
            health.check_dgx()
        assert len(warns(dgx)) == 2

    def test_reset_forgets_history(self, dgx):
        for _ in range(2):
            dgx["tick"]({"node-b": (900, 92)})
            health.check_dgx()
        health.reset_gpu_clock_state()
        for _ in range(2):
            dgx["tick"]({"node-b": (880, 90)})
            health.check_dgx()
        # After the reset the window restarts: three fresh ticks are needed.
        assert warns(dgx) == []
        dgx["tick"]({"node-b": (870, 91)})
        health.check_dgx()
        assert len(warns(dgx)) == 1
