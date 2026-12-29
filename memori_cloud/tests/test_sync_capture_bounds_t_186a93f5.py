"""F6's sibling in ``memori_cloud`` — the sync-capture pool (t_186a93f5).

AUDIT-memori-plugin F6 (docs/audit/2026-12/AUDIT-memori-plugin.md) named
``memori_byodb`` for this shape; ``memori_cloud`` carried the identical
pre-fix code, read at ``__init__.py:294-308`` and ``:392-394``:

* ``sync_turn`` joined a still-running previous capture for at most
  ``SYNC_JOIN_TIMEOUT_SECS`` (5 s), then **overwrote** ``self._sync_thread``
  and spawned a new capture anyway — one live daemon thread per turn, with no
  upper bound anywhere. The capture is an HTTP round-trip to the Memori API
  with a 30 s client timeout, so any turn interval under that stacks.
* Once that join expired the turn had stopped waiting for capture at all: the
  path had silently become fire-and-forget. No counter, no name, no log — a
  lost write was indistinguishable from a captured turn.

Fixed contract these tests pin — the SAME shape PR 1085 pinned for
``memori_byodb``, so the two providers stay reviewable side by side:

1. **Bounded.** At most ``HSCC_MEMORI_SYNC_WORKERS`` capture workers exist for
   a provider whatever the burst size, and at most ``HSCC_MEMORI_SYNC_QUEUE``
   turns wait behind them. Both knobs are read at call time and default to the
   named constants.
2. **Accounted.** Every accepted-or-refused ``sync_turn`` shows up in the
   counters, which always add up.
3. **Named, never silent.** The first drop flips the pool into the NAMED
   backlog state, and logs a WARNING carrying that state name verbatim.
4. **The turn is never blocked by capture**, and ``shutdown()`` stops the
   pool inside its budget while naming what it had to leave running.

Hermetic: the API call behind ``capture_turn`` is a stub that blocks on a
``threading.Event``. No config, no SDK, no network.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

import memori_cloud as mc
from memori_cloud import MemoriMemoryProvider

WORKER_NAME_PREFIX = "memori-sync-"
LOGGER_NAME = "memori_cloud"


class _BlockingClient:
    """Stands in for MemoriAgentClient; ``capture_turn`` blocks until released.

    ``started`` counts captures that actually began, so a test can hold the
    pool in a KNOWN saturated state instead of racing it.
    """

    def __init__(self) -> None:
        self.started = 0
        self._entered = threading.Semaphore(0)
        self.release = threading.Event()

    def capture_turn(self, **kwargs) -> None:  # same kwargs as the real client
        self.started += 1
        self._entered.release()
        self.release.wait(timeout=30.0)

    def wait_for_started(self, n: int = 1, timeout: float = 10.0) -> None:
        for _ in range(n):
            assert self._entered.acquire(timeout=timeout), "capture never started"

    def unblock(self) -> None:
        self.release.set()


def _live_worker_names() -> list[str]:
    return sorted(
        t.name
        for t in threading.enumerate()
        if t.name.startswith(WORKER_NAME_PREFIX) and t.is_alive()
        and t is not threading.current_thread()
    )


@pytest.fixture
def make_provider():
    """Factory + teardown that releases every gate and stops every pool.

    The teardown is the leak guard: a worker left blocked here would be
    counted by the next test's thread census and blame the wrong provider.
    """
    made: list[tuple[MemoriMemoryProvider, _BlockingClient]] = []

    def _make(monkeypatch, client, workers, queue_depth):
        monkeypatch.setenv(mc.SYNC_WORKERS_ENV, str(workers))
        monkeypatch.setenv(mc.SYNC_QUEUE_ENV, str(queue_depth))
        provider = MemoriMemoryProvider(client=client)
        made.append((provider, client))
        return provider

    yield _make

    for provider, client in made:
        client.unblock()
    for provider, client in made:
        provider.shutdown()
    deadline = time.monotonic() + 10.0
    while _live_worker_names() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _live_worker_names() == [], f"capture workers leaked: {_live_worker_names()}"


def _burst(provider, n: int) -> list[int]:
    """Fire n turns, sampling the live-worker count after each."""
    seen = []
    for i in range(n):
        provider.sync_turn(f"user {i}", f"assistant {i}", session_id="s1")
        seen.append(len(_live_worker_names()))
    return seen


def test_burst_never_spawns_more_workers_than_the_bound(make_provider, monkeypatch):
    """(a) No unbounded spawn at burst N: 20 turns against 2 workers + 3 queue."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=2, queue_depth=3)
    counts = _burst(provider, 20)
    assert max(counts) <= 2, f"capture workers exceeded the bound: {counts}"
    stats = provider.sync_capture_stats()
    assert stats["queued"] <= 3, stats
    assert stats["accepted"] + stats["dropped"] == 20, stats
    assert stats["dropped"] >= 1, "a 20-turn burst must saturate 2 workers + 3 slots"


def test_pool_size_and_queue_depth_are_configurable(make_provider, monkeypatch):
    """The bound is a knob, not a constant baked into the spawn site."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=3, queue_depth=10)
    _burst(provider, 8)
    client.wait_for_started(3)
    assert len(_live_worker_names()) == 3
    stats = provider.sync_capture_stats()
    assert stats["workers"] == 3 and stats["queue_cap"] == 10, stats
    assert stats["live_workers"] == 3, stats
    assert stats["dropped"] == 0, stats


def test_knobs_are_named_and_default_sane():
    assert mc.SYNC_WORKERS_ENV == "HSCC_MEMORI_SYNC_WORKERS"
    assert mc.SYNC_QUEUE_ENV == "HSCC_MEMORI_SYNC_QUEUE"
    assert mc.SYNC_WORKERS_DEFAULT == 2
    assert mc.SYNC_QUEUE_DEFAULT == 32


def test_saturation_is_counted_and_named(make_provider, monkeypatch, caplog):
    """(b) The degradation is a NAMED, counted state — never silent.

    1 worker + 1 queue slot = 2 of the 5 turns accepted (one running, one
    waiting); each of the other 3 is a drop that must reach the counter, the
    state, and a WARNING.
    """
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=1)

    provider.sync_turn("u1", "a1", session_id="s1")
    client.wait_for_started(1)  # the single worker is now provably stuck

    before = provider.sync_capture_stats()
    assert before["state"] == mc.SYNC_STATE_HEALTHY, before

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        for i in range(2, 6):
            provider.sync_turn(f"u{i}", f"a{i}", session_id="s1")

    stats = provider.sync_capture_stats()
    assert stats["accepted"] == 2, stats
    assert stats["dropped"] == 3, stats          # 1 running + 1 queued = 2 of 5
    assert stats["accepted"] + stats["dropped"] == 5, stats
    assert stats["state"] == mc.SYNC_STATE_BACKLOG, stats

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(mc.SYNC_STATE_BACKLOG in msg for msg in warnings), (
        f"the state name must appear verbatim in a WARNING, got {warnings}"
    )
    assert any("dropped=" in msg for msg in warnings), (
        f"the WARNING must carry the drop count, got {warnings}"
    )


def test_healthy_pool_logs_nothing_and_reports_healthy(make_provider, monkeypatch, caplog):
    """The zero value is a real, reported state — not an absence to be read."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=2, queue_depth=5)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        _burst(provider, 2)
    stats = provider.sync_capture_stats()
    assert stats["dropped"] == 0, stats
    assert stats["state"] == mc.SYNC_STATE_HEALTHY, stats
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_sync_turn_is_never_blocked_by_a_stuck_capture(make_provider, monkeypatch):
    """The pre-fix join(5 s) stalled the turn; submission may not block at all."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=1)
    provider.sync_turn("u1", "a1", session_id="s1")
    client.wait_for_started(1)
    started = time.monotonic()
    for i in range(2, 6):
        provider.sync_turn(f"u{i}", f"a{i}", session_id="s1")
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"sync_turn blocked the turn for {elapsed:.2f}s"


def test_accepted_captures_all_run(make_provider, monkeypatch):
    """Bounding the pool must not lose work it said it accepted."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=2, queue_depth=5)
    _burst(provider, 4)
    client.unblock()
    deadline = time.monotonic() + 10.0
    while client.started < 4 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert client.started == 4, f"accepted captures were lost: {client.started}/4"
    provider.shutdown()
    assert provider.sync_capture_stats()["in_flight"] == 0


def test_pool_reopens_after_a_session_end(make_provider, monkeypatch):
    """``on_session_end`` stops the pool; the next session must still capture."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=2)
    _burst(provider, 2)
    client.unblock()
    client.wait_for_started(2)          # both accepted turns really ran
    provider.on_session_end([])         # the old pool is now stopped

    client2 = _BlockingClient()
    provider._client = client2
    try:
        provider.sync_turn("u", "a", session_id="s2")
        client2.wait_for_started(1)     # a fresh worker picked it up
        stats = provider.sync_capture_stats()
        assert stats["accepted"] == 3, stats
        assert stats["live_workers"] == 1, stats
    finally:
        client2.unblock()
        provider.shutdown()


def test_shutdown_stops_within_budget_and_names_what_it_left(
    make_provider, monkeypatch, caplog
):
    """A capture still running at shutdown is named, not awaited forever."""
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=1)
    provider.sync_turn("u1", "a1", session_id="s1")
    client.wait_for_started(1)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        started = time.monotonic()
        provider.shutdown()
        elapsed = time.monotonic() - started
    assert elapsed < mc.SYNC_JOIN_TIMEOUT_SECS + 2.0, (
        f"shutdown waited on a stuck capture for {elapsed:.2f}s"
    )
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(mc.SYNC_STATE_DRAIN_TIMEOUT in m for m in msgs), (
        f"a capture still running at shutdown must be NAMED, got {msgs}"
    )
    assert provider.sync_capture_stats()["drain_timeouts"] == 1
    client.unblock()


class _QuickClient:
    """A capture that takes a moment and then finishes, like a healthy one."""

    def __init__(self) -> None:
        self.done = 0

    def capture_turn(self, **kwargs) -> None:
        time.sleep(0.05)
        self.done += 1


def test_shutdown_right_after_the_last_turn_loses_nothing(make_provider, monkeypatch):
    """Turns still QUEUED when the session ends are captured, not dropped."""
    client = _QuickClient()
    client.unblock = lambda: None  # the fixture's teardown hook
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=10)
    _burst(provider, 5)
    provider.shutdown()
    assert client.done == 5, f"only {client.done} of 5 accepted turns were captured"
    assert provider.sync_capture_stats()["drain_timeouts"] == 0


def test_turns_left_in_the_queue_at_the_deadline_are_counted_once(
    make_provider, monkeypatch
):
    """An abandoned turn is a counted drop, and never slows a later shutdown."""
    monkeypatch.setattr(mc, "SYNC_JOIN_TIMEOUT_SECS", 0.3)
    client = _BlockingClient()
    provider = make_provider(monkeypatch, client, workers=1, queue_depth=3)
    provider.sync_turn("u1", "a1", session_id="s1")
    client.wait_for_started(1)
    provider.sync_turn("u2", "a2", session_id="s1")
    provider.sync_turn("u3", "a3", session_id="s1")
    provider.shutdown()
    stats = provider.sync_capture_stats()
    assert (stats["accepted"], stats["dropped"], stats["in_flight"]) == (1, 2, 1), stats
