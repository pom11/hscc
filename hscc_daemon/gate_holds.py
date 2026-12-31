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

from . import guard_env

#: Carrier 0021's event kind for "the gate refused this card".
HOLD_KIND = "dispatch_gated"

#: Design: "a card held for more than 6 hours raises one alert." Default
#: 6 h, retunable via ``HSCC_GATE_HOLD_ALERT_AFTER_S`` (seconds) — the
#: alert title always names the patience actually in force.
HOLD_ALERT_AFTER_S = guard_env.read_int("HSCC_GATE_HOLD_ALERT_AFTER_S",
                                        6 * 3600)

#: Event kinds that mean the card LEFT the held-and-ready state after a
#: refusal (it claimed/started/finished/failed). A hold is current only when
#: no such event is NEWER than the newest ``dispatch_gated`` row.
_CLEAR_KINDS = (
    "claimed", "claimed_manual", "spawned", "owner_admitted", "worker_bound",
    "completed", "review", "blocked", "crashed", "timed_out", "gave_up",
    "done", "archived", "reclaimed", "recovered", "escalated",
)


def _past_label(s: float) -> str:
    """The patience in the alert title: \"6h\" at the default, the configured
    value otherwise — never a stale 6h while a different threshold gates."""
    s = int(s)
    return f"{s // 3600}h" if s >= 3600 and s % 3600 == 0 else f"{s}s"


def _fmt_age(s: float) -> str:
    s = int(max(0, s))
    if s < 3600:
        return f"{s // 60}m"
    h = s // 3600
    if h < 24:
        return f"{h}h"
    return f"{h // 24}d{h % 24}h"


# --------------------------------------------------------------------------- #
# The re-ask (NESTED 11b point 5)
#
# A gate event proves the card was held, not that it STILL is: the gate can
# say yes and the card then just wait for a worker slot, leaving the
# dispatch_gated row the newest event. So every row is asked through the
# gate itself, dry-run, before it is listed or alerted. Three answers:
#   None                      -> the hold ENDED: the row is dropped.
#   a reason (str)            -> still held: kept, rechecked True.
#   unaskable (raises, or a
#   'gate error: …' answer)   -> kept and marked NOT re-checked. A row is
#                                never dropped on a fault — a silent
#                                not-started is the one outcome forbidden.
# --------------------------------------------------------------------------- #

_ASK = object()           # default: ask the real gate
_NO_ASK = object()        # explicit opt-out (recheck=False)

_GATE_HOOK = None         # memoised gate hook (built once per process)


def _gate_hook():
    """Build the gate's 0021 hook surface lazily; RAISES when the gate
    cannot be constructed here — the caller turns that into not-re-checked."""
    global _GATE_HOOK
    if _GATE_HOOK is None:
        from types import SimpleNamespace                       # noqa: PLC0415
        from flightdeck.core.gate import Gate                   # noqa: PLC0415
        hook = Gate().hook()

        def ask(board, task_id, body, status):
            return hook(SimpleNamespace(id=task_id, body=body or ""),
                        board, dry_run=True)
        _GATE_HOOK = ask
    return _GATE_HOOK


def _recheck_row(recheck, board, row):
    """One row's liveness verdict: keep / drop, and the rechecked mark."""
    if recheck is _NO_ASK:
        row["rechecked"] = None          # never asked — nothing to claim
        return True
    try:
        ask = _gate_hook() if recheck is _ASK else recheck
        body = row.pop("body", None)
        if body is _BODY_UNREADABLE:
            raise RuntimeError("card body unreadable on this board")
        answer = ask(board, row["id"], body, row["status"])
    except Exception:                                             # noqa: BLE001
        row["rechecked"] = False
        return True
    row.pop("body", None)
    if answer is None:
        return False                     # the gate says it can start: drop
    # gate.hook() maps its own faults to 'gate error: …' strings — those are
    # NOT fresh reasons, they are an unaskable gate wearing one.
    row["rechecked"] = not str(answer).startswith("gate error:")
    return True


def collect_holds(kanban_db=None, registered_only: bool = False,
                  now: Optional[float] = None, recheck=_ASK) -> dict:
    """Live gate holds across boards: ``{"boards", "holds", "errors"}``.

    Each hold: ``board, id, title, status, reason, held_since, first_held,
    held_s, rechecked``. ``held_since`` is the CURRENT reason's start (0021
    appends a row per reason CHANGE, so its created_at IS that moment);
    ``first_held`` is the start of the unbroken hold run — the age the 6 h
    alert keys on. Sorted longest-held-first. An unreadable board is a
    NAMED error row, never silently zero.

    ``recheck`` (NESTED 11b point 5): the gate is asked per row, dry-run,
    before anything is listed — None drops the row, a reason keeps it
    (rechecked True), a fault keeps it marked rechecked False. Default:
    the real gate (:func:`_gate_hook`). ``recheck=False`` skips the ask.
    """
    from . import autodown                                     # noqa: PLC0415
    from . import board_pin                                    # noqa: PLC0415
    from . import kanban_blocked                               # noqa: PLC0415

    if recheck is False:
        recheck = _NO_ASK

    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    if kanban_db is None:
        with autodown.silent_read():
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
            row = {
                "board": label, "id": tid, "title": run["title"],
                "status": run["status"], "reason": _reason_of(payload),
                "held_since": ts, "first_held": live[0][0],
                "held_s": max(0.0, now - ts),
            }
            # The re-ask needs the card body; a board whose read of it
            # faults is handled INSIDE _recheck_row as 'not re-checked'
            # (fakes with no body column included).
            if recheck is not _NO_ASK:
                try:
                    row["body"] = conn.execute(
                        "SELECT body FROM tasks WHERE id = ?",
                        (tid,)).fetchone()[0]
                except Exception:                                 # noqa: BLE001
                    row["body"] = _BODY_UNREADABLE
            if _recheck_row(recheck, board, row):
                holds.append(row)
    holds.sort(key=lambda h: (h["first_held"], h["board"], h["id"]))
    return {"boards": len(boards), "holds": holds, "errors": errors}


_BODY_UNREADABLE = object()   # body sentinel: the gate cannot be asked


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
                alert_fn: Optional[Callable[[dict], object]] = None,
                recheck=_ASK) -> list:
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

    ``recheck`` (NESTED 11b point 5): passed to :func:`collect_holds` —
    a hold the gate now says can start is neither listed NOR alerted.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    holds = collect_holds(kanban_db=kanban_db, registered_only=registered_only,
                          now=now, recheck=recheck)["holds"]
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
            "title": (f"gate hold past {_past_label(threshold_s)}: "
                      f"{h['board']}/{h['id']} "
                      f"({h['title']})" if h["title"] else
                      f"gate hold past {_past_label(threshold_s)}: "
                      f"{h['board']}/{h['id']}"),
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
    and the fault: unknown is never zero. A row whose re-ask could not be
    made SAYS so (NESTED 11b point 5) — it may have ended unseen."""
    lines = [f"{h['board']}/{h['id']} — {h['reason']} "
             f"(held {_fmt_age(h['held_s'])})"
             + (" — NOT re-checked" if h.get("rechecked") is False else "")
             for h in holds]
    for err in (errors or []):
        lines.append(f"gate holds: UNKNOWN — {err}")
    return lines
