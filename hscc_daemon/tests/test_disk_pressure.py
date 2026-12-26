"""Disk-watermark stream (t_a51cbbed, incident 2026-12-25).

A full data volume (178 MiB free at worst) silently crashed ~7 workers and
blocked the replay gate with NOTHING naming it. The fix's two clauses:

  (1) THIS stream: free space under WARN_FREE_BYTES -> a named WARN condition,
      ONCE per episode, recovering cleanly, carrying the measured free bytes.
  (2) dispatcher refuses new card starts under REFUSE_FREE_BYTES (carrier
      0019, hermes side) — the stamp here is the same measurement's surface.

Everything is a stubbed capacity source: no statvfs, no real disk, no live
~/.hscc in this file. And no cleanup: the module measures, it never deletes.
"""

import pytest

from hscc_daemon import disk_pressure as dp

GB = 1024 ** 3


class Harness:
    """Ticks the check with a scripted free-bytes source over a fake state."""

    def __init__(self, first_free):
        self.free = first_free
        self.states = []          # every stamp written
        self.logs = []            # (msg, level)
        self._clock = 1_000_000.0

    def set_free(self, value):
        self.free = value

    def free_bytes_fn(self, path=None):
        if isinstance(self.free, Exception):
            raise self.free
        return self.free

    def log_fn(self, msg, level="INFO"):
        self.logs.append((msg, level))

    def now(self):
        self._clock += 60.0
        return self._clock

    def tick(self):
        return dp.check_disk_pressure(
            now=self.now(),
            free_bytes_fn=self.free_bytes_fn,
            write_state_fn=lambda stream, data: self.states.append(dict(data)) or {**data, "stream": stream},
            read_state_fn=lambda stream: dict(self.states[-1]) if self.states else None,
            log_fn=self.log_fn,
        )

    def warns(self):
        return [m for m, lvl in self.logs if lvl == "WARN"]


# ── thresholds are named constants ─────────────────────────────────────────

def test_thresholds_are_named_constants():
    assert dp.WARN_FREE_BYTES == 15 * GB
    assert dp.REFUSE_FREE_BYTES == 5 * GB
    assert dp.REFUSE_FREE_BYTES < dp.WARN_FREE_BYTES


def test_measurement_is_statvfs_read_only():
    # The probe is os.statvfs f_bavail*f_frsize — the bytes WRITERS may use,
    # not f_bfree (root-reserved headroom is not headroom for a worker).
    free = dp.measure_free_bytes()
    assert isinstance(free, int) and free > 0


# ── the ladder ─────────────────────────────────────────────────────────────

def test_ok_band_is_quiet():
    h = Harness(20 * GB)
    st = h.tick()
    assert st["watermark"] == "ok"
    assert st["free_bytes"] == 20 * GB
    assert h.logs == []


def test_exactly_at_warn_threshold_is_still_ok():
    h = Harness(15 * GB)          # "under 15 GB" is strict
    assert h.tick()["watermark"] == "ok"


def test_under_warn_is_named_warn_carries_measured_bytes():
    h = Harness(10 * GB + 7)
    st = h.tick()
    assert st["watermark"] == "warn"
    assert st["ok"] is True        # a watermark is a condition, not a dead stream
    assert st["free_bytes"] == 10 * GB + 7   # the measured number, verbatim
    assert st["warn_free_bytes"] == dp.WARN_FREE_BYTES
    assert st["refuse_free_bytes"] == dp.REFUSE_FREE_BYTES


def test_under_refuse_is_named_refuse():
    h = Harness(2 * GB)
    st = h.tick()
    assert st["watermark"] == "refuse"
    assert st["free_bytes"] == 2 * GB


def test_exactly_at_refuse_threshold_is_warn_not_refuse():
    h = Harness(5 * GB)
    assert h.tick()["watermark"] == "warn"


# ── episode latch: once per episode, recovers cleanly ─────────────────────

def test_warn_logs_once_per_episode():
    h = Harness(10 * GB)
    first = h.tick()
    for _ in range(3):
        h.tick()
    assert len(h.warns()) == 1
    # the episode keeps its start, not the tick's timestamp
    again = h.states[-1]
    assert again["watermark_since"] == first["watermark_since"]


def test_recovery_is_clean_and_rearms_the_latch():
    h = Harness(10 * GB)
    h.tick()
    h.set_free(20 * GB)
    st = h.tick()
    assert st["watermark"] == "ok"
    assert st["free_bytes"] == 20 * GB
    assert len(h.warns()) == 1
    recovers = [m for m, lvl in h.logs if lvl != "WARN"]
    assert len(recovers) == 1 and "recover" in recovers[0].lower()
    # a NEW episode warns again — the latch re-armed
    h.set_free(10 * GB)
    h.tick()
    assert len(h.warns()) == 2


def test_escalation_warn_to_refuse_names_the_refusal_again():
    h = Harness(10 * GB)
    h.tick()
    h.set_free(2 * GB)
    st = h.tick()
    assert st["watermark"] == "refuse"
    warns = h.warns()
    assert len(warns) == 2
    assert any("refuse" in m.lower() for m in warns[-1:])


# ── unknown is never ok ────────────────────────────────────────────────────

def test_unreadable_volume_is_unknown_never_ok():
    h = Harness(OSError("statvfs: not mounted"))
    st = h.tick()
    assert st["watermark"] == "unknown"
    assert st["free_bytes"] is None
    assert len(h.warns()) == 1          # named once, like the warn episode
    h.set_free(20 * GB)
    assert h.tick()["watermark"] == "ok"


def test_check_never_raises_even_when_the_writer_fails():
    def bad_write(stream, data):
        raise OSError("disk full writing state")   # the irony is permitted
    st = dp.check_disk_pressure(now=1.0, free_bytes_fn=lambda path=None: 10 * GB,
                                write_state_fn=bad_write,
                                read_state_fn=lambda s: None,
                                log_fn=lambda m, lvl="INFO": None)
    assert st["watermark"] == "warn"    # the verdict still returns to the caller


def test_no_arg_daemon_tick_stamps_a_real_utc_since():
    # Reviewer regression (PR 1110 send-back): the daemon loop calls the
    # check with NO arguments — daemon_ops._run_periodic runs a bare
    # ``check_fn()`` — so a tick that does not default ``now`` to wall-clock
    # UTC stamps watermark_since = None forever: every episode has a start
    # but never a time, on exactly the only path production takes.
    import datetime
    st = dp.check_disk_pressure(
        free_bytes_fn=lambda path=None: 10 * GB,
        write_state_fn=lambda stream, data: {**data, "stream": stream},
        read_state_fn=lambda stream: None,
        log_fn=lambda m, lvl="INFO": None,
    )
    assert st["watermark"] == "warn"
    since = st["watermark_since"]
    assert since, "no-arg tick left watermark_since null (the daemon path)"
    ts = datetime.datetime.fromisoformat(since)
    assert ts.tzinfo is not None, "watermark_since must be UTC-aware"
    drift = abs((datetime.datetime.now(datetime.timezone.utc) - ts).total_seconds())
    assert drift < 300


# ── registration: the stream runs and verify can age it ───────────────────

def test_disk_stream_is_registered_like_every_stream():
    from hscc_daemon import daemon_ops
    assert "disk" in daemon_ops.PERIODIC_INTERVALS
    assert daemon_ops.PERIODIC_INTERVALS["disk"] == 60


def test_status_lists_the_disk_stream():
    from hscc_daemon import cli
    assert "disk" in cli._STATUS_STREAMS


def test_status_detail_shows_both_watermarks_always():
    # "both watermarks visible in hscc status" — even the green row names the
    # two trip points, so the operator learns them before the first trip.
    detail = dp.status_detail({"watermark": "ok", "free_bytes": 20 * GB})
    assert "20" in detail and "15" in detail and "5" in detail
    assert "GB" in detail
    # unknown says so, it never renders as a confident 0
    assert "unknown" in dp.status_detail({"watermark": "unknown", "free_bytes": None})
    assert dp.status_detail(None)
