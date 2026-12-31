"""GPU LOW-POWER WEDGE detector (t_4b4460ef, incident class 2026-12-24).

THE INCIDENT CLASS. Two nodes sat with the GB10 stuck in its low-power state
for at least SEVEN DAYS — one pinned near 513 MHz at 12 W, the other near
800 MHz at 14 W, where a healthy part runs ~2180 MHz at 28-45 W under load.
EVERY stream said OK the whole time, because every existing stream asks a
question the wedge still answers: units answer, jobs queue, serving responds —
just slowly, forever. The evidence sat in ``~/.hscc/metrics/history.db``,
table ``host_rollup``, the entire time: utilisation high, clock low, minute
after minute after minute. Nothing ever looked at it.

THE RULE (the reviewer's order, 2026-12-24), evaluated per host over the
tier-1 (1-minute) rollups the metrics_history stream already writes:

    gpu_util_pct > 80  AND  gpu_clock_mhz < 1500

sustained for a CONTIGUOUS window of at least 10 minutes. "Contiguous" is
load-bearing the same way proxy_stall's "continuous confirmed-idle" is: a
missing minute (the node did not answer) or an unreported reading (``None``)
BREAKS the window — the 10 minutes must be confirmed by consecutive stored
minutes, not inferred across a gap. The two thresholds are strict as ordered:
80.0 exactly is not > 80, 1500.0 exactly is not < 1500.

THE NAMED CONDITION ``gpu-low-power-wedge`` lands on two surfaces, both per
node:

* the stream's own state stamp — ``ok=False`` with ``wedged: [hosts]`` while
  an episode is confirmed active, so ``hscc status`` / verify see the wedge
  as a stream verdict, not a log line; and
* the persistent alert feed (``alerts.post_alert``), keyed
  ``gpu-low-power-wedge/<host>`` with ``node=<host>`` so the node-pause
  suppression applies (a parked node's wedge is an instruction, not a fault)
  and the per-key dedupe is a second latch under this module's own.

LATCHED BY DESIGN: one alert per node per episode, never per-sample spam.
The episode ENDS — and the latch clears — when a stored row shows the AND no
longer holds (the clock recovered, or utilisation dropped); the next episode
then alerts afresh. Latches live in the stream's own state file, so a daemon
restart mid-episode neither re-alerts nor forgets.

READ-ONLY DETECTION, BY ORDER. No restart, no relaunch, no action of any
kind: remediation of a wedged part is a human decision. The only writes this
module performs are its stream stamp and the alert post.

FAIL-OPEN DOCTRINE (``proxy_stall`` precedent): an unexpected exception
inside the tick is a detector bug, and a detector bug must not flip the
fleet red — it logs, stamps a NAMED degradation with ``ok=True``, and the
loop keeps ticking. Absent history (the metrics store not written yet) is the
same honest non-verdict, stamped ``history: "absent"``.

DAEMON LOOP: the tick is built as a stream body (stamps ``ok`` +
``last_check`` on EVERY path, never raises), ready to register in
``daemon_ops.PERIODIC_INTERVALS`` + ``CHECKS`` at a 60 s cadence — that
registration is a separate change on purpose (this card ships the detector
and its fixture tests standalone). At 60 s the 10-minute window resolves
within a minute of closing.
"""

from __future__ import annotations

import os
import time

from . import guard_env
from .daemon_ops import log
from .metrics_history import TIER1_BUCKET_S, TIER1_WINDOW_S
from .state import now_iso

#: Stream / state-file name (snake, like every other state stamp).
STREAM = "gpu_low_power_wedge"
#: The NAMED condition, spelled exactly as ordered — the alert-key prefix and
#: the ``condition`` field every surface shows.
CONDITION = "gpu-low-power-wedge"

#: Utilisation strictly ABOVE this, and clock strictly BELOW this, hold the
#: wedge signature (healthy under load is ~2180 MHz; the wedged parts measured
#: ~513 and ~800 MHz). Defaults as ordered; each is retunable via its
#: HSCC_ setting (documented in docs/ops/daemon-config.md).
UTIL_GT = guard_env.read_float("HSCC_GPU_WEDGE_UTIL_GT", 80.0)
CLOCK_LT = guard_env.read_float("HSCC_GPU_WEDGE_CLOCK_LT", 1500.0)
#: The AND must hold across a contiguous window of at least this many
#: seconds (default 600 = 10 min, retunable via HSCC_GPU_WEDGE_SUSTAIN_S).
SUSTAIN_S = guard_env.read_float("HSCC_GPU_WEDGE_SUSTAIN_S", 600.0)

#: How far back one tick reads: tier 1's own retention window (24 h) — the
#: detector never asks the store for more than the store keeps.
LOOKBACK_S = TIER1_WINDOW_S

WEDGE, CLEAR, UNKNOWN = "wedge", "clear", "unknown"

#: THE FIX, verbatim on every surface (t_b3264d8c's content requirement).
#: A wedged part does NOT recover on a reboot — the advice is part of the
#: alert, not an afterthought, so it lives HERE and every surface quotes it.
REMEDY = ("Fix is to shut down, pull the power for a minute — a reboot is NOT "
          "enough, per community reports.")


def _fmt(v) -> str:
    """"513", "12.4" — display digits for a measured value; "?" when absent.

    A measurement the node never reported renders as ``?``, never as ``0``:
    a fabricated 0 W on the alert line would read as "idle", which is the
    exact misreading this whole condition exists to prevent.
    """
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return "?"


def wedge_message(host: str, m: dict) -> str:
    """THE wording for one wedged node — identical on every surface (p1/p2/p3).

    Plain text; a Rich caller passes an ``esc()``-ed host and escapes nothing
    else (the rest of the line is static). ``m`` is one ``measured`` entry
    from the stamp (``clock_mhz``/``power_w``/``util_pct``/``window_min``);
    absent fields render as ``?``.
    """
    return (f"{CONDITION}: {host} — clock {_fmt(m.get('clock_mhz'))} MHz @ "
            f"{_fmt(m.get('power_w'))} W under load, gpu_util "
            f"{_fmt(m.get('util_pct'))}% held {_fmt(m.get('window_min'))} min. "
            f"{REMEDY} Read-only detection — no automatic action was taken.")


def classify(row: dict) -> str:
    """One stored minute -> WEDGE / CLEAR / UNKNOWN, the two thresholds only.

    ``UNKNOWN`` is a FIRST-CLASS answer, not a zero: an unreported field is the
    recorder's "not reported", and counting it toward either verdict would
    invent data the node never gave (the same rule ``metrics_history._num``
    keeps on the write side).
    """
    util, clock = row.get("gpu_util_pct"), row.get("gpu_clock_mhz")
    if util is None or clock is None:
        return UNKNOWN
    try:
        util, clock = float(util), float(clock)
    except (TypeError, ValueError):
        return UNKNOWN
    return WEDGE if (util > UTIL_GT and clock < CLOCK_LT) else CLEAR


def _runs(rows: list, bucket_s: int) -> list:
    """Maximal runs of IDENTICAL class at EXACT bucket spacing.

    A spacing break (a minute the node did not answer) starts a new run even
    when the class repeats — the window must be contiguous in TIME, not merely
    in verdict.
    """
    runs: list = []
    cur: list = []
    for r in rows:
        if cur and (r["ts"] - cur[-1]["ts"] != bucket_s
                    or classify(r) != classify(cur[-1])):
            runs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        runs.append(cur)
    return runs


def _measure(run: dict, hrows: list) -> dict:
    """The MEASURED numbers behind one confirmed run — what the surfaces show.

    Averages over the run's own stored minutes (the SAME rows that made the
    verdict, so the alert never quotes a number the detector did not use).
    ``window_min`` is the run's full span in whole minutes. Unreported fields
    stay ``None`` — the display seam turns those into ``?``.
    """
    def avg(key):
        vals = []
        for r in hrows:
            if run["since_ts"] <= r["ts"] <= run["until_ts"]:
                v = r.get(key)
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    pass
        return round(sum(vals) / len(vals), 1) if vals else None

    return {"clock_mhz": avg("gpu_clock_mhz"), "power_w": avg("gpu_power_w"),
            "util_pct": avg("gpu_util_pct"),
            "window_min": int(run["span_s"] // 60)}


def tail_wedge_run(rows: list, bucket_s: int = TIER1_BUCKET_S):
    """The TAIL run if it is a wedged one -> ``{since_ts, until_ts, span_s}``.

    A run's span counts the WHOLE last bucket (rows are minute averages, so 10
    consecutive 1-minute rows cover 600 s, not 540). Returns None when the
    tail is not a WEDGE run — "watching" vs "clear" is the caller's reading.
    """
    rows = sorted((r for r in rows if r.get("ts") is not None),
                  key=lambda r: r["ts"])
    if not rows:
        return None
    tail = _runs(rows, bucket_s)[-1]
    if classify(tail[0]) != WEDGE:
        return None
    return {"since_ts": tail[0]["ts"], "until_ts": tail[-1]["ts"],
            "span_s": (tail[-1]["ts"] - tail[0]["ts"]) + bucket_s}


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _episode_over(ent: dict, hrows: list) -> bool:
    """True once a stored minute LATER than the latched episode's last wedged
    minute reports CLEAR. Missing minutes never satisfy it — no evidence is
    not recovery — but an UNKNOWN minute does not either; only the AND
    actually breaking, observed, ends an episode.
    """
    since = float(ent["wedge_until_ts"])
    return any(r["ts"] > since and classify(r) == CLEAR for r in hrows)


def _default_host_rows(hscc_dir, since):
    """Tier-1 host rows from the ONE metrics store, or None when it is absent.

    Reads through ``metrics_history.MetricsStore`` — the store's own reader —
    rather than a second SQL path. An absent file is not an error: it means
    the metrics_history stream has written nothing yet, which the stamp
    reports as ``history: "absent"`` instead of an invented verdict.
    """
    from . import metrics_history
    path = metrics_history.db_path(hscc_dir)
    if not os.path.exists(path):
        return None
    store = metrics_history.MetricsStore(hscc_dir)
    try:
        return store.host_rows(1, since=since)
    finally:
        store.close()


def check_gpu_low_power_wedge(now=None, hscc_dir=None, host_rows_fn=None,
                              alerts_fn=None, write_state_fn=None,
                              read_state_fn=None):
    """One detector tick (a CHECKS-table stream body; 60 s is the intended SOT).

    Returns True unless a wedge is currently DECLARED (confirmed and not yet
    recovered) — the same "ok means no declared condition" contract the other
    health checks keep. Stamps the stream state on EVERY path.

    Injectable seams (fixture tests ONLY; no real store/alerts/state touched):
      * ``host_rows_fn(since)`` -> tier-1 rows | None (None = history absent)
      * ``alerts_fn(**kw)``     -> ``post_alert``-shaped dict
      * ``write_state_fn`` / ``read_state_fn`` — the stream-state pair
      * ``now`` — epoch seconds; the window math is all over STORED ``ts``
        values, so the only clock this tick needs is "when is now" for the
        read window and the latch's ``raised_ts``.
    """
    try:
        return _tick(now, hscc_dir, host_rows_fn, alerts_fn,
                     write_state_fn, read_state_fn)
    except Exception as exc:            # pragma: no cover - defensive
        # proxy_stall doctrine: a bug HERE must not flip the fleet red. The
        # stamp names the degradation so a broken detector is visible, not
        # silently green forever.
        log(f"GPU-wedge check: unexpected {type(exc).__name__}: {exc} — "
            "fail open (no alert)", "ERROR")
        try:
            wfn = write_state_fn or _default_write_state()
            wfn(STREAM, {"ok": True, "status": "detector-error",
                         "condition": CONDITION, "wedged": [], "watching": [],
                         "suppressed": [], "latched": {}, "measured": {},
                         "degradation": f"detector_error: {type(exc).__name__}",
                         "last_check": now_iso(),
                         "message": "detector error — fail open (no alert)"})
        except Exception:
            pass
        return True


def _default_write_state():
    from .state import write_state
    return write_state


def _tick(now, hscc_dir, host_rows_fn, alerts_fn, write_state_fn,
          read_state_fn):
    if write_state_fn is None:
        write_state_fn = _default_write_state()
    if read_state_fn is None:
        from .state import read_state
        read_state_fn = read_state
    if alerts_fn is None:
        from .alerts import post_alert
        alerts_fn = post_alert
    if host_rows_fn is None:
        host_rows_fn = lambda since: _default_host_rows(hscc_dir, since)
    if now is None:
        now = time.time()

    prior = read_state_fn(STREAM) or {}
    # Latches survive a restart via the state file — but only in the SHAPE
    # this writer emits; a hand-edited or older stamp yields {} (re-derive),
    # never a crash and never a half-trusted entry.
    latched = {str(h): v for h, v in (prior.get("latched") or {}).items()
               if isinstance(v, dict) and v.get("wedge_until_ts") is not None}

    def _stamp(status, ok, message, history="ok", degradation=None):
        write_state_fn(STREAM, {
            "ok": ok,
            "status": status,
            "condition": CONDITION,
            "wedged": wedged,
            "watching": watching,
            "suppressed": suppressed,
            "latched": latched,
            # Per-host measured numbers for the CURRENT wedged episodes
            # (t_b3264d8c): the surfaces render "513 MHz @ 12 W" straight from
            # the stamp, so no surface needs a second SQL reader.
            "measured": measured,
            "thresholds": {"util_gt": UTIL_GT, "clock_lt": CLOCK_LT,
                           "sustain_s": SUSTAIN_S},
            "history": history,
            "degradation": degradation,
            "last_check": now_iso(),
            "message": message,
        })

    wedged: list = []
    watching: list = []
    suppressed: list = []
    measured: dict = {}

    rows = host_rows_fn(now - LOOKBACK_S)
    if rows is None:
        # No history to read is a non-verdict, not an all-clear dressed up as
        # one — and not a fault either (metrics_history owns that stream's
        # own silence). Latches carry through untouched.
        _stamp("idle", True, "no metrics history yet — nothing to read",
               history="absent")
        return True

    by_host: dict = {}
    for r in rows:
        host = r.get("host")
        if host is None:
            continue
        by_host.setdefault(str(host), []).append(r)

    for host in sorted(by_host):
        hrows = sorted(by_host[host], key=lambda r: r["ts"])
        run = tail_wedge_run(hrows)

        # An episode is OVER once a STORED minute LATER than the episode's
        # last wedged minute shows the AND no longer holds. The boundary is
        # data-time, never tick-time: a row stored "before this tick's now"
        # is still evidence the episode ended, and a tick that was simply
        # down when the recovery minute passed must not strand the latch into
        # a phantom same-episode forever.
        ent = latched.get(host)
        if ent is not None and _episode_over(ent, hrows):
            del latched[host]
            log(f"GPU-wedge check: {CONDITION} CLEARED for {host} — a stored "
                f"minute after {_iso(float(ent['wedge_until_ts']))} shows the "
                "condition no longer holds")

        if run is not None and run["span_s"] >= SUSTAIN_S:
            # ── confirmed wedge episode ──
            # Measured every tick, latched or not: a 6-day episode's alert
            # line must show TODAY's numbers, not the ones it first raised on.
            measured[host] = _measure(run, hrows)
            if host in latched:
                wedged.append(host)      # latched: ONE alert per episode
                continue
            res = alerts_fn(
                title=f"{CONDITION}: {host}",
                body=(f"gpu_util > {UTIL_GT:g} AND gpu_clock < {CLOCK_LT:g} MHz "
                      f"held for {int(run['span_s'] // 60)} contiguous minutes "
                      f"({_iso(run['since_ts'])} .. {_iso(run['until_ts'])}). "
                      f"{REMEDY} Read-only detection — no automatic action "
                      "was taken."),
                level="critical",
                key=f"{CONDITION}/{host}",
                node=host,
            ) or {}
            reason = res.get("reason")
            if reason in ("created", "duplicate"):
                # duplicate = the feed already carries this exact alert
                # unack'd — the operator has it; same latch, no retry loop.
                latched[host] = {"since_ts": run["since_ts"],
                                 "wedge_until_ts": run["until_ts"],
                                 "raised_ts": now}
                wedged.append(host)
                log(f"GPU-wedge check: {CONDITION} DECLARED for {host} "
                    f"(window {int(run['span_s'] // 60)} min, gpu_util > "
                    f"{UTIL_GT:g} AND clock < {CLOCK_LT:g} MHz) — alert "
                    f"{reason}, latched until recovery")
            elif reason == "paused_node":
                # Parked: refuse left NO trace in the feed, so nothing is
                # latched — the post-resume tick alerts as if never tried.
                suppressed.append(host)
            else:
                # rate_limited_*: a delay, not a verdict — retry next tick.
                watching.append(host)
            continue

        # ── no confirmed episode at the tail ──
        if run is not None:
            # Wedge signature present, window not yet met: WATCHING, never
            # loud — this is what an episode's first 9 minutes look like.
            watching.append(host)

    ok = not wedged
    if wedged:
        message = (f"{CONDITION}: {', '.join(wedged)} — gpu_util > "
                   f"{UTIL_GT:g} AND gpu_clock < {CLOCK_LT:g} MHz sustained "
                   f">= {int(SUSTAIN_S // 60)} min (read-only detector)")
    elif watching:
        message = (f"{len(watching)} host(s) carrying the wedge signature "
                   "below the 10-minute window")
    else:
        message = "healthy — no host holds the wedge signature"
    _stamp("wedge" if wedged else ("watching" if watching else "healthy"),
           ok, message)
    return ok


# ── the SURFACE readers (t_b3264d8c) ───────────────────────────────────────
#
# `hscc status`, the monitor node views, and the doctor clock-cap row all
# quote this condition; they quote it through THESE functions, never by
# re-opening the metrics DB or re-deriving a verdict. One stamp, one
# wording, one measured source.

def read_wedge_state(read_state_fn=None):
    """This stream's stamp, or ``{}`` — the never-raising surface read.

    Render paths call it (status table, one monitor frame every 2 s, a
    doctor pass). An absent/corrupt/unreadable stamp means NO DECLARED
    CONDITION and is honestly ``{}`` — never a raise: a render surface
    must not wrap its own data read in exception ritual, and a missing
    stamp is the common case, not an error.
    """
    try:
        if read_state_fn is None:
            from .state import read_state
            read_state_fn = read_state
        st = read_state_fn(STREAM)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def wedge_fields(state) -> list:
    """Declared-wedge hosts of a stamp, in stamp order: ``[{host, …measured}]``.

    Pure and defensive against a hand-edited stamp (the same rule the tick
    applies to its own latches). A host without a ``measured`` entry still
    surfaces — declared-but-digitless is named with ``?`` values, never
    quietly dropped (the wedge itself is the signal; the digits are garnish).
    """
    if not isinstance(state, dict):
        return []
    measured = state.get("measured")
    measured = measured if isinstance(measured, dict) else {}
    out = []
    for host in state.get("wedged") or []:
        h = str(host)
        m = measured.get(h)
        out.append({"host": h, **(m if isinstance(m, dict) else {})})
    return out


def wedge_lines(state=None, *, read_state_fn=None, escape=None) -> list:
    """The named lines for every declared wedge — the wording of all surfaces.

    ``escape`` is applied to the HOST only (Rich callers pass
    ``rich.markup.escape``; plain-text callers pass nothing). Returns a list
    of strings, empty when there is nothing to say.
    """
    st = read_wedge_state(read_state_fn) if state is None else state
    lines = []
    for f in wedge_fields(st):
        host = f["host"]
        lines.append(wedge_message(escape(host) if escape else host, f))
    return lines
