"""Disk-watermark stream — name the full volume BEFORE it eats a worker.

Incident 2026-12-25 (t_a51cbbed): the data volume bottomed at 178 MiB free.
~7 workers died mid-run and the replay gate could not run, and NOTHING on
``hscc status`` / ``hscc verify`` / the alert feed said the volume was the
cause — the failure surfaced as puzzle-shaped worker deaths (ENOSPC inside
worker subprocesses, SQLite write failures, worktree checkouts dying).

Two watermarks, two enforcement points, ONE measurement (this module):

* ``WARN_FREE_BYTES`` — below it, THIS stream carries a named ``warn``
  condition: a WARN log line ONCE per episode (the transition edge), a clean
  recovery line when free space comes back, and a stamp carrying the measured
  free bytes on every path. A watermark is a condition, not a stream death:
  ``ok`` stays True so verify keeps aging the stream as a live check instead
  of FAILing on top of the actual problem.
* ``REFUSE_FREE_BYTES`` — the dispatcher must not START new cards below it.
  Enforcement lives where the spawn happens (hermes' dispatch gate, carrier
  0019 — a doomed spawn costs an attempt, a refused start costs nothing);
  this module publishes the same measurement so ``hscc status`` names both
  trip points on one row.

Read-only by construction: one ``os.statvfs`` (``f_bavail * f_frsize`` — the
bytes an unprivileged writer can actually use, not root-reserved ``f_bfree``).
There is NO delete, NO cleanup, NO reclamation anywhere here: the cleanup
question involves other tenants' data and is not this check's to answer.

A failed read is ``unknown``, never ``ok`` — "could not read it" must never
render as "fine" (hermes' ``gateway/disk_status.py`` holds the same rule).
"""

from __future__ import annotations

import logging
import os

from . import guard_env

STREAM = "disk"
CHECK_NAME = "disk"

log = logging.getLogger("hscc.daemon")

#: Free-space WARN watermark (default 15 GB, retunable via
#: ``HSCC_DISK_WARN_FREE_BYTES`` — bytes). Below it the stream names a
#: ``warn`` condition once per episode. Chosen so a full volume is named
#: while there is still room for a clean worker shutdown + a replay-gate
#: checkout.
WARN_FREE_BYTES = guard_env.read_int("HSCC_DISK_WARN_FREE_BYTES",
                                     15 * 1024 ** 3)

#: Free-space REFUSE watermark (default 5 GB, retunable via
#: ``HSCC_DISK_REFUSE_FREE_BYTES`` — bytes). The dispatcher-start gate
#: (carrier 0019 + 0022) refuses new spawns below it; the hermes side reads
#: the SAME setting name, and this stamp publishes the value so the surface
#: and the refusal always agree. Default equality with hermes'
#: ``DISK_REFUSE_FREE_BYTES`` default is pinned (hscc-bootstrap
#: disk-gate test).
REFUSE_FREE_BYTES = guard_env.read_int("HSCC_DISK_REFUSE_FREE_BYTES",
                                       5 * 1024 ** 3)

#: The volume under watch: HOME is the volume the fleet's data actually
#: lives on (worker homes, kanban DBs, worktrees, scratch all share it).
DATA_VOLUME_PATH = os.path.expanduser("~")

_GB = 1024 ** 3


def measure_free_bytes(path=None):
    """Bytes available to writers on the data volume; raises on a failed read.

    Raises (rather than returning None) so the caller's error handling is the
    one place that decides "unknown"; the tick turns the raise into the
    ``unknown`` watermark explicitly.
    """
    if path is None:
        path = DATA_VOLUME_PATH
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def classify(free_bytes):
    """``ok`` / ``warn`` / ``refuse`` from a measured reading (strict ``<``)."""
    if free_bytes is None:
        return "unknown"
    if free_bytes < REFUSE_FREE_BYTES:
        return "refuse"
    if free_bytes < WARN_FREE_BYTES:
        return "warn"
    return "ok"


def _fmt_gb(free_bytes):
    return f"{free_bytes / _GB:.1f} GB"


def status_detail(state):
    """The ``disk`` row's detail cell — the measured reading plus BOTH
    watermarks, always (an operator should see the trip points before the
    first trip, not discover them in the red)."""
    if not state:
        return "no measurement yet"
    free = state.get("free_bytes")
    reading = _fmt_gb(free) if isinstance(free, int) else "unknown"
    return (f"free {reading} — warn <{_fmt_gb(WARN_FREE_BYTES)}, "
            f"refuse <{_fmt_gb(REFUSE_FREE_BYTES)}"
            " — new starts refused below refuse")


def _default_log(msg, level="INFO"):
    getattr(log, level.lower(), log.info)(msg)


def _verdict(watermark, free_bytes, since):
    return {
        "ok": True,   # the CHECK is healthy; the watermark is its DATA
        "stream": STREAM,
        "watermark": watermark,
        "free_bytes": free_bytes,
        "warn_free_bytes": WARN_FREE_BYTES,
        "refuse_free_bytes": REFUSE_FREE_BYTES,
        "path": DATA_VOLUME_PATH,
        "watermark_since": since,
    }


def check_disk_pressure(now=None, free_bytes_fn=None, write_state_fn=None,
                        read_state_fn=None, log_fn=None):
    """One tick: measure, classify, stamp — and log only on an EDGE.

    Every path through here stamps ``disk`` (including the failed read —
    ``unknown`` is a stamped verdict, never a silent pass) and never raises:
    the supervised stream thread must stay alive to keep aging the stamp,
    and a check that dies is indistinguishable from a check that stopped.
    """
    if free_bytes_fn is None:
        free_bytes_fn = measure_free_bytes
    if write_state_fn is None:
        from .state import write_state as write_state_fn  # noqa: PLC0415
    if read_state_fn is None:
        from .state import read_state as read_state_fn  # noqa: PLC0415
    if log_fn is None:
        log_fn = _default_log
    if now is None:
        # The daemon loop calls the check with NO arguments
        # (daemon_ops._run_periodic runs a bare ``check_fn()``); a None `now`
        # would stamp every episode's start as None forever — the defect the
        # PR 1110 send-back named. Default to wall-clock UTC (the same
        # now_iso() every other stream stamp uses) so the stamp always
        # carries WHEN the episode opened. Injectable for tests.
        from .state import now_iso as _now_iso  # noqa: PLC0415
        now = _now_iso()

    try:
        free_bytes = free_bytes_fn()
    except Exception:
        # The read itself failed — unknown, named once per episode, never ok.
        free_bytes = None
    watermark = classify(free_bytes)

    try:
        prev = read_state_fn(STREAM) or {}
    except Exception:
        prev = {}
    prev_watermark = prev.get("watermark")

    # An episode is a run of ticks carrying the SAME watermark name. Any name
    # change is an edge: ok→low opens an episode (log once), low→ok closes one
    # (recovery line, latch re-arms), warn→refuse is a NEW named condition —
    # it logs again because "it is getting worse and will soon refuse" is
    # information the first WARN did not carry.
    low = ("warn", "refuse", "unknown")
    if watermark == prev_watermark:
        since = prev.get("watermark_since")          # episode continues
    else:
        since = now
        if watermark in low:
            if free_bytes is None:
                log_fn(f"DISK UNKNOWN: free-space read FAILED on "
                       f"{DATA_VOLUME_PATH} — 'unknown' is not 'ok'", "WARN")
            elif watermark == "refuse":
                log_fn(f"DISK REFUSE watermark: data volume {DATA_VOLUME_PATH} "
                       f"at {_fmt_gb(free_bytes)} free "
                       f"(<{_fmt_gb(REFUSE_FREE_BYTES)}) — dispatcher refuses "
                       "new card starts", "WARN")
            else:
                log_fn(f"DISK WARN watermark: data volume {DATA_VOLUME_PATH} "
                       f"at {_fmt_gb(free_bytes)} free "
                       f"(<{_fmt_gb(WARN_FREE_BYTES)}); refusal starts at "
                       f"{_fmt_gb(REFUSE_FREE_BYTES)}", "WARN")
        elif prev_watermark in low:
            # ok after a low episode: a clean recovery, named and logged once.
            log_fn(f"disk volume recovered: {_fmt_gb(free_bytes)} free "
                   f"(>= warn watermark {_fmt_gb(WARN_FREE_BYTES)}); "
                   f"{prev_watermark} episode closed", "INFO")

    entry = _verdict(watermark, free_bytes, since)
    try:
        write_state_fn(STREAM, entry)
    except Exception as e:
        # A stamp write that fails (on a full volume, plausibly!) must not
        # take the tick down — the verdict still returns to the caller.
        log_fn(f"disk check: state write failed ({e})", "WARN")
    return entry
