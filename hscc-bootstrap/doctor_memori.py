"""Doctor coverage for the memori capture/recall pipeline (card t_b4d646e7).

One row, three measurements over one window (default 24 h), one verdict:

1. **facts written** — rows in ``memori_entity_fact`` whose ``date_created``
   falls inside the window (the store the augmentation path writes through
   ``local_augmentation.process``).
2. **augmentation runs** — the gateway-log lines the local augmentation
   logger emits: ``ok`` (``Local augmentation extracted N facts``),
   ``no-list`` (``No fact list in LLM response`` — a reply with no parseable
   JSON list stores NOTHING), and ``failed`` (LLM call / embedding faults).
3. **prefetch hit-rate** — the reviewer's counting: user turns in each
   Hermes ``state.db`` (``messages`` where ``role='user'`` and ``timestamp``
   inside the window) over which the auto-recall marker
   (``memori_byodb.PREFETCH_MARKER``, matched by its ASCII prefix) is present
   in ``api_content``. The marker is what ``prefetch()`` prepends to a turn's
   user message when recall landed something, so hits/turns is the share of
   turns that actually carried memories into context.

Every threshold missed is a NAMED finding in the detail — never a silent OK:

* ``memori store unreadable`` — no config, no DB, or a sqlite fault on the
  fact store: the capture question cannot be answered.
* ``memori capture stalled`` — fewer facts written in the window than
  ``min_facts_per_window`` (default 1). The 2026-06-13 capture cutoff went
  unnoticed for days precisely because nothing counted writes.
* ``augmentation failures`` — more failed runs than ``max_augment_failed``
  (default 0), with the newest failed line appended as the sample.
* ``prefetch hit-rate low`` — hits/turns below ``min_prefetch_hit_rate``
  (default 0.5), printed as a percentage on both sides.
* ``prefetch UNCHECKED`` — no user turns measurable in the window, or every
  state.db unreadable. Zero denominator is NOT a 100% hit-rate; claiming
  either would be the silent-OK this card exists to kill.
* ``state.db unreadable`` — named per file: the hit-rate denominator is then
  a partial one, and a partial denominator never prints as a clean rate
  alone.

A pause on the fleet legitimately produces a quiet window — that is what
the NAMED findings are for: each one says which measurement missed which
threshold, so a red row is information, not a mystery.

READ-ONLY discipline (the card's Live-DB rule): every sqlite handle opens as
a ``file:...?mode=ro`` URI with a 1 s busy timeout — the same door
``cards_live`` / ``doctor_orch_subs`` use — and no path in this module opens
a write handle, creates a directory, or logs. A doctor row is a read.

Inside a pytest process an uninjected call returns :func:`refused` — a suite
must not decide its assertions from the operator's live state.db, memori DB,
or gateway logs. Tests pass ``root=`` (a tmp fixture the suite created).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

try:  # deployed next to doctor.py; also importable as part of hscc-bootstrap
    import doctor_rows
except ImportError:  # pragma: no cover - import-shape fallback
    from . import doctor_rows  # type: ignore

CHECK_NAME = "memori (capture, augmentation, prefetch, last 24h)"

# ── measured surfaces ──────────────────────────────────────────────────────
#
# The marker/prefix strings below MIRROR the emitting modules:
#   memori_byodb/__init__.py          PREFETCH_MARKER (matched by ASCII prefix)
#   memori_byodb/local_augmentation.py  the three log statements
# A suite-level drift pin (tests/test_doctor_memori_t_b4d646e7.py) greps the
# source of those modules and fails if a string drifts from this table.
# Matching stays substring-based: the augmentation logger name carries a
# per-deploy hash (``memori_byodb__source_<hash>.local_augmentation``), so
# only the message tails are stable across installs.

PREFETCH_MARKER_PREFIX = "Memori BYODB auto-recall"

AUGMENT_MODULE = "local_augmentation:"  # logger-name tail
AUGMENT_OK = "Local augmentation extracted "
AUGMENT_NO_LIST = "No fact list in LLM response"
AUGMENT_FAILED = (
    "Local LLM augmentation failed",
    "LLM call failed",
    "Fact embedding failed",
    "Fact embedding returned an empty or short result",
)

#: agent.log + this many rotated files are scanned, newest first, and a file
#: whose lines all predate the window stops the walk (rotation is ordered).
AGENT_LOG_BASENAME = "agent.log"
AGENT_LOG_ROTATIONS = 3

#: ``2026-12-21 10:36:33,840 INFO <logger>: msg`` — hermes's log formatter.
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s")

# ── thresholds (all overridable via the `thresholds=` seam) ────────────────
THRESHOLD_DEFAULTS = {
    "window_hours": 24.0,
    "min_facts_per_window": 1,
    "max_augment_failed": 0,
    "min_prefetch_hit_rate": 0.5,
}


def resolve_thresholds(overrides: Optional[Mapping[str, Any]] = None) -> dict:
    """Thresholds merged over defaults — always COMPLETE, never raises.

    Only known keys are accepted; a non-numeric or NaN/inf value keeps the
    default (same coercion contract ``gateway_leak.load_config`` uses).
    """
    out = dict(THRESHOLD_DEFAULTS)
    for key, value in (overrides or {}).items():
        if key not in out:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            continue
        out[key] = value
    return out


# ── readers (every one READ-ONLY; sqlite via mode=ro URIs, 1 s timeout) ───

def memori_config(hermes_home: str | os.PathLike) -> dict | None:
    """The store config, or None when memori is NOT CONFIGURED at this home.

    ``db_path`` defaults to ``<hermes_home>/memori_byodb.db`` — matching
    ``memori_byodb._load_config``'s contract for the default home (a
    relocated install's config carries an explicit ``db_path``).
    """
    path = Path(hermes_home).expanduser() / "memori_byodb.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw.get("entity_id"):
        return None
    db = str(raw.get("db_path") or
             Path(hermes_home).expanduser() / "memori_byodb.db")
    return {"entity_id": str(raw["entity_id"]), "db_path": db}


def _ro_connect(path: str | os.PathLike) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    return conn


def _has_columns(conn: sqlite3.Connection, table: str,
                 columns: Sequence[str]) -> bool:
    have = {row["name"] for row in
            conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return table in {r[0] for r in
                     conn.execute("SELECT name FROM sqlite_master "
                                  "WHERE type='table'").fetchall()} \
        and all(col in have for col in columns)


def count_facts_since(db_path: str | os.PathLike,
                      cutoff_local: dt.datetime) -> int:
    """Facts whose ``date_created`` (local ``'YYYY-MM-DD HH:MM:SS'``) is at or
    after the cutoff. Raises sqlite3.Error on any read fault — the caller
    turns that into a named ``memori store unreadable`` finding, never a 0."""
    cutoff = cutoff_local.strftime("%Y-%m-%d %H:%M:%S")
    conn = _ro_connect(db_path)
    try:
        if not _has_columns(conn, "memori_entity_fact", ("date_created",)):
            raise sqlite3.OperationalError(
                "memori_entity_fact table missing from the fact store")
        return int(conn.execute(
            "SELECT count(*) FROM memori_entity_fact WHERE date_created >= ?",
            (cutoff,)).fetchone()[0])
    finally:
        conn.close()


def _parse_log_ts(line: str) -> Optional[float]:
    match = _LOG_TS_RE.match(line)
    if not match:
        return None
    try:
        return dt.datetime.strptime(
            match.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def scan_augmentation_logs(logs_dir: str | os.PathLike,
                           cutoff_epoch: float) -> dict:
    """ok / no_list / failed counts over the window, newest sample of a
    failed line included.

    Reads ``agent.log`` plus up to :data:`AGENT_LOG_ROTATIONS` rotated files;
    every line is individually windowed by its timestamp prefix, so a
    mis-ordered or oversized rotation can neither leak old lines into the
    window nor drop new ones.
    """
    counts = {"ok": 0, "no_list": 0, "failed": 0, "unreadable": 0,
              "sample_failed": ""}
    names = [AGENT_LOG_BASENAME] + [
        f"{AGENT_LOG_BASENAME}.{i}" for i in range(1, AGENT_LOG_ROTATIONS + 1)]
    for name in names:
        path = Path(logs_dir) / name
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if AUGMENT_MODULE not in line:
                        continue
                    ts = _parse_log_ts(line)
                    if ts is None:
                        continue  # continuation line or malformed prefix
                    if ts < cutoff_epoch:
                        continue
                    if AUGMENT_OK in line:
                        counts["ok"] += 1
                    elif AUGMENT_NO_LIST in line:
                        counts["no_list"] += 1
                    elif any(marker in line for marker in AUGMENT_FAILED):
                        counts["failed"] += 1
                        # Scanning newest file first: the first failure seen
                        # is the newest one.
                        if not counts["sample_failed"]:
                            counts["sample_failed"] = line.strip()[-240:]
        except OSError:
            counts["unreadable"] += 1
    if seen_ts and not counts["sample_failed"]:
        pass  # nothing to do; keeps the branch explicit for readers
    return counts


def state_db_paths(hermes_home: str | os.PathLike) -> list[str]:
    """Root home's state.db + every profile's, non-dot dirs only.

    Profile enumeration is delegated to ``skill_guard.discover_profiles`` —
    ``.deleted`` is a recycle dir whose trees would add phantom turns
    (fleet rule), and a failed enumeration is visible as an empty tail
    rather than a guess.
    """
    home = Path(hermes_home).expanduser()
    paths = []
    root_db = home / "state.db"
    if root_db.is_file():
        paths.append(str(root_db))
    try:
        import skill_guard
        profiles = skill_guard.discover_profiles(home)
    except Exception:  # noqa: BLE001 — enumeration failure shrinks the set, visibly
        profiles = []
    for _name, pdir in profiles:
        db = Path(pdir) / "state.db"
        if db.is_file():
            paths.append(str(db))
    return paths


def scan_prefetch_hits(db_paths: Sequence[str], cutoff_epoch: float,
                       marker_prefix: str) -> dict:
    """The reviewer's counting over every readable state.db.

    ``turns``  = user messages with ``timestamp >= cutoff`` (epoch seconds).
    ``hits``   = of those, the ones whose ``api_content`` carries the
                 auto-recall marker.
    A missing ``api_content`` column is a pre-1.0.2 schema — no markers were
    possible, so those stores contribute nothing and are not faults. A locked
    or corrupt DB is a NAMED fault (``unreadable``), because a partial
    denominator is not a clean rate.
    """
    tally = {"turns": 0, "hits": 0, "unreadable": [], "skipped_schema": 0}
    for path in db_paths:
        try:
            conn = _ro_connect(path)
        except sqlite3.Error:
            tally["unreadable"].append(os.path.basename(path))
            continue
        try:
            if not _has_columns(conn, "messages",
                                ("role", "timestamp", "api_content")):
                tally["skipped_schema"] += 1
                continue
            row = conn.execute(
                "SELECT count(*) AS turns, "
                " sum(CASE WHEN instr(api_content, ?) > 0 THEN 1 ELSE 0 END)"
                " AS hits "
                "FROM messages WHERE role = 'user' AND timestamp >= ?",
                (marker_prefix, cutoff_epoch)).fetchone()
            tally["turns"] += int(row["turns"] or 0)
            tally["hits"] += int(row["hits"] or 0)
        except sqlite3.Error:
            tally["unreadable"].append(os.path.basename(path))
        finally:
            conn.close()
    return tally


# ── verdict (pure over the measurements) ──────────────────────────────────

def scan_verdict(thresholds: Mapping[str, Any], config: Optional[Mapping],
                 facts: Optional[int], augment: Mapping[str, Any],
                 prefetch: Mapping[str, Any]) -> dict:
    """The row's Check dict from the four measurements. Every non-OK prints
    its NAMED findings with the numbers behind them."""
    window = thresholds["window_hours"]
    findings = []

    if config is None:
        return {
            "name": CHECK_NAME, "ok": True, "fatal": False,
            "detail": "memori is not configured at this home — no fact store "
                      "to audit (install it or set entity_id in "
                      "memori_byodb.json for this row to mean anything)",
            "fix": "",
        }

    if facts is None:
        findings.append("memori store unreadable: the fact store at "
                        f"{config['db_path']!r} could not be counted — the "
                        "facts-written measurement is UNCHECKED")
    else:
        if facts < thresholds["min_facts_per_window"]:
            findings.append(
                f"memori capture stalled: {facts} fact(s) written in the last "
                f"{window:g}h (threshold >= "
                f"{thresholds['min_facts_per_window']:g}) — turns may be "
                "running with no capture")

    failed = augment.get("failed", 0)
    if failed > thresholds["max_augment_failed"]:
        sample = augment.get("sample_failed") or ""
        findings.append(
            f"augmentation failures: {failed} failed run(s) in the last "
            f"{window:g}h (ok={augment.get('ok', 0)}, "
            f"no-list={augment.get('no_list', 0)}"
            + (f"); newest: {sample}" if sample else ""))
    if augment.get("unreadable"):
        findings.append(
            f"augmentation log unreadable ({augment['unreadable']} file(s)) — "
            "the augmentation counts are UNCHECKED, not zero")

    turns = prefetch.get("turns", 0)
    hits = prefetch.get("hits", 0)
    unreadable = prefetch.get("unreadable", [])
    rate = (hits / turns) if turns else None
    if unreadable:
        findings.append(
            "state.db unreadable: " + ", ".join(sorted(unreadable)) +
            f" — the hit-rate denominator is PARTIAL ({turns} turns counted)")
    if rate is None:
        findings.append(
            f"prefetch UNCHECKED: no user turns measurable in the last "
            f"{window:g}h across the state.db(s) read — a zero denominator "
            "is not a clean hit-rate")
    elif rate < thresholds["min_prefetch_hit_rate"]:
        findings.append(
            f"prefetch hit-rate low: {hits}/{turns} turns carried an "
            f"auto-recall block = {rate:.0%} (threshold >= "
            f"{thresholds['min_prefetch_hit_rate']:.0%})")

    counted = (f"{facts if facts is not None else '?'} fact(s) written, "
               f"augmentation ok={augment.get('ok', 0)} "
               f"no-list={augment.get('no_list', 0)} failed={failed}, "
               f"prefetch {hits}/{turns} turns"
               + (f" = {rate:.0%}" if rate is not None else "")
               + (f"; {prefetch.get('skipped_schema', 0)} state.db(s) on a "
                  "pre-marker schema"
                  if prefetch.get("skipped_schema") else ""))
    if findings:
        return {"name": CHECK_NAME, "ok": False, "fatal": False,
                "detail": f"{window:g}h — " + "; ".join(findings) +
                          f". Measured: {counted}",
                "fix": ("check the gateway log tail for "
                        "memori_byodb augmentation/recall errors; a capture "
                        "stall with turns running points at the augmentation "
                        "endpoint (HSCC_MEMORI_AUGMENT_URL), a 0/turns "
                        "hit-rate at recall (SDK errors surface as "
                        "'Memori BYODB prefetch skipped' at DEBUG level)")}
    return {"name": CHECK_NAME, "ok": True, "fatal": False,
            "detail": f"clean ({window:g}h): {counted}", "fix": ""}


# ── the row ────────────────────────────────────────────────────────────────

def refused() -> dict:
    """The in-suite refusal: an ERROR naming the seams, never a silent pass
    and never a read of the operator's live DBs or logs."""
    return {"name": CHECK_NAME, "ok": False, "fatal": False,
            "detail": "memori row refused inside a pytest process — its "
                      "inputs are the operator's live state.db, memori DB and "
                      "gateway log; inject the row via run_doctor("
                      "_memori_check=lambda: {...}) or call doctor_check("
                      "root=<tmp fixture>) against a fixture tree",
            "fix": "Tests build a tmp hermes home (memori_byodb.json + fact "
                   "store + agent.log + a state.db fixture) and pass root=."}


def doctor_check(hermes_home: Optional[str] = None, *,
                 root: Optional[str] = None,
                 now: Optional[float] = None,
                 thresholds: Optional[Mapping[str, Any]] = None) -> dict:
    """The row's verdict. ``hermes_home`` is what ``render_rows`` forwards for
    a row declaring it — the home whose ``memori_byodb.json``, ``logs/`` and
    ``state.db`` are audited (the gateway and hermes write all three under the
    home the process was launched with, so a handed root is a root a writer
    can reach — the budget-hook precedent, not the HOME-only daemon-state
    rows). ``root=`` is the same value under the name the pytest fence
    demands: an explicit fixture home; when it is absent inside a suite, the
    fence answers :func:`refused`."""
    if root is None and doctor_rows.under_pytest():
        return refused()
    home = root or hermes_home or os.environ.get("HERMES_HOME") \
        or os.path.expanduser("~/.hermes")
    cut = resolve_thresholds(thresholds)
    cutoff_epoch = (now if now is not None else dt.datetime.now().timestamp()) \
        - cut["window_hours"] * 3600.0
    cutoff_local = dt.datetime.fromtimestamp(cutoff_epoch)

    config = memori_config(home)
    facts: Optional[int] = None
    if config is not None:
        try:
            facts = count_facts_since(config["db_path"], cutoff_local)
        except sqlite3.Error:
            facts = None  # scan_verdict names it; a fault never counts as 0

    augment = scan_augmentation_logs(Path(home) / "logs", cutoff_epoch)
    prefetch = scan_prefetch_hits(state_db_paths(home), cutoff_epoch,
                                  PREFETCH_MARKER_PREFIX)
    return scan_verdict(cut, config, facts, augment, prefetch)
