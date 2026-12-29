"""Reporting self-audit (RT-1, t_b6345dfc — REPORTING-TRUTH family).

A check that cannot see must never be read as a clean result. Any doctor
row or status stream whose verdict is UNVERIFIABLE / UNCHECKED / unknown,
or whose stamp is stale, becomes — after N consecutive blind passes — a
NAMED finding of its own::

    row <name> has not verified anything since <ts>: <reason>

This module is the audit CORE: it is pure with respect to sources. An
OBSERVER surface (``hscc status``, ``hscc verify``) turns its own inputs
into rows via :func:`rows_from_states` / :func:`rows_from_checks`, feeds
them to :func:`evaluate` with the counters persisted from the previous
WRITER's pass, renders the findings, and DISCARDS ``counters_next`` — an
observer's read never mutates the ledger (SEND-BACK 1061: the RT-1c law
taken to its logical end; a sealed-home verify that wrote
``report-audit-counters.json`` is the red this law retired). The ONLY
writer is :func:`persist_pass`, run by the daemon cycle. The counter
file lives OUTSIDE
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

Count law (RT-1c, t_f6a159f8): a blind row advances its counter ONCE
PER NEW STAMP — the observed stamp is the row's identity, and a new one
means the daemon ran again and stayed blind, i.e. a real pass. Three
quick ``hscc status`` reads of the SAME blind state are ONE observation,
never three: reading speed must not manufacture a finding. Rows whose
identity can NEVER change (never-stamped; stale with a frozen stamp)
advance once per elapsed cadence cycle instead (the row's interval from
the cadence map, :data:`_DEFAULT_CYCLE_S` for rows without one) — an
unwatched blind daemon cannot otherwise mature at all. Each increment
persists ``stamp`` + ``last_counted`` in the ledger entry; a legacy
entry without them counts at most once more, then pins. Rendering is
decoupled from counting: once ``misses >= N`` the finding is shown on
EVERY pass, advanced or not — an unread status cannot hide one.

Staleness limit is verify's per-stream rule, ONE formula:
``max(600, 2*interval + 90)``, widened to ``declared + 90`` for a stream
that declares a worst-case TICK DURATION (``daemon_ops
.declared_worst_cases()`` — AUDIT gateway-leak F5: the gateway_leak
drain+kickstart+verify sequence legally spends ~690 s before its tail
stamp). ``verify.check_daemon_streams`` is the SOT of that shape; the
same constants exist there as function-locals — verify deliberately
keeps them private, so they are restated here as module constants and
pinned equal in tests.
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
# values so the two cannot drift silently. _JITTER_S doubles as the
# margin over a stream's declared worst-case tick duration (F5) —
# verify's _limit_for adds the SAME one margin to the declared arm, and
# the equivalence is pinned behaviourally in the same test file.
_STALE_FLOOR_S = 600
_EXTRA_CYCLES = 2
_JITTER_S = 90

#: Count-law floor: a row with no cadence interval (an ad-hoc
#: ``rows_from_checks`` surface, a classify one-off) still advances at
#: most once per this many seconds when its stamp identity cannot move.
_DEFAULT_CYCLE_S = 600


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


def classify(state, *, stream, now, stale_after_s=None, cycle_s=None):
    """One stream-state dict (or None when no stamp exists) → one audit row.

    ``stale_after_s`` is this stream's staleness limit; None means the
    caller has no cadence for it and the flat :data:`_STALE_FLOOR_S`
    applies (verify's fallback for streams outside the cadence map).
    ``cycle_s`` is the stream's cadence interval — pure count-law
    metadata (RT-1c): how often a NEW blind stamp is legitimate, hence
    the minimum spacing between advances for a row whose identity
    cannot move. Never raises: a malformed stamp is a blind row, never
    a crash.
    """
    now = now or datetime.now(timezone.utc)
    name = str(stream)

    def row(status, verified_at, reason):
        return {"name": name, "status": status, "verified_at": verified_at,
                "reason": reason, "cycle_s": cycle_s}

    if not isinstance(state, dict):
        return row(UNCHECKED, None, "no stamp has ever been written")
    ts = _parse_ts(state.get("timestamp"))
    if ts is None:
        return row(UNCHECKED, None, "stamp carries no readable timestamp")
    limit = stale_after_s if stale_after_s else _STALE_FLOOR_S
    age = (now - ts).total_seconds()
    if age > limit:
        return row(STALE, _stamp_display(ts),
                   f"stamp is {int(age)}s old (limit {int(limit)}s)")
    ok = state.get("ok")
    if ok is True or ok is False:
        return row(VERIFIED, _stamp_display(ts), None)
    if ok is None:
        reason = _blind_detail(state) or "last check reported ok=None (could not verify)"
        return row(UNVERIFIABLE, _stamp_display(ts), reason)
    return row(UNKNOWN, _stamp_display(ts),
               f"ok={ok!r} is not a recognised verdict")


def rows_from_states(states, *, now=None, intervals=None,
                     declared_worst_cases=None):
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

    A stream that declares a worst-case TICK DURATION
    (``daemon_ops.declared_worst_cases()``, AUDIT gateway-leak F5) gets
    verify's widened limit — the same ``declared + _JITTER_S`` arm,
    defaulting to the live registry and injectable for tests — so this
    audit and ``verify.check_daemon_streams`` cannot disagree about
    whether a guard mid-drain is stale.
    """
    if intervals is None:
        try:
            from .daemon_ops import PERIODIC_INTERVALS
            intervals = dict(PERIODIC_INTERVALS)
        except Exception:
            intervals = {}
    if declared_worst_cases is None:
        try:
            from .daemon_ops import declared_worst_cases as _dw
            declared_worst_cases = dict(_dw())
        except Exception:
            declared_worst_cases = {}
    now = now or datetime.now(timezone.utc)
    states = states or {}
    rows = []
    for name in sorted(intervals):
        limit = None
        interval = intervals.get(name)
        has_interval = (isinstance(interval, (int, float))
                        and not isinstance(interval, bool)
                        and interval > 0)
        if has_interval:
            limit = max(_STALE_FLOOR_S, _EXTRA_CYCLES * interval + _JITTER_S)
        declared = declared_worst_cases.get(name)
        if (isinstance(declared, (int, float))
                and not isinstance(declared, bool) and declared > 0):
            # verify._limit_for's declared arm, mirrored EXACTLY: the
            # declaration only widens, and the one jitter margin is shared.
            limit = max(limit or 0, declared + _JITTER_S)
        rows.append(classify(states.get(name), stream=name, now=now,
                             stale_after_s=limit,
                             cycle_s=interval if has_interval else None))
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
                     # No cadence for an ad-hoc check run: the count-law
                     # gate falls back to _DEFAULT_CYCLE_S (RT-1c).
                     "cycle_s": None,
                     "reason": reason or (
                         "check could not verify" if status == UNVERIFIABLE
                         else f"ok={ok!r} is not a recognised verdict")})
    return rows


# ── the audit itself ──────────────────────────────────────────────────

def _row_stamp(row):
    """The row's identity for the count law: its observed stamp, or None
    when none exists (never-stamped / unreadable / fresh check runs)."""
    stamp = row.get("verified_at")
    return stamp if isinstance(stamp, str) and stamp else None


def _advance_gate_s(row):
    """Minimum seconds between advances for a row whose identity can't
    move: its cadence interval, else the documented 600 s floor."""
    cycle = row.get("cycle_s")
    if isinstance(cycle, bool):
        return _DEFAULT_CYCLE_S
    if isinstance(cycle, (int, float)) and cycle == cycle and cycle > 0:
        return float(cycle)
    return _DEFAULT_CYCLE_S


def evaluate(rows, counters, *, threshold, now=None):
    """One audit pass: advance the blind counters, return the findings.

    ``counters`` maps row name → ``{"misses": int, "since": str,
    "reason": str, "stamp": str|None, "last_counted": str}`` from the
    previous pass. A VERIFIED row DELETES its entry (reset-on-verify).
    A blind row ADVANCES (count law, module docstring) only when its
    observed stamp differs from the last-counted one — a genuinely new
    blind pass — or a full cadence cycle has elapsed since its last
    advance (the arm for identity-frozen rows: never-stamped, stale).
    An advanced row keeps the FIRST ``since`` it was caught with — the
    finding says "since", so it names when the row last produced a real
    verdict, not when the audit first noticed — and re-stamps
    ``stamp``/``last_counted``. A row whose count sits at ``threshold``
    or above is a named finding on EVERY pass, advanced or not:
    rendering is decoupled from counting, so a quick re-read neither
    manufactures a count nor hides a matured finding. Returns
    ``(findings, counters_next)`` — the caller renders the findings and
    persists the counters. Never raises on junk rows: an unusable row
    is skipped, not trusted.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:  # stored stamps are tz-aware; keep the
        now = now.replace(tzinfo=timezone.utc)   # subtraction honest
    counters = counters if isinstance(counters, dict) else {}
    # Entries for rows NOT in this pass carry over untouched: "the caller
    # stopped showing me this row" is not evidence of a verified row, and
    # silently pruning would hand a blind row a fresh budget every time a
    # surface renders a subset.
    counters_next = {k: v for k, v in counters.items()
                     if isinstance(v, dict)}
    findings = []
    limit = max(_THRESHOLD_FLOOR, int(threshold))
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
        row_stamp = _row_stamp(row)
        if isinstance(prev, dict) and not _counts(prev, row_stamp, now, row):
            # Same identity, inside the gate: NO advance — but a matured
            # finding still renders off the untouched entry.
            if prev_misses >= limit:
                since = prev_since or "never"
                reason = str(prev.get("reason") or status)
                findings.append({
                    "name": name, "misses": prev_misses,
                    "since": since, "reason": reason,
                    "text": (f"row {name} has not verified anything since "
                             f"{since}: {reason}"),
                })
            continue
        since = prev_since or row.get("verified_at") or "never"
        misses = prev_misses + 1
        counters_next[name] = {
            "misses": misses,
            "since": since,
            "reason": str(row.get("reason") or status),
            "stamp": row_stamp,
            "last_counted": now.isoformat(),
        }
        if misses >= limit:
            entry = counters_next[name]
            findings.append({
                "name": name, "misses": misses,
                "since": entry["since"], "reason": entry["reason"],
                "text": (f"row {name} has not verified anything since "
                         f"{entry['since']}: {entry['reason']}"),
            })
    findings.sort(key=lambda f: f["name"])
    return findings, counters_next


def _counts(prev, row_stamp, now, row):
    """May this blind observation ADVANCE the counter?

    * prev stamp differs from the observed one → a NEW blind pass (the
      daemon ran again blind). Counts.
    * prev carries no ``stamp``/``last_counted`` at all (an entry the
      pre-RT-1c code wrote) → counts EXACTLY once more; this very pass
      persists the keys, so the gate bites from here on.
    * identity unchanged → counts only after a full cadence cycle has
      elapsed since the last advance (identity-frozen rows —
      never-stamped, stale — mature no faster and no slower).
    """
    def as_stamp(value):
        return value if isinstance(value, str) and value else None

    if as_stamp(prev.get("stamp")) != row_stamp:
        return True
    prev_last = _parse_ts(prev.get("last_counted"))
    if prev_last is None:
        return True  # legacy entry: converge once, then pin
    return (now - prev_last).total_seconds() >= _advance_gate_s(row)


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


def persist_pass(states, *, now=None) -> bool:
    """One DAEMON-cycle audit pass: advance the ledger for these stream
    states, persist it, report whether the write landed.

    THE ONLY WRITER of the counters file (SEND-BACK 1061 law, module
    docstring): the daemon is the one process that both WITNESSES the
    streams — it writes their stamps — and may therefore count the blind
    passes. Observer surfaces (``hscc status`` / ``hscc verify``)
    evaluate the same core IN MEMORY and render without saving, so a
    matured finding still renders from the persisted ledger unchanged
    (rendering is decoupled from counting in :func:`evaluate`).

    ``states`` is the ``read_all_states()`` mapping; the daemon loop and
    the tests own that read (one read path, the state SOT). Returns the
    :func:`save_counters` bool — a False means counts restart next
    pass, which the daemon loop names on its own log; never raises
    (``evaluate``/``load_*`` are swallow-by-contract).
    """
    rows = rows_from_states(states, now=now)
    _, counters_next = evaluate(rows, load_counters(),
                                threshold=load_config(), now=now)
    return save_counters(counters_next)


def save_counters(counters, path=None) -> bool:
    """Persist the counters atomically (tmp + os.replace, same dir).

    Swallows ``OSError`` and returns False: these counters are a
    diagnostic budget, not a promise to the operator — the finding text
    was already printed this pass, and status must keep rendering on a
    read-only or failing disk. That contract starts at the mkstemp: a
    MISSING parent directory (fresh machine, sealed test home —
    RT-1b/t_7c31ea22 pinned) is an OSError like any other, not a crash.
    """
    target = _resolve(path or COUNTERS_PATH)
    folder = os.path.dirname(target) or "."
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".report-audit-",
                                   suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(counters, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        return True
    except OSError:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False
