"""Reporting self-audit (RT-1, t_b6345dfc — REPORTING-TRUTH family).

A check that cannot see must never be read as a clean result. Any doctor
row or status stream whose verdict is UNVERIFIABLE / UNCHECKED / unknown,
or whose stamp is stale, becomes — after N consecutive blind passes — a
NAMED finding of its own::

    row <name> has not verified anything since <ts>: <reason>

This module is the audit CORE: it is pure with respect to sources. A
caller (``hscc status`` today; the fleet-check wiring is a follow-up card)
turns its own inputs into rows via :func:`rows_from_states` /
:func:`rows_from_checks`, feeds them to :func:`evaluate` with the
counters persisted from the previous pass, renders the findings, and
saves the counters back. The counter file lives OUTSIDE
``~/.hscc/state/`` on purpose: it is a surface-local record, not a
periodic stream, and ``verify.check_daemon_streams`` sweeps ``state/``
by listing it (see the ``hscc-new-state-file`` doctrine).

The N (``threshold_runs``) is operator-configurable through
``~/.hscc/report-audit.json`` (``{"threshold_runs": 3}``), floors at 1,
and anything unreadable/junk resolves to the documented default of 3.

Verdict law:
* ``ok is True``  — the check saw a healthy thing. VERIFIED.
* ``ok is False`` — the check saw a FAILING thing. It DID verify
  something (the failure); that is a normal red finding elsewhere, never
  a blind row here.
* ``ok is None``  — the check ran and could not tell. UNVERIFIABLE.
* ``ok`` any other value (missing/junk) — UNKNOWN verdict.
* no stamp at all — UNCHECKED.
* stamp older than the stream's staleness limit — STALE, whatever it
  says: a stamp nobody refreshed proves nothing.

Staleness limit is verify's per-stream rule, ONE formula:
``max(600, 2*interval + 90)`` (``verify.check_daemon_streams`` is the SOT
of that shape; the same constants exist there as function-locals —
verify deliberately keeps them private, so they are restated here as
module constants and pinned equal in tests).
"""

import json
import os
import tempfile
from datetime import datetime, timezone

# Root resolved at import like every other ~/.hscc consumer; every read
# and write takes an explicit path/seam (never an env override — a file
# is read by other processes; the cron_watchers.py lesson).
HSCC_DIR = os.path.expanduser("~/.hscc")
COUNTERS_PATH = os.path.join(HSCC_DIR, "report-audit-counters.json")
CONFIG_PATH = os.path.join(HSCC_DIR, "report-audit.json")

#: Operator config. ``threshold_runs`` is N: how many CONSECUTIVE blind
#: passes a row may accumulate before it earns a named finding. 1 means
#: "surface it on the very first blind pass"; 3 (the default) means a
#: transient one-or-two-pass blind spot stays noise and a persistent one
#: is named. Resets to zero the moment the row verifies anything
#: (reset-on-verify is pinned in tests).
CONFIG_DEFAULTS = {"threshold_runs": 3}
_THRESHOLD_FLOOR = 1

# Row-status vocabulary. BLIND members count toward N; VERIFIED resets.
VERIFIED = "verified"
UNVERIFIABLE = "unverifiable"
UNCHECKED = "unchecked"
UNKNOWN = "unknown"
STALE = "stale"
BLIND_STATUSES = (UNVERIFIABLE, UNCHECKED, UNKNOWN, STALE)

# Staleness constants — mirrors of verify.check_daemon_streams'
# function-local (_EXTRA_CYCLES=2, _JITTER_S=90) and flat max_age_s=600
# fallback. test_report_audit pins them equal to verify's documented
# values so the two cannot drift silently.
_STALE_FLOOR_S = 600
_EXTRA_CYCLES = 2
_JITTER_S = 90


def _resolve(path):
    return os.path.expanduser(str(path))


# ── config ────────────────────────────────────────────────────────────

def load_config(path=None) -> int:
    """The audit's N (threshold_runs), merged over the documented default.

    Absent/unreadable/non-object file or a junk value resolves to the
    default (3); a numeric value below the floor of 1 clamps up. Same
    fail-to-defaults shape as ``orch_waker.load_config``.
    """
    n = CONFIG_DEFAULTS["threshold_runs"]
    try:
        with open(_resolve(path or CONFIG_PATH)) as f:
            doc = json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return n
    except (OSError, ValueError):
        return n
    if isinstance(doc, dict):
        raw = doc.get("threshold_runs", n)
        if isinstance(raw, bool):
            return n
        if isinstance(raw, (int, float)) and raw == raw:  # reject NaN
            n = int(raw)
    return max(_THRESHOLD_FLOOR, n)


# ── row builders ──────────────────────────────────────────────────────

def _parse_ts(value):
    """Parse a state timestamp; None when missing/unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _stamp_display(ts):
    """Stamp ts in the 19-char form `hscc status` already prints."""
    return ts.isoformat()[:19] if ts else None


def _blind_detail(state):
    """The check's own words, when it left any, as the finding reason."""
    for key in ("reason", "detail", "message"):
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def classify(state, *, stream, now, stale_after_s=None):
    """One stream-state dict (or None when no stamp exists) → one audit row.

    ``stale_after_s`` is this stream's staleness limit; None means the
    caller has no cadence for it and the flat :data:`_STALE_FLOOR_S`
    applies (verify's fallback for streams outside the cadence map).
    Never raises: a malformed stamp is a blind row, never a crash.
    """
    now = now or datetime.now(timezone.utc)
    name = str(stream)
    if not isinstance(state, dict):
        return {"name": name, "status": UNCHECKED, "verified_at": None,
                "reason": "no stamp has ever been written"}
    ts = _parse_ts(state.get("timestamp"))
    if ts is None:
        return {"name": name, "status": UNCHECKED, "verified_at": None,
                "reason": "stamp carries no readable timestamp"}
    limit = stale_after_s if stale_after_s else _STALE_FLOOR_S
    age = (now - ts).total_seconds()
    if age > limit:
        return {"name": name, "status": STALE,
                "verified_at": _stamp_display(ts),
                "reason": f"stamp is {int(age)}s old (limit {int(limit)}s)"}
    ok = state.get("ok")
    if ok is True or ok is False:
        return {"name": name, "status": VERIFIED,
                "verified_at": _stamp_display(ts),
                "reason": None}
    if ok is None:
        reason = _blind_detail(state) or "last check reported ok=None (could not verify)"
        return {"name": name, "status": UNVERIFIABLE,
                "verified_at": _stamp_display(ts), "reason": reason}
    return {"name": name, "status": UNKNOWN,
            "verified_at": _stamp_display(ts),
            "reason": f"ok={ok!r} is not a recognised verdict"}


def rows_from_states(states, *, now=None, intervals=None):
    """Rows for every daemon stream from ``read_all_states()`` output.

    The audited set is EXACTLY the cadence map's streams — the daemon's
    own SOT, ``daemon_ops.PERIODIC_INTERVALS`` (wider than the table
    ``hscc status`` displays, because the reporting-truth rule is not
    scoped to the displayed subset). Files that are STAMPED but not in the
    map are deliberately NOT judged: the state dir is shared with
    non-stream writers (launch records, token ledgers, cron-watcher
    stamps — the exact set ``verify._non_stream_state_names`` excludes,
    per the t_a3636f8f false-red lesson), and a record that never refreshes
    can only ever answer "stale". Those files belong to other verdicts,
    not to this audit.
    """
    if intervals is None:
        try:
            from .daemon_ops import PERIODIC_INTERVALS
            intervals = dict(PERIODIC_INTERVALS)
        except Exception:
            intervals = {}
    now = now or datetime.now(timezone.utc)
    states = states or {}
    rows = []
    for name in sorted(intervals):
        limit = None
        interval = intervals.get(name)
        if isinstance(interval, (int, float)) and interval > 0:
            limit = max(_STALE_FLOOR_S, _EXTRA_CYCLES * interval + _JITTER_S)
        rows.append(classify(states.get(name), stream=name, now=now,
                             stale_after_s=limit))
    return rows


def rows_from_checks(checks, *, surface):
    """Rows for verify/doctor-shaped checks: ``{name, ok, detail}`` dicts.

    A fresh check run re-stamps every row, so no staleness applies here;
    this is the adapter the fleet-check wiring (follow-up card) feeds to
    the same :func:`evaluate`. ``surface`` namespaces the row names so a
    verify check and a daemon stream that share a name do not share a
    blind-run budget.
    """
    rows = []
    for check in checks or []:
        if not isinstance(check, dict):
            continue
        name = str(check.get("name", "?"))
        ok = check.get("ok")
        detail = check.get("detail")
        reason = None
        if isinstance(detail, str) and detail.strip():
            reason = detail.strip()
        if ok is True or ok is False:
            status = VERIFIED
        elif ok is None:
            status = UNVERIFIABLE
        else:
            status = UNKNOWN
        rows.append({"name": f"{surface}/{name}", "status": status,
                     "verified_at": None,
                     "reason": reason or (
                         "check could not verify" if status == UNVERIFIABLE
                         else f"ok={ok!r} is not a recognised verdict")})
    return rows


# ── the audit itself ──────────────────────────────────────────────────

def evaluate(rows, counters, *, threshold, now=None):
    """One audit pass: advance the blind counters, return the findings.

    ``counters`` maps row name → ``{"misses": int, "since": str,
    "reason": str}`` from the previous pass. A VERIFIED row DELETES its
    entry (reset-on-verify). A blind row increments its miss count and
    keeps the FIRST ``since`` it was caught with — the finding says
    "since", so it names when the row last produced a real verdict, not
    when the audit first noticed. A row becomes a named finding once its
    count reaches ``threshold``, and keeps re-finding on every pass
    after that until it verifies. Returns ``(findings, counters_next)``
    — the caller renders the findings and persists the counters. Never
    raises on junk rows: an unusable row is skipped, not trusted.
    """
    now = now or datetime.now(timezone.utc)
    counters = counters if isinstance(counters, dict) else {}
    # Entries for rows NOT in this pass carry over untouched: "the caller
    # stopped showing me this row" is not evidence of a verified row, and
    # silently pruning would hand a blind row a fresh budget every time a
    # surface renders a subset.
    counters_next = {k: v for k, v in counters.items()
                     if isinstance(v, dict)}
    findings = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        status = row.get("status")
        if not isinstance(name, str) or not name:
            continue
        if status == VERIFIED:
            # reset-on-verify: an entry that existed is GONE from this pass.
            counters_next.pop(name, None)
            continue
        if status not in BLIND_STATUSES:
            continue  # unrecognised status: not a row we can adjudicate
        prev = counters.get(name)
        if not isinstance(prev, dict):
            prev_misses = 0
            prev_since = None
        else:
            try:
                prev_misses = int(prev.get("misses", 0))
            except (TypeError, ValueError):
                prev_misses = 0
            prev_since = prev.get("since")
            if not isinstance(prev_since, str):
                prev_since = None
        since = prev_since or row.get("verified_at") or "never"
        misses = prev_misses + 1
        counters_next[name] = {
            "misses": misses,
            "since": since,
            "reason": str(row.get("reason") or status),
        }
        if misses >= max(_THRESHOLD_FLOOR, int(threshold)):
            entry = counters_next[name]
            findings.append({
                "name": name, "misses": misses,
                "since": entry["since"], "reason": entry["reason"],
                "text": (f"row {name} has not verified anything since "
                         f"{entry['since']}: {entry['reason']}"),
            })
    findings.sort(key=lambda f: f["name"])
    return findings, counters_next


# ── counter persistence ───────────────────────────────────────────────

def load_counters(path=None) -> dict:
    """The blind-run counters from disk. Missing file → {}; malformed → {}.

    Deliberate swallow (both shapes): a lost or corrupt counter file
    costs at most re-counting from zero, and the status surface must
    never go down because a diagnostic record is unreadable.
    """
    try:
        with open(_resolve(path or COUNTERS_PATH)) as f:
            doc = json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def save_counters(counters, path=None) -> bool:
    """Persist the counters atomically (tmp + os.replace, same dir).

    Swallows ``OSError`` and returns False: these counters are a
    diagnostic budget, not a promise to the operator — the finding text
    was already printed this pass, and status must keep rendering on a
    read-only or failing disk.
    """
    target = _resolve(path or COUNTERS_PATH)
    folder = os.path.dirname(target) or "."
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".report-audit-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(counters, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
