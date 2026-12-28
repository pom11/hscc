"""gate_holds.py — the ONE reader of the gate's hold plane (NESTED 07).

Design ``docs/design/2026-12-24-nested-projects.md``: a card the dispatch gate
holds stays ``ready`` — "the reason is shown in ``hscc status``, ``hscc kanban
blocked`` and the effort status, and is logged once per change, not on each
tick. A card held for more than 6 hours raises one alert."

The LOGGING half is carrier 0021's: the patched hermes dispatcher books every
refusal as a ``dispatch_gated`` task event, deduped per CHANGE of reason. This
module is the READING half for all three surfaces — no second store, no gate
write-path, strictly read-only boards (the same
``board_pin.open_board_ro`` door ``kanban_blocked`` uses).

Three functions, one each per design surface + the alert:

* :func:`collect_holds` — live holds across boards (reason VERBATIM from the
  0021 payload; a board that cannot be read is a NAMED error, never zero).
* :func:`hold_alerts` — cards held past :data:`HOLD_ALERT_AFTER_S` post one
  keyed alert through the ``hscc notify`` plane (``alerts.post_alert``).
  The body is CONTENT-STABLE (names the hold's start, never a live age), so
  alerts.py's per-key dedupe — "one alert" — actually holds.
* :func:`render_holds` — the shared line shape every surface prints.

A hold is LIVE while the card is ``ready`` or ``review`` (the 0021 carrier
as merged in PR 1154 also vetoes a dispatch of a REVIEW card whose lease
was lost — NESTED 11b point 4; the row shows the REAL status) and the
newest ``dispatch_gated``
event is not older than the newest event that ENDED a dispatch attempt
(:data:`_CLEAR_KINDS`). Fail direction of the reader: an unparseable payload
degrades to its raw text, never a dropped hold — a silent not-started is the
one outcome the design forbids.
"""

from __future__ import annotations

import datetime
import json
from typing import Callable, Optional

#: Carrier 0021's event kind for "the gate refused this card".
HOLD_KIND = "dispatch_gated"

#: Design: "a card held for more than 6 hours raises one alert."
HOLD_ALERT_AFTER_S = 6 * 3600

#: Event kinds that mean the card LEFT the held-and-ready state after a
#: refusal (it claimed/started/finished/failed). A hold is current only when
#: no such event is NEWER than the newest ``dispatch_gated`` row.
_CLEAR_KINDS = (
    "claimed", "claimed_manual", "spawned", "owner_admitted", "worker_bound",
    "completed", "review", "blocked", "crashed", "timed_out", "gave_up",
    "done", "archived", "reclaimed", "recovered", "escalated",
)


def _fmt_age(s: float) -> str:
    s = int(max(0, s))
    if s < 3600:
        return f"{s // 60}m"
    h = s // 3600
    if h < 24:
        return f"{h}h"
    return f"{h // 24}d{h % 24}h"


def collect_holds(kanban_db=None, registered_only: bool = False,
                  now: Optional[float] = None) -> dict:
    """Live gate holds across boards: ``{"boards", "holds", "errors"}``.

    Each hold: ``board, id, title, status, reason, held_since, first_held,
    held_s``. ``held_since`` is the CURRENT reason's start (0021 appends a
    row per reason CHANGE, so its created_at IS that moment);
    ``first_held`` is the start of the unbroken hold run — the age the 6 h
    alert keys on. Sorted longest-held-first. An unreadable board is a
    NAMED error row, never silently zero.
    """
    from . import autodown                                     # noqa: PLC0415
    from . import board_pin                                    # noqa: PLC0415
    from . import kanban_blocked                               # noqa: PLC0415

    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    if kanban_db is None:
        kanban_db = autodown._load_kanban_db_or_default()
    if kanban_db is None:
        return {"boards": 0, "holds": [], "errors": ["kanban lib unreachable"]}

    marks = ",".join("?" * len(_CLEAR_KINDS))
    holds, errors = [], []
    try:
        boards, multi = kanban_blocked._board_names(
            kanban_db, registered_only=registered_only)
    except Exception as e:                                     # noqa: BLE001
        return {"boards": 0, "holds": [],
                "errors": [f"board enumeration failed: {e}"]}

    for board in boards:
        label = board if board else "default"
        try:
            with board_pin.silent_read(), \
                    board_pin.open_board_ro(kanban_db, board, multi=multi) as conn:
                gate = conn.execute(
                    "SELECT t.id AS id, t.title AS title, "
                    "       t.status AS status, "
                    "       e.payload AS payload, e.created_at AS ts "
                    "FROM tasks t JOIN task_events e ON e.task_id = t.id "
                    "WHERE t.status IN ('ready', 'review') AND e.kind = ? "
                    "ORDER BY t.id, e.created_at", (HOLD_KIND,)).fetchall()
                clear = {r["task_id"]: r["cleared"] for r in conn.execute(
                    f"SELECT task_id, MAX(created_at) AS cleared "
                    f"FROM task_events WHERE kind IN ({marks}) "
                    f"GROUP BY task_id", _CLEAR_KINDS).fetchall()}
        except Exception as e:                                 # noqa: BLE001
            errors.append(f"board {label!r} unreadable: {e}")
            continue

        by_task: "dict[str, dict]" = {}
        for r in gate:
            tid = r["id"]
            run = by_task.setdefault(
                tid, {"title": r["title"] or "", "status": str(r["status"]),
                      "events": [], "clear": clear.get(tid, 0)})
            run["events"].append((int(r["ts"]), r["payload"]))

        for tid, run in by_task.items():
            live = [(ts, p) for ts, p in run["events"] if ts >= run["clear"]]
            if not live:
                continue                       # claimed/moved on: not held
            ts, payload = live[-1]
            holds.append({
                "board": label, "id": tid, "title": run["title"],
                "status": run["status"], "reason": _reason_of(payload),
                "held_since": ts, "first_held": live[0][0],
                "held_s": max(0.0, now - ts),
            })
    holds.sort(key=lambda h: (h["first_held"], h["board"], h["id"]))
    return {"boards": len(boards), "holds": holds, "errors": errors}


def _reason_of(payload) -> str:
    """The 0021 payload's ``reason`` verbatim; raw text when unparseable —
    a hold whose text we cannot read is STILL a hold, never a drop."""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return payload.strip() or "(dispatch_gated event, no payload)"
    if isinstance(payload, dict):
        r = str(payload.get("reason") or "").strip()
        return r or "(dispatch_gated event, empty payload)"
    return "(dispatch_gated event, unreadable payload)"


def hold_alerts(kanban_db=None, registered_only: bool = False,
                now: Optional[float] = None,
                threshold_s: float = HOLD_ALERT_AFTER_S,
                alert_fn: Optional[Callable[[dict], object]] = None) -> list:
    """One alert per card held past ``threshold_s`` — keyed, content-stable.

    The alert goes through the SAME feed as ``hscc notify``
    (``alerts.post_alert``). Key ``gate-hold:<board>/<task>`` + a body that
    names the hold's START (never a live age) is what turns "one alert" from
    a wish into alerts.py's rule-1 dedupe: repeats return ``deduped`` while
    the condition stands, and only an ack lets a still-true condition speak
    again. Returns the alert payloads offered this pass (empty = nothing
    over threshold). Reads never block on alerts: a post that raises is
    logged to stderr and the pass carries on — a dead feed must not swallow
    the listing surfaces.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    holds = collect_holds(kanban_db=kanban_db, registered_only=registered_only,
                          now=now)["holds"]
    if alert_fn is None:
        alert_fn = _post_via_alerts
    posts = []
    for h in holds:
        held_total = now - h["first_held"]
        if held_total < threshold_s:
            continue
        since = datetime.datetime.fromtimestamp(
            h["first_held"], datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        post = {
            "key": f"gate-hold:{h['board']}/{h['id']}",
            "title": (f"gate hold past 6h: {h['board']}/{h['id']} "
                      f"({h['title']})" if h["title"] else
                      f"gate hold past 6h: {h['board']}/{h['id']}"),
            "body": (f"{h.get('status', 'ready')} but held since {since} — "
                     f"{h['reason']}"),
            "level": "action",
        }
        posts.append(post)
        try:
            alert_fn(post)
        except Exception as e:                                 # noqa: BLE001
            import sys
            print(f"WARN: gate-hold alert post failed: {e}", file=sys.stderr)
    return posts


def _post_via_alerts(post: dict) -> None:
    from . import alerts                                       # noqa: PLC0415
    alerts.post_alert(post["title"], post["body"], level=post["level"],
                      key=post["key"])


def render_holds(holds, errors=None) -> list:
    """Shared one-line-per-hold text for every surface (status, kanban
    blocked, effort status). Board/id and the reason verbatim — the design's
    "NAMED reason", never a silent not-started. Error rows name the board
    and the fault: unknown is never zero."""
    lines = [f"{h['board']}/{h['id']} — {h['reason']} "
             f"(held {_fmt_age(h['held_s'])})" for h in holds]
    for err in (errors or []):
        lines.append(f"gate holds: UNKNOWN — {err}")
    return lines
