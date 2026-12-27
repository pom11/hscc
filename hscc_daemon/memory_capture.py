"""Memory-capture freshness line for ``hscc status`` (t_d1276904).

The 2026-12 fleet ran memory-DEAD for ~4.5h while every stream in
``hscc status`` reported green: capture is not a daemon stream, so nothing
on the status surface ever looked at the memori store. This module closes
that gap with the cheapest honest signal — the AGE of the newest captured
fact, rendered as one status line:

    memory capture: 3m

and, when no new fact has landed while workers are actively running and
the age has passed ``STALE_AFTER_S``, the line NAMES it:

    memory capture: 4h — STALE: no new fact while 2 workers are running

DETECT-ONLY: this surface reads and names. It never restarts, repairs, or
alerts anywhere else — no daemon stream is written, no action is taken.

Silence contract (why existing status output stays byte-identical on an
un-onboarded machine): when the memori store CANNOT BE FOUND at the
resolved path, nothing renders. "Memori was never installed here" is a
different failure from "capture stopped", and the second — the one the
outage was — always leaves a store behind that ages on disk. Any store
that EXISTS but cannot be READ (garbage file, locked) is named as
unreadable, never treated as absent.

Worker liveness comes from :func:`hscc_daemon.kanban_live.collect` — the
fleet's sanctioned read-only board pass — and is only probed when the age
already exceeds the threshold (a healthy fleet pays nothing for this
line). A board that could not be read makes "no workers" a claim we
cannot make: aged + unknown renders the age with a note, never STALE.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from rich.markup import escape as _esc

#: No new fact for this long WHILE workers are running is named STALE.
#: 2h is deliberately generous: capture fires at completed conversation
#: turns, and this fleet's reasoning-model turns plus long tool legs
#: legitimately idle a worker past 30 min with no capture. The outage this
#: row exists for was 4.5h dead — the naming has to survive real turns and
#: still catch an afternoon of nothing.
STALE_AFTER_S = 2 * 3600

#: One read of one column of one table; the whole point is that this is cheap.
_QUERY_AGE_S = ("SELECT (julianday('now') - julianday(max(date_created))) * 86400.0 "
                "FROM memori_entity_fact")


def resolve_db():
    """The memori store path, in the plugin's own resolution order.

    Mirrors ``memori_byodb/backfill_embeddings.resolve_db`` (and the
    plugin's profile-home fallback in ``_load_config``): explicit
    ``HSCC_MEMORI_DB_PATH`` env, else ``dbPath`` in
    ``<HERMES_HOME>/memori_byodb.json``, else ``<HERMES_HOME>/memori_byodb.db``,
    falling back to the DEFAULT home for either when a profile-scoped
    HERMES_HOME has no config/DB of its own (the store is fleet-shared —
    one global config, one DB).
    """
    raw_env = os.environ.get("HSCC_MEMORI_DB_PATH")
    if raw_env:
        return Path(raw_env).expanduser()
    default_home = Path.home() / ".hermes"
    home_s = os.environ.get("HERMES_HOME")
    homes = []
    if home_s:
        h = Path(home_s).expanduser()
        homes.append(h)
        if h != default_home:
            homes.append(default_home)
    else:
        homes.append(default_home)
    for home in homes:
        cfg = home / "memori_byodb.json"
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            path = data.get("dbPath") or data.get("db_path")
            if path:
                return Path(path).expanduser()
        except (OSError, ValueError):
            pass
    for home in homes:
        db = home / "memori_byodb.db"
        if db.exists():
            return db
    # Nothing exists; report the first candidate so an "unreadable" naming
    # (never rendered for a plain absence) would still name a real path.
    return homes[-1] / "memori_byodb.db"


def newest_fact_age_s(db_path):
    """Seconds since the newest captured fact.

    Returns ``None`` when the store holds no facts (or the date column
    reads NULL). Raises ``sqlite3.Error`` for a file that exists but
    cannot be read — the caller NAMES that, it is not silence.
    """
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    try:
        row = conn.execute(_QUERY_AGE_S).fetchone()
    finally:
        conn.close()
    if not row or row[0] is None:
        return None
    return max(0.0, float(row[0]))


def probe_workers():
    """``(running_count, unreadable_reason_or_None)`` across every board.

    ``collect()`` under :func:`kanban_live.silent_read` — a documented
    one-shot read door, so this CLI pass never appends to daemon.log. Any
    error during the pass makes the count unprovable: the caller must not
    name STALE on an "unknown", only on a proven-zero-or-more count.
    """
    from . import kanban_live
    try:
        with kanban_live.silent_read():
            data = kanban_live.collect()
    except Exception as exc:  # noqa: BLE001 — one-shot door: name it, never raise
        return None, f"worker check failed ({exc})"
    errors = data.get("errors") or []
    count = len(data.get("running") or [])
    if errors:
        return count, f"{len(errors)} board(s) unreadable"
    return count, None


def format_age(age_s):
    """Coarse human age: 45s / 3m / 5h / 2d (status is a glance surface)."""
    s = int(age_s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def status_line(age_s, workers, stale_after_s=STALE_AFTER_S):
    """Render decision for one pass — the pure half, fixture-testable.

    ``workers`` is ``(count_or_None, error_or_None)``. Returns the markup
    string, or ``None`` for "render nothing" (empty store).
    """
    if age_s is None:
        return None  # store exists but holds no fact yet: nothing to age
    age = format_age(age_s)
    if age_s <= stale_after_s:
        return f"[dim]memory capture:[/dim] {_esc(age)}"
    count, err = workers
    if count is None or (err and not count):
        note = err or "worker state unknown"
        return (f"[warn]memory capture:[/warn] {_esc(age)} "
                f"[dim](naming needs worker state — {_esc(note)})[/dim]")
    if count:
        plural = "s" if count != 1 else ""
        verb = "is" if count == 1 else "are"
        return (f"[warn]memory capture:[/warn] {_esc(age)} — "
                f"[warn]STALE: no new fact while {count} worker{plural} "
                f"{verb} running[/warn]")
    return (f"[dim]memory capture:[/dim] {_esc(age)} "
            "[dim](no workers running — capture idle is expected)[/dim]")


def render_status(console, *, db_path=None, stale_after_s=STALE_AFTER_S,
                  age_reader=None, workers_probe=None):
    """Print the one status line; never raises, never acts.

    Seam shape mirrors the other status diagnostics: the whole call is
    guarded, and a broken row names itself as a warn rather than taking
    the status surface down (this row exists precisely to report
    blindness, so unlike the update notice it may not go silent on a
    store that is present-but-broken).
    """
    try:
        path = Path(db_path) if db_path else resolve_db()
        if not path.exists():
            return  # no store at all: silence contract (module docstring)
        read = age_reader or newest_fact_age_s
        try:
            age = read(path)
        except sqlite3.Error as exc:
            console.print(f"[warn]  ! memory capture: store unreadable "
                          f"({_esc(str(exc))})[/warn]")
            return
        if age is None:
            return  # store holds no fact yet: nothing to age
        probe = workers_probe or probe_workers
        # Probe workers ONLY when the age already looks wrong: the fresh
        # path must not pay for a board sweep.
        workers = (0, None) if age <= stale_after_s else probe()
        line = status_line(age, workers, stale_after_s=stale_after_s)
        if line:
            console.print(line)
    except Exception as exc:  # noqa: BLE001 — last-line contract
        console.print(f"[warn]  ! memory capture: check unavailable "
                      f"({_esc(str(exc))})[/warn]")
