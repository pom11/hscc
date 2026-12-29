"""`hscc kanban monitor [--live]`: what the workers on every board are doing.

The kanban twin of `hscc cluster monitor --live`. One read-only pass over every
board (the SAME enumeration `hscc kanban stale` and the autodown C3 interlock
use: ``autodown._load_kanban_db_or_default`` + ``autodown._enum_board_names``)
collects:

* running cards — board, worker profile, run time, heartbeat age, title;
* ready cards — waiting for a slot (global cap or per-profile cap), aged from the
  event that queued them (``READY_CLOCK_KINDS``), not from the newest event of
  any kind;
* per-board counts by status (``STATUS_COLS``, which includes the kernel's
  ``scheduled``), plus cards finished in the last 24 h;
* recent outcomes — the kinds in ``OUTCOME_KINDS`` (the terminal set plus the
  kernel's own alarms: protocol violations, suspected hallucinations, empty
  completion claims, reaped workers, rate limits, the review lane) across all
  boards, plus ``outcomes``, the same question answered for every card rather
  than for the panel's ``RECENT_LIMIT`` rows;
* tokens — each running card's OWN worker session, read from the profiles'
  ``state.db``. ``in`` is the FULL prompt — ``input_tokens`` + ``cache_read_tokens``
  + ``cache_write_tokens`` — deliberately the same quantity as the engine side's
  ``prompt_tokens_total``, so the two monitors are comparable at a glance; the
  cached share (``cache_read / in``) rides beside it. A run's session comes from
  the ``owner_admitted`` event hermes records for ``tasks.current_run_id``
  (``_session_links``), so cards claimed in the same second under one profile
  stay distinct; the ``started_at`` window is the labelled fallback for a run
  whose event has not landed yet (``attach_tokens``). Plus 24 h / 7 d totals per
  group (``_token_windows``): workers / scheduled / orchestrators / total, where
  a session is charged whole to every window it was **active** in — the store
  keeps no per-call time, so nothing can be split across windows, and the table
  says so rather than implying a split;
* orchestrators — every session that holds a live turn lease in its own profile
  ``state.db`` (``attach_orchestrators``): profile, session id, turn age,
  lifetime tokens and the session's ``last_activity_description``. The store is
  the authority, not ``ps`` — v0.23 starts a REPL behind an inline ``-c``
  bootstrap, so no argv shape reliably identifies one.

The title line shows the global ``kanban.max_in_progress`` slots in use, because
when every slot is taken the ready cards on other boards strand silently. The
foot carries the local merge queue as ONE compact ``mq`` line covering every
enabled project that has something queued, waiting or in flight
(``merge_queue_line``, shared with ``hscc cards monitor``); the full rows stay
in ``--json`` and in ``hscc merge-queue list <proj>``.
Nothing here writes to a board: no claim, no promote, no archive. The one
write is the orchestrator token ledger (``LEDGER_PATH``, 5-min samples, 8 days). The kanban lib, the
config reader and the clock are injectable so the collector and renderer test
offline.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
import sqlite3
import time

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hscc_daemon import autodown
from hscc_daemon import board_pin
from hscc_daemon import hermes_import
from hscc_daemon.cli_theme import esc
from hscc_daemon.cluster_live import fmt_tokens
from hscc_daemon.daemon_ops import log

DEFAULT_INTERVAL = 5
RECENT_WINDOW_S = 3600
RECENT_LIMIT = 12
STALE_HEARTBEAT_S = 600      # a running card silent this long is suspicious
LONG_RUN_S = 4 * 3600        # fleet-check rule: >4h on an atomic card = look at it

#: What the *last hour* panel — and the cards monitor's lingering-panel outcome,
#: which reads this same list — treats as something happening TO a card. v0.23
#: writes ~35 event kinds (measured over 24 live boards); these are the ones an
#: operator can act on. Kinds deliberately left out, and why:
#: ``heartbeat`` (189 650 all-time) and ``commented`` (4 510) are volume, not
#: outcomes; ``claimed``/``owner_admitted``/``worker_bound`` are dispatch
#: bookkeeping (``spawned`` stays: the panel has always reported a start);
#: ``respawn_guarded`` (2 660) is a guard firing normally; ``archived`` (249) and
#: ``archive_worker_termination`` are housekeeping of the archive path;
#: ``edited``/``attached``/``linked``/``unlinked``/``assigned``/``dependency_wait``/
#: ``scheduled``/``specified`` are state bookkeeping (``scheduled`` is now counted
#: as its own column instead); ``workspace_cleanup_deferred_shared``,
#: ``claim_extended`` and ``worker_result`` are internal.
OUTCOME_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out",
                 "spawn_failed", "reclaimed", "block_loop_detected",
                 "decomposed", "spawned",
                 # the kernel's own alarms, none of which reached the panel
                 # before MON-23-FIELDS (measured all-time over 24 boards:
                 # protocol_violation 354, terminal_worker_reaped 206,
                 # review_requested 121, rate_limited 92,
                 # suspected_hallucinated_references 35, changes_requested 21,
                 # completion_blocked_empty_result 4,
                 # completion_blocked_hallucination 2):
                 "protocol_violation", "suspected_hallucinated_references",
                 "completion_blocked_empty_result", "completion_blocked_hallucination",
                 "changes_requested", "review_requested",
                 "terminal_worker_reaped", "rate_limited")

#: The event kinds that put a card INTO the dispatch queue, and therefore the
#: only ones allowed to define how long it has been waiting for a slot
#: (MON-23-FIELDS). ``ready`` used to be aged from ``MAX(task_events.created_at)``
#: over EVERY kind, so a ``commented`` (4 510 all-time), ``edited`` (104) or
#: ``attached`` (330) event reset a waiting card to ~0 s — measured: 607 tasks
#: whose newest event is not their own ``promoted``, the furthest 168 747 s after
#: it. While a card sits ``ready`` the newest of these IS the transition that
#: landed it there: this mirrors hermes' own list of status-changing kinds
#: (``hermes_cli/kanban_db.py`` ``_resume_status_from_events``, :2022-2027) plus
#: the promote/queue-entry writers (``promoted_manual`` :3519, ``scheduled``→
#: ``unblocked`` :3560-3595). ``tasks.created_at`` is the fallback for a card
#: created straight into ``ready``.
READY_CLOCK_KINDS = ("promoted", "promoted_manual", "unblocked", "review_reopened",
                     "changes_requested", "reclaimed", "status")

#: Statuses the boards table counts. ``scheduled`` is a real column of the
#: default workflow (``hermes_cli/kanban_workflow.py`` ``DEFAULT_WORKFLOW.columns``
#: = triage, todo, scheduled, ready, running, blocked, review, done) and
#: ``kanban_db.schedule_task`` (:3869-3890) parks cards in it, so a card waiting
#: on a time or an external event used to be counted nowhere — and a board whose
#: only open cards were ``scheduled`` was skipped as "idle" by both
#: ``boards_table`` and ``render``'s ``live_boards``. ``archived`` is the ninth
#: status and is deliberately NOT a column here: it is terminal, not open (266
#: live rows would make every board look busy and no board ever idle).
STATUS_COLS = ("running", "ready", "todo", "scheduled", "review", "blocked", "triage")

#: Statuses whose ``completed_at`` still counts as "finished in the last 24 h".
#: The archive path keeps ``completed_at`` (measured: 54 archived rows across the
#: live boards still carry it, 25 on hscc alone), so a card that finished today
#: and was archived today used to disappear from the ``Done 24h`` column — and a
#: board whose only recent activity was that could disappear with it.
DONE_24H_STATUSES = ("done", "archived")
HERMES_HOME = os.path.expanduser("~/.hermes")
SESSION_MATCH_S = 900        # fallback only: window for a run with no session id

# Nominal Hermes agent source tree — the same location (and the same env
# override) autodown._load_kanban_db_or_default resolves kanban_db from.
_HERMES_AGENT_PATH = "~/.hermes/hermes-agent"

# Last caps-read failure, mirroring autodown._KANBAN_LOAD / _PRCI_LOAD:
# ``reason`` says what went wrong, ``warned`` makes the WARN line once per
# process instead of once per 5 s monitor tick. Empty ``reason`` means the
# config read fine — so blank caps with an empty reason is "the operator never
# set a cap", which is a DIFFERENT fact from blank caps with a reason.
_CAPS_READ = {"reason": "", "warned": False}


def _caps_warn_route(message):
    """This module's ONE nameable caps WARN route — the only call :func:`silent_read` mutes.

    An indirection rather than a bare ``log(...)`` at the call site for the same
    reason ``board_pin._warn_route`` is one (PR #737, and ``autodown._kanban_warn``
    before it, PR #723): the seam a borrowed read must not speak through has to be
    nameable, so a door can borrow exactly this route and nothing else — every
    other line this module logs stays on the file.

    ``log`` is resolved through the MODULE GLOBAL at call time, not bound as a
    default argument: ``tests/test_kanban_live_caps.py::warn_lines`` patches
    ``kanban_live.log`` and every warn-once assertion in that suite runs through
    this line.
    """
    log(message, "WARN")


#: Messages a muted read already echoed in THIS process. Deliberately separate
#: from ``_CAPS_READ["warned"]``: that is the once-per-process *file* alarm budget
#: and a borrowed read may not spend it (see :func:`silent_read`), while a
#: ``--live`` monitor re-enters a muted window every ``DEFAULT_INTERVAL`` seconds
#: and must not reprint one line per tick into the operator's terminal.
_MUTED_ECHOED: set = set()


def _echo_muted_warn(message):
    """The muted route: the operator's terminal, never the log file.

    Deliberately NOT a silent stub (the shape ``board_pin._echo_muted_warn``
    established, PR #737). "The caps config could not be read" has no payload
    anywhere: ``collect()["caps"]`` is ``(None, None)`` whether the operator set
    no cap or the config is unreadable — ``kanban_live.py:140-142`` says those are
    different facts and the WARN is the only record of the second one. Silencing
    the route as well as the file would turn a broken read into a monitor that
    quietly claims "no caps configured". ``stderr`` is not the invariant; the file
    is (t_88abe739).
    """
    if message in _MUTED_ECHOED:
        return
    _MUTED_ECHOED.add(message)
    try:
        import sys
        print(f"[WARN] {message}", file=sys.stderr)
    except Exception:  # noqa: BLE001 — logging must never break the read
        pass


@contextlib.contextmanager
def silent_read():
    """Borrow this module's caps WARN route for one documented read, then give it back.

    Inside the window :func:`_caps_warn_route` is :func:`_echo_muted_warn`, so the
    once-per-process "fleet caps unreadable" WARN a read emits goes to stderr
    instead of being appended to ``$HSCC_HOME/daemon.log`` — the door's read
    creates no file. Used by the two documented read doors
    (``kanban_cli._cmd_monitor``, ``cards_live.Monitor._default_collect``), never
    inside :func:`collect` and never by a daemon loop: ``collect``'s third consumer
    is the daemon's ``stream_silence`` check (``stream_silence.py:331``), which the
    audit accepts as a foreground diagnostic and must keep writing the file
    byte-for-byte.

    Restoring the budget is the half that keeps this honest.
    ``_note_caps_unreadable`` sets ``_CAPS_READ["warned"]`` *before* it emits, so a
    caller that muted only the route would also silently spend the process's single
    caps warning: a long-lived process that imported a read door would then never
    tell its operator the caps are unreadable from a path that does own the file.
    ``["reason"]`` comes back too, not just ``["warned"]`` — a read that consumed
    the reason would make the next call report "the operator never set a cap"
    (``kanban_live.py:140-142``: a blank reason is the *different* fact that the
    config read fine). The read is allowed to be quiet; it is not allowed to spend
    somebody else's alarm, nor to overwrite somebody else's finding.

    Scoped to the ONE call and undone in ``finally``. It mutates module globals, so
    a process with concurrent logging threads would see the window — the CLI doors
    this guards are one-shot processes (``--live`` is one long read, and
    ``_MUTED_ECHOED`` is what keeps that shape from spamming).
    """
    global _caps_warn_route
    real_route = _caps_warn_route
    saved_reason = _CAPS_READ["reason"]
    saved_warned = _CAPS_READ["warned"]
    _caps_warn_route = _echo_muted_warn
    try:
        yield
    finally:
        _caps_warn_route = real_route
        _CAPS_READ["reason"] = saved_reason
        _CAPS_READ["warned"] = saved_warned


def _note_caps_unreadable(reason):
    """Record why the caps config could not be read and log it ONCE.

    Does not raise — the caller still returns ``(None, None)`` (no cap
    configured and cap unreadable render the same way, so the operator must be
    able to tell them apart from the log rather than from the value).

    Emission goes through :func:`_caps_warn_route`, which a documented read door
    may borrow (:func:`silent_read`) so the read itself creates no log file.
    """
    _CAPS_READ["reason"] = reason
    if not _CAPS_READ["warned"]:
        _CAPS_READ["warned"] = True
        try:
            _caps_warn_route(f"kanban monitor: fleet caps unreadable: {reason}")
        except Exception:  # noqa: BLE001
            pass  # logging must never break the monitor


def _load_hermes_config():
    """``hermes_cli.config.load_config()`` result. Raises on any real failure.

    ``hermes_cli`` lives under the Hermes agent tree and is NOT on the daemon's
    ``sys.path``, so this resolves that tree and holds it on the path for the
    duration of this one import AND the call — the same window
    ``autodown._load_kanban_db_or_default`` opens, via
    :func:`hermes_import.agent_tree_on_path`, which restores ``sys.path`` in its
    ``finally`` (t_8eafef82: the version below inserted the tree and never took
    it back out, so a planted fake tree survived for the whole process). The
    call belongs inside the window too, not just the import: ``load_config`` can
    trigger its own fresh top-level import (``hermes_constants``) the first time
    it runs, and a top-level import is the one thing that does need the path.

    Doing the resolution HERE rather than assuming somebody else already did it
    is what makes ``_read_caps`` independent of call order (GAP-D-4): previously
    the import below only worked once the kanban loader had run, and a caller
    that read the caps first silently got ``(None, None)``.
    """
    hermes_path = os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", _HERMES_AGENT_PATH))
    with hermes_import.agent_tree_on_path(hermes_path):
        from hermes_cli.config import load_config  # noqa: PLC0415
        return load_config()


def _read_caps():
    """``(max_in_progress, max_in_progress_per_profile)`` from Hermes config.

    Either may be None when unset. Read-only; never raises. A config that
    cannot be read at all is logged once (``_CAPS_READ``) instead of being
    silently reported as "no caps configured".
    """
    try:
        cfg = _load_hermes_config() or {}
    except Exception as e:  # noqa: BLE001
        # Deliberately broad: this runs every 5 s inside `--live`, and the
        # module's contract is that the monitor stays renderable — a Hermes
        # tree that raises at import time must not kill the view. The point of
        # GAP-D-4 was never to narrow this handler, it was to stop the handler
        # from making a broken read LOOK like "no caps configured": that is what
        # _CAPS_READ + the warn-once log carry now.
        _note_caps_unreadable(f"{type(e).__name__}: {e}")
        return None, None
    read_error = getattr(cfg, "read_error", None)
    if read_error is not None:
        # hermes' own fail-open fallback (FailedConfigRead): config.yaml exists
        # but could not be read/parsed, so these are defaults or the
        # last-known-good copy, not the operator's current settings.
        _note_caps_unreadable(
            "hermes served its fail-open config fallback (config.yaml unreadable:"
            f" {read_error})")
    elif _CAPS_READ["warned"]:
        _CAPS_READ["reason"] = ""
        _CAPS_READ["warned"] = False

    def _int(v):
        try:
            return None if v is None else int(v)
        except (TypeError, ValueError):
            return None
    k = cfg.get("kanban") or {}
    return _int(k.get("max_in_progress")), _int(k.get("max_in_progress_per_profile"))


def _q(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _owner_db_path(value):
    """The ``db`` the session owner recorded in its own ``owner_admitted``
    payload — the authoritative place that run's session lives, which is not
    necessarily ``<home>/profiles/<worker>/state.db`` (the owner may run Hermes
    from another root).

    It is board DATA, not operator config, so it only becomes a path when it is
    a plain absolute path to an existing regular file; anything else returns
    None and the caller falls back to the profile default. Same reasoning as
    ``_known_profile`` for a ps argv: an unvalidated string from a DB never
    becomes a filesystem path here.
    """
    if not isinstance(value, str):
        return None
    path = _CONTROL_RE.sub("", value).strip()
    return path if path and os.path.isabs(path) and os.path.isfile(path) else None


def _session_links(conn, run_ids):
    """``{run_id: {"session_id": str|None, "session_db": str|None}}`` for the
    running cards, from the board's own ``owner_admitted`` events.

    Under Hermes v0.23 the dispatcher spawns ``hermes_cli.kanban_worker_client``,
    which only dials the profile owner; the agent then runs INSIDE the gateway as
    one session per run, and the owner records that session on the board as the
    ``owner_admitted`` event for ``tasks.current_run_id``. ``task_runs`` has no
    session column, so this event is the only board-side run -> session link —
    and the only thing that can tell two cards claimed in the same second apart.
    The latest event per run wins (a retried attempt re-admits); an unparseable
    payload is skipped rather than failing the board.
    """
    ids = [i for i in dict.fromkeys(run_ids) if i is not None]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    links = {}
    for e in _q(conn, f"SELECT run_id, payload FROM task_events "
                      f"WHERE kind='owner_admitted' AND run_id IN ({marks}) ORDER BY id", ids):
        try:
            payload = json.loads(e["payload"]) if e["payload"] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        sid = payload.get("session_id")
        links[e["run_id"]] = {
            "session_id": sid.strip() if isinstance(sid, str) and sid.strip() else None,
            "session_db": _owner_db_path(payload.get("db")),
        }
    return links


def _collect_board(conn, label, now_s, since_s):
    counts = {r["status"]: r["n"] for r in _q(
        conn, "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
    # "finished in the last 24 h", which is what the column says — an archived
    # card that completed inside the window still finished inside it (see
    # DONE_24H_STATUSES for the measurement).
    done_24h = _q(conn, f"SELECT COUNT(*) AS n FROM tasks WHERE status "
                        f"IN ({','.join('?' * len(DONE_24H_STATUSES))}) "
                        "AND completed_at >= ?",
                  (*DONE_24H_STATUSES, now_s - 86400))[0]["n"]
    running = _q(conn, """
        SELECT t.id, t.title, t.assignee, t.created_at,
               t.last_heartbeat_at AS hb_task,
               t.current_run_id, r.profile, r.started_at, r.last_heartbeat_at AS hb_run
        FROM tasks t LEFT JOIN task_runs r ON r.id = t.current_run_id
        WHERE t.status = 'running'""")
    links = _session_links(conn, [r["current_run_id"] for r in running])
    marks_ready = ",".join("?" * len(READY_CLOCK_KINDS))
    ready = _q(conn, f"""
        SELECT t.id, t.title, t.assignee, t.priority,
               (SELECT MAX(e.created_at) FROM task_events e
                 WHERE e.task_id = t.id AND e.kind IN ({marks_ready})) AS ready_at,
               t.created_at
        FROM tasks t WHERE t.status = 'ready'""", READY_CLOCK_KINDS)
    marks = ",".join("?" * len(OUTCOME_KINDS))
    events = _q(conn, f"""
        SELECT e.task_id, e.kind, e.created_at, t.title, t.assignee
        FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id
        WHERE e.created_at >= ? AND e.kind IN ({marks})
        ORDER BY e.created_at DESC LIMIT ?""",
                (since_s, *OUTCOME_KINDS, RECENT_LIMIT))
    # Every card that had an outcome in the window, newest kind each — NOT the
    # panel's RECENT_LIMIT slice. `cards_live.Monitor.refresh` asks "what
    # happened to the card whose panel is lingering", and 12 rows shared across
    # every board cannot answer that for a card that stopped behind 12 busier
    # events. Same predicate as `events`, no LIMIT, so the two never disagree.
    outcome_of = {}
    for e in _q(conn, f"SELECT task_id, kind FROM task_events "
                      f"WHERE created_at >= ? AND kind IN ({marks}) ORDER BY created_at",
                (since_s, *OUTCOME_KINDS)):
        outcome_of[e["task_id"]] = e["kind"]          # ascending: newest wins
    out_run = []
    for r in running:
        beats = [x for x in (r["hb_run"], r["hb_task"], r["started_at"]) if x]
        hb = max(beats) if beats else None
        link = links.get(r["current_run_id"]) or {}
        out_run.append({
            "board": label, "id": r["id"], "title": r["title"],
            "worker": r["profile"] or r["assignee"] or "?",
            "assignee": r["assignee"],
            "status": "running",
            "created_at": r["created_at"],
            "age_s": (now_s - r["created_at"] if r["created_at"]
                      else (now_s - r["started_at"] if r["started_at"] else None)),
            "started_at": r["started_at"],
            "run_s": now_s - r["started_at"] if r["started_at"] else None,
            "hb_s": now_s - hb if hb else None,
            # The run's own session, from its `owner_admitted` event. session_db
            # is the path the OWNER named; None means it named none (or named an
            # unreadable one) and the reader uses _state_db_path(home, worker).
            # Consumed by attach_tokens and by the cards-monitor transcript.
            "session_id": link.get("session_id"),
            "session_db": link.get("session_db"),
            "tok_match": None,
        })
    out_ready = [{
        "board": label, "id": r["id"], "title": r["title"],
        "worker": r["assignee"] or "?", "assignee": r["assignee"],
        "status": "ready", "created_at": r["created_at"],
        "priority": r["priority"] or 0,
        "wait_s": now_s - (r["ready_at"] or r["created_at"] or now_s),
        "age_s": now_s - (r["created_at"] or now_s),
        "started_at": None,
    } for r in ready]
    out_ev = [{"board": label, "id": e["task_id"], "kind": e["kind"],
               "at": e["created_at"], "title": e["title"] or "",
               "worker": e["assignee"] or "?"} for e in events]
    return counts, done_24h, out_run, out_ready, out_ev, outcome_of


def collect(kanban_db=None, now=None, board=None, read_caps=None,
            registered_only: bool = False):
    """One read-only pass over every board (or just ``board``).

    ``registered_only=True`` restricts the pass to boards owned by a registered
    flightdeck project — the scope every CLI/API card surface uses, so a stray
    sqlite board cannot masquerade as a project board.

    Returns ``{boards: [{name, counts, done_24h}], running: [...], ready: [...],
    events: [...], outcomes: {board: {card: kind}}, caps: (global, per_profile),
    errors: [...], at: epoch}``. ``outcomes`` is the newest outcome kind of every
    card that had one in the last hour (the panel-capped ``events`` is not enough
    for that question — see ``_collect_board``), keyed by board then card id so
    the ``--json`` payload stays serialisable. Unreadable boards are reported in
    ``errors`` and never stop the pass.
    """
    now_s = int(now if now is not None else time.time())
    result = {"boards": [], "running": [], "ready": [], "events": [],
              "outcomes": {}, "caps": (None, None), "errors": [], "at": now_s}
    if kanban_db is None:
        # t_4564c680: ``hscc kanban monitor`` / ``hscc cards monitor`` are
        # advertised as read-only, and the seam they borrow appends a WARN to
        # ``$HSCC_HOME/daemon.log`` when the Hermes library is unreachable.
        # Borrow the logger for this ONE load call; the reason is still
        # reported in ``result["errors"]`` just below, and the WARN budget is
        # deferred rather than spent.
        with autodown.silent_read():
            kanban_db = autodown._load_kanban_db_or_default()
    if kanban_db is None:
        result["errors"].append(autodown._KANBAN_LOAD.get("reason")
                                or "kanban lib unreachable")
        return result
    result["caps"] = (read_caps or _read_caps)()
    try:
        boards, multi = autodown._enum_board_names(
            kanban_db, registered_only=registered_only)
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"could not enumerate kanban boards: {e}")
        return result
    for b in boards:
        label = b if b else "default"
        if board is not None and label != board:
            continue
        try:
            # t_b014c2b8: this is the surface the bug was found on. In a
            # dispatched worker shell hermes resolves a worker's
            # HERMES_KANBAN_DB ahead of board=, while list_boards() still
            # reports every slug — so the loop below re-reads ONE pinned DB once
            # per board and renders it as the fleet, errors: [] and all.
            # open_board warns once (naming the pin, the board and both
            # resolved paths) and reads the board named; multi=False (a lib that
            # cannot enumerate) keeps the old no-board call verbatim.
            #
            # t_a594ce03: _open_board_ro reads hermes' resolved path with a
            # read-only sqlite handle instead of connect_closing(), which runs
            # schema init/writability and imports hermes_state — a module the
            # brew libexec venv does not ship, so every board used to come back
            # "unreadable: No module named 'hermes_state'" there. The path
            # still comes from hermes' own resolver via board_pin.
            with _open_board_ro(kanban_db, b, multi=multi) as conn:
                counts, done_24h, run, ready, ev, outcome_of = _collect_board(
                    conn, label, now_s, now_s - RECENT_WINDOW_S)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"board {label!r} unreadable: {e}")
            continue
        result["boards"].append({"name": label, "counts": counts, "done_24h": done_24h})
        result["running"] += run
        result["ready"] += ready
        result["events"] += ev
        if outcome_of:
            result["outcomes"][label] = outcome_of
    result["running"].sort(key=lambda r: -(r["run_s"] or 0))
    result["ready"].sort(key=lambda r: (-r["priority"], -r["wait_s"]))
    result["events"].sort(key=lambda e: -e["at"])
    del result["events"][RECENT_LIMIT:]
    return result


#: Fields a widget/API card row exposes. Deliberately excludes the worker
#: session store path (``session_db``) — it is internal, not card data.
CARD_VIEW_FIELDS = (
    "board", "id", "title", "worker", "assignee", "status", "age_s",
    "run_s", "wait_s", "hb_s", "priority", "started_epoch", "started_at",
)


def _iso_utc(epoch):
    if not epoch:
        return None
    try:
        return datetime.datetime.fromtimestamp(
            int(epoch), datetime.timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def card_view(row):
    """Project one ``collect()`` running/ready row to the public card shape.

    One projection for every consumer (``/v1/cards``, ``/v1/kanban/running``),
    so a widget and the cards monitor cannot disagree about a field. ``age_s``
    is the card's own age (created_at); ``run_s``/``wait_s`` say how long it has
    been running or waiting.
    """
    out = {name: row.get(name) for name in CARD_VIEW_FIELDS}
    out["started_epoch"] = row.get("started_at")
    out["started_at"] = _iso_utc(row.get("started_at"))
    return out


def card_rows(data):
    """Running rows then ready rows — exactly the set ``hscc cards monitor`` draws."""
    return ([card_view(r) for r in data.get("running", [])]
            + [card_view(r) for r in data.get("ready", [])])


def board_status_counts(board):
    """One board's view counts, shared by the kanban table and mobile summary.

    ``done`` is the board's ``done_24h`` (the CLI's "Done 24h" column), never the
    all-time done count. ``total`` is what the payload actually counts: open
    statuses + archived + done-today, so ``total - done - archived`` is the open
    card count on the client too.
    """
    raw = dict(board.get("counts") or {})
    done_today = int(board.get("done_24h") or 0)
    known = ("todo", "ready", "running", "blocked")
    counts = {name: int(raw.get(name) or 0) for name in known}
    counts["done"] = done_today
    counts["archived"] = int(raw.get("archived") or 0)
    other = {
        status: int(n or 0)
        for status, n in raw.items()
        if status not in (*known, "done", "archived") and n
    }
    total = sum(counts.values()) + sum(other.values())
    entry = {"counts": counts, "total": total}
    if other:
        # ``other`` is an INTEGER on the wire: the iOS BoardStatusCounts model
        # declares it as Int, and a dict there made the whole widget payload
        # fail to decode on the first board with a non-standard status (live
        # boards carry ``scheduled``). The per-status detail stays available
        # under a key no client decodes.
        entry["other"] = sum(other.values())
        entry["other_statuses"] = other
    return entry


def _state_db_path(hermes_home, profile):
    if profile in (None, "", "default"):
        return os.path.join(hermes_home, "state.db")
    return os.path.join(hermes_home, "profiles", profile, "state.db")


def _open_ro(path):
    # closing(): sqlite3's own context manager only ends a transaction, it
    # never closes — a 5 s --live loop over ~50 profiles would leak handles.
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    return contextlib.closing(conn)


# ── session stores (state.db): ONE door, the public 1.0.2 storage interface ─
#
# Three reads below (``attach_tokens``, the window sums, ``attach_orchestrators``)
# used to open each ``state.db`` themselves with raw SQL over the
# ``sessions`` / ``session_turn_leases`` tables. Those tables are Hermes'
# storage BACKEND internals — the same class of surface the deprecated
# ``hermes_state`` shim forwarded to, and schema is not contract. The reads
# now go through the 1.0.2 public storage interface:
# ``persistence_assembly.open_persistence_reader`` — "The store must exist: a
# reader never creates, migrates or repairs it" — plus public repository
# verbs only:
#
# * identity row      — ``sessions.get(session_id)``;
# * window fallback   — the store's full listing (``include_preview=False``,
#                       documented for "bulk membership scans"), filtered to
#                       the first ``source='kanban'`` row in Python;
# * window sums       — the same full listing, summed here by the same rule;
# * live turns        — ``coordination.list_active_turn_lease_ids()``, then
#                       ``sessions.get`` for each live id.
#
# Two behaviour deltas, both measured on a temporary 1.0.2 store and both
# honest (they were the reason the raw reads cannot be kept):
#
# * a foreign lease's ``acquired_at`` has NO public reader, so ``turn_s``
#   ages from the session's ``last_activity_at`` — refreshed every turn
#   inside a live lease — instead of the lease's own acquisition time;
# * the public lease listing drops leases whose holder process is gone, so
#   a process that died mid-turn leaves the panel when the OS reaps it,
#   not whenever the lease TTL expires.
#
# Everything Hermes-side lives under the agent tree, which is not on this
# interpreter's path, so every import AND every call sits inside a
# :func:`hermes_import.agent_tree_on_path` window — a first call can trigger
# its own fresh top-level import. A store that cannot be read — absent,
# 0-byte, garbage, locked, or a tree that ships no such module —
# contributes nothing and never raises, exactly the posture of the old
# ``sqlite3.Error``-skip, with one warn-once note (``_note_store_unreadable``)
# instead of a silent fleet-wide dash when the door itself has no import.

#: The 1.0.2 storage interface's names, imported once through one
#: :func:`hermes_import.agent_tree_on_path` window; ``None`` until first use.
_PERSISTENCE = None


def _hermes_agent_path():
    return os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", _HERMES_AGENT_PATH))


def _load_persistence():
    """Resolve ``persistence_assembly`` + the listing query classes once."""
    global _PERSISTENCE
    if _PERSISTENCE is None:
        import importlib
        import pathlib  # noqa: F401  (used per-open; resolved once, kept here)
        with hermes_import.agent_tree_on_path(_hermes_agent_path()):
            pa = importlib.import_module("persistence_assembly")
            sess = importlib.import_module("persistence.conversation.sessions")
            pathlib.Path  # touch inside the window: first use may import more
        _PERSISTENCE = {
            "open_reader": pa.open_persistence_reader,
            "path": pathlib.Path,
            "query": sess.SessionQuery,
            "window": sess.SessionWindow,
            "order": sess.SessionOrder,
        }
    return _PERSISTENCE


_STORE_READ = {"reason": "", "warned": False}

#: Paths already named to the operator this process (t_075ed406 defect 5).
_STORE_SKIPPED: set = set()


class StoreSkipped(Exception):
    """A session store a 5 s --live loop must not keep re-opening: the file
    opens as a legal EMPTY sqlite database (0 bytes, or a database with no
    tables), so every table-not-found would raise a fresh full traceback per
    tick. :func:`_open_store_ro` names the file once and raises this; every
    caller already reads a raising store as a dash."""


def _store_is_tableless(path) -> bool:
    """True when this file is a store that will only ever raise.

    One raw ``sqlite_master`` peek, read-only: 0 bytes, a non-database
    (``file is not a database``), or a database with zero tables all mean
    the public door raises its table-not-found on every 5 s tick forever.
    An OSError reading the file is NOT a verdict — the door judges that
    itself, as before."""
    try:
        if os.path.getsize(path) == 0:
            return True
        with contextlib.closing(
                sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                timeout=1)) as conn:
            return conn.execute(
                "SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None
    except sqlite3.OperationalError:
        # Locked or momentarily unopenable is not "no tables": the door judges.
        return False
    except sqlite3.Error:
        return True
    except OSError:
        return False


def _open_store_ro_precheck(path):
    """Skip + name a table-less store once per process (t_075ed406).

    The door correctly refuses to create/migrate a store, which means a
    0-byte ``state.db`` (one from August was enough) raised
    table-not-found every tick of the live loop — a full traceback each
    5 s. One skip, one named WARN, forever-quiet afterwards."""
    if _store_is_tableless(path):
        if path not in _STORE_SKIPPED:
            _STORE_SKIPPED.add(path)
            log(f"kanban monitor: skipping session store {path} — "
                "empty database (no tables); named once", "WARN")
        raise StoreSkipped(path)


def _note_store_unreadable(reason):
    """Remember the last whole-door failure; WARN once per process, not per tick."""
    _STORE_READ["reason"] = str(reason)
    if not _STORE_READ["warned"]:
        _STORE_READ["warned"] = True
        log(f"kanban monitor: session stores unreadable: {reason}", "WARN")


def _clear_store_note():
    if _STORE_READ["reason"] and _STORE_READ["warned"]:
        _STORE_READ["reason"] = ""
        _STORE_READ["warned"] = False


@contextlib.contextmanager
def _open_store_ro(path):
    """One read-only public handle over one session store, closed on exit."""
    _open_store_ro_precheck(path)
    try:
        ns = _load_persistence()
    except Exception as e:  # noqa: BLE001 — the ONE failure worth a WARN:
        # no storage interface at all means every store reads as a dash,
        # which otherwise looks exactly like an empty fleet.
        _note_store_unreadable(f"{type(e).__name__}: {e}")
        raise
    _clear_store_note()
    # A str target would read as a PROFILE NAME to the door — only a Path
    # naming an existing file (or named state.db) opens as a database path.
    with hermes_import.agent_tree_on_path(_hermes_agent_path()):
        with ns["open_reader"](ns["path"](path)) as store:
            yield store


_ROW_FIELDS = ("session_id", "source", "started_at", "ended_at",
               "last_activity_at", "last_activity_description",
               "input_tokens", "output_tokens",
               "cache_read_tokens", "cache_write_tokens")


def _project(record):
    """Plain-dict projection of a public ``SessionRecord`` — no Hermes type
    leaves this module, so callers and tests handle dicts only."""
    return {name: getattr(record, name, None) for name in _ROW_FIELDS}


class PublicStoreReader:
    """The three store facts this monitor reads, via the public 1.0.2 door.

    Injectable: every consumer takes ``reader=`` and defaults to the module's
    own :data:`PUBLIC_STORE_READER`, so a test hands rows directly instead of
    writing a store the door would (correctly) refuse to recognise.
    """

    def row_by_id(self, path, session_id):
        """One projected row by identity, or None for no such row."""
        with _open_store_ro(path) as store:
            record = store.sessions.get(session_id)
        return None if record is None else _project(record)

    def rows(self, path):
        """Every stored session row, ascending ``started_at`` — compact
        listing, no per-row preview subqueries (the documented bulk-scan
        shape)."""
        ns = _load_persistence()
        query = ns["query"](include_children=True, include_archived=True,
                            include_hidden=True, include_pinned=True,
                            include_subagents=True,
                            project_compression_tips=False,
                            order=ns["order"].STARTED_AT)
        with _open_store_ro(path) as store:
            entries = store.sessions.list_sessions(
                query, ns["window"](limit=None),
                compact_rows=True, include_preview=False)
        return [_project(e.session) for e in entries]

    def live_turns(self, path):
        """Projected rows for sessions holding a live turn lease (a
        dead-holder lease is already gone from the public listing)."""
        with _open_store_ro(path) as store:
            ids = store.coordination.list_active_turn_lease_ids()
            out = []
            for sid in ids:
                record = store.sessions.get(sid)
                if record is not None:
                    out.append(_project(record))
        return out


#: The default reader every consumer uses unless a test injects one.
PUBLIC_STORE_READER = PublicStoreReader()


def _open_board_ro(kanban_db, board, multi=True):
    """A read-only connection to exactly ``board``, without ``hermes_state``.

    ``kanban_db.connect_closing()`` is the WRITE-capable door: it runs schema
    init/migrations and a writability preflight, and that preflight imports
    ``hermes_state`` (``kanban_db_connect.py:766``). The brew libexec venv does
    not ship that module, so every board read under ``/opt/homebrew/bin/hscc``
    used to fail with ``No module named 'hermes_state'`` (t_a594ce03) even
    though a monitor only needs SELECTs.

    Hermes stays the only path authority: ``board_pin.resolve_board_db_path``
    asks its ``kanban_db_path(board=...)`` (scrubbing a worker's
    ``HERMES_KANBAN_DB`` pin when it would outrank the board we named), and the
    file is opened ``mode=ro`` exactly like :func:`_open_ro` already does for
    session stores. A lib without that resolver (a minimal injected fake, or a
    Hermes predating it) falls back to the old ``board_pin.open_board`` call
    unchanged. The direct open also removes the monitor's schema-init write
    from every 5 s tick, which is the right shape for a read-only view.
    """
    if multi and board is not None:
        try:
            path = board_pin.resolve_board_db_path(kanban_db, board)
        except Exception:  # noqa: BLE001 — resolver failure = use the old door
            path = None
        if path:
            return _open_ro(path)
    return board_pin.open_board(kanban_db, board, multi=multi)


def attach_tokens(data, hermes_home=None, now=None, ledger_path=None,
                  reader=None):
    """Add worker-session token counts to a ``collect()`` result, in place.

    Each running card gets ``tok_in``/``tok_out``/``tok_cached`` from ITS OWN
    worker session and ``tok_match`` says how that session was found. ``tok_in``
    is the FULL prompt — ``input_tokens`` + ``cache_read_tokens`` +
    ``cache_write_tokens`` — the same quantity the engine side calls
    ``prompt_tokens_total``, so a card's row here and the cluster monitor agree
    by definition (the old pair summed ``input_tokens`` alone, which is only the
    ~12 % uncached remainder of a warm fleet — measured: engine prompt 2110 M
    vs session ``input`` 230 M of 1915 M total). ``tok_cached`` is
    ``cache_read_tokens``, the share the renderer prints as a %.

    ``"session"`` — the run's ``owner_admitted`` event named the session, so it
    is read by identity (one ``sessions.get``). This is the normal v0.23 path
    and the listing does not run at all: several cards claimed in the same
    second under one profile are otherwise indistinguishable, and were reported
    as one shared token pair.

    ``"window"`` — labelled FALLBACK only, for a run with no ``owner_admitted``
    event yet (the owner admits ~2 s after the claim): the first
    ``source='kanban'`` session its profile opened within ``SESSION_MATCH_S`` of
    the run's claim. A guess, and it is only ever used when identity is absent.

    Either way the row is honestly blank (``None`` → dash, ``tok_match`` None)
    when nothing matched — including a store the public door cannot read,
    where no half-quantity is kept.
    ``data["tokens"]`` holds the 24 h / 7 d totals per group
    (``_token_windows``: workers / scheduled / orchestrators / total, each session
    charged to the windows it was *active* in) and ``data["tokens_24h"]`` is that
    table's workers/24 h cell — the same list object, not a second measurement.
    The databases are read through the read-only public door; the one write is
    the orchestrator token ledger. An unreadable database is skipped, never
    raised. ``reader`` overrides the public door wholesale (tests).
    """
    home = hermes_home or HERMES_HOME
    now_s = int(now if now is not None else time.time())
    store = reader or PUBLIC_STORE_READER
    for r in data["running"]:
        r["tok_in"] = r["tok_out"] = r["tok_cached"] = r["tok_match"] = None
        # The owner's own path when its event named one, else the profile default.
        path = r.get("session_db") or _state_db_path(home, r["worker"])
        if not os.path.exists(path):
            continue
        sid = r.get("session_id")
        try:
            if sid:
                row, match = store.row_by_id(path, sid), "session"
            elif r.get("started_at"):
                lo = r["started_at"] - 5
                hi = r["started_at"] + SESSION_MATCH_S
                hits = [x for x in store.rows(path)
                        if x["source"] == "kanban" and x["started_at"] is not None
                        and lo <= x["started_at"] <= hi]
                row = min(hits, key=lambda x: x["started_at"]) if hits else None
                match = "window"
            else:
                continue
        except Exception:  # noqa: BLE001 — a store the door cannot read is a dash
            continue
        if row:
            r["tok_in"] = ((row["input_tokens"] or 0) + (row["cache_read_tokens"] or 0)
                           + (row["cache_write_tokens"] or 0))
            r["tok_out"] = row["output_tokens"]
            r["tok_cached"] = row["cache_read_tokens"] or 0
            r["tok_match"] = match
    paths = [_state_db_path(home, None)]
    try:
        paths += [os.path.join(e.path, "state.db")
                  for e in os.scandir(os.path.join(home, "profiles")) if e.is_dir()]
    except OSError:
        pass
    data["tokens"] = _token_windows(paths, now_s, ledger_path, reader=reader)
    # One number, one measurement. `tokens_24h` is the table's own workers/24 h cell
    # rather than a second query with its own window semantics: it stays because
    # `--json` has carried it since 2.14.0, and it can no longer disagree with the
    # table the way the old one did — that version summed `source='kanban'` rows by
    # `started_at` here while the table summed them over a different source set, so
    # the same window had two totals on one screen.
    data["tokens_24h"] = data["tokens"]["workers"]["24h"]
    return data


# ── token windows ──────────────────────────────────────────────────────────
#
# What the store actually holds, measured on this host against Hermes
# v0.23.0+7.g0458811 (50 stores, every one opened read-only):
#
# * `messages.token_count` is NULL in all **595,776** message rows — the column
#   exists next to `timestamp` and has never been written. So there is no way to
#   attribute a token to a moment inside a session; a per-message windowed sum
#   would be a fabricated split, not a measurement.
# * `session_model_usage` (all 50 stores, 7,810 rows) does carry input/output/
#   cache/reasoning per `(session_id, model)`, but its only time columns are
#   `first_seen`/`last_seen`: one UPSERTed aggregate row per session and model,
#   no per-call time. It cannot answer "what did this weeks-old REPL spend in the
#   last 24 h" either.
#
# So Hermes stores lifetime totals per session and nothing time-resolved, and the
# 24 h / 7 d figures for anything long-lived stay the *growth of those totals
# between samples the monitor itself keeps in a small ledger* — "since <first
# sample>" until it has a week of them. What a window can honestly mean for the
# rest is a rule, not a split: a session's lifetime total is charged whole to
# every window it was **active** in, `COALESCE(last_activity_at, ended_at,
# started_at) >= window_start`. That predicate is a strict superset of the old
# `started_at >= window_start`, so it only ever adds a session that really did
# work inside the window: measured here, the old one missed 7 kanban sessions
# (58,501,630 in / 684,357 out) that started 7.06 d ago and were active inside
# 7 d. A still-running session can appear in both windows — nothing splits it —
# which is why the table says so out loud (`token_table`) and `--json` carries it
# in `tokens.meta.attribution`.

WINDOWS = (("24h", 86400), ("7d", 7 * 86400))
#: NEW-KEY LEDGER — do not point a pre-cache-key file at this path and do not
#: point this path back at the old one. Samples used to be
#: `[now, in_without_cache, out]`; a sample is now `[now, full_prompt_in, out,
#: cache_read]`, where the in element already contains the cache. Differencing a
#: window across the two shapes silently reads the old uncached remainder plus
#: the new full prompt as ONE growth, so `_update_ledger` accepts only 4-element
#: samples and the file name changed: the old `kmon_orch_tokens.json` is left
#: untouched as history (and prunes itself out of any reader's view), and growth
#: restarts from the first new-key sample.
LEDGER_PATH = os.path.expanduser("~/.hscc/state/kmon_orch_tokens_v2.json")
LEDGER_STEP_S = 300          # one sample per 5 min is plenty for a 24 h window

#: Machine work a card asked for: the dispatched card itself, the subagents it
#: delegated, and one-shots. `cron` is deliberately NOT here — a scheduled job is
#: nobody's card. It used to be billed as orchestrator use, together with every
#: other source (`source NOT IN ('kanban','cron')` swept `subagent`, `telegram`
#: and anything unrecognised into that one row), which is why the two rows did not
#: add up to what they claimed.
WORKER_SOURCES = ("kanban", "subagent", "oneshot")
#: Scheduler runs: neither a card nor an operator, so they get a row of their own
#: instead of hiding inside one of the other two.
SCHEDULED_SOURCES = ("cron",)
#: The third group is the complement, never a list: `cli`/`local` REPLs,
#: `telegram` chats, a NULL source, and any source hermes invents later. A
#: complement keeps `total` honest — the old catch-all lost NULL-source rows
#: because SQL `NOT IN` yields NULL (not TRUE) for them, i.e. they vanished from
#: every row rather than being billed anywhere. Census over the 51 stores on this
#: host: cron 3620, kanban 1895, cli 1526, telegram 103, subagent 54, oneshot 3,
#: local 2, NULL 0 — no other value exists here today.
GROUPS = ("workers", "scheduled", "orchestrators")


def group_of(source):
    """The one token-table group a session source is billed to.

    A partition, not a preference: every source — NULL included — lands in
    exactly one group, and `total` in the renderer is the sum of these three
    rows. The suite walks the measured census through this function, so a future
    source cannot quietly join `workers` or disappear.
    """
    if source in WORKER_SOURCES:
        return "workers"
    if source in SCHEDULED_SOURCES:
        return "scheduled"
    return "orchestrators"


def _active_since(row, window_start):
    """The old ``COALESCE(last_activity_at, ended_at, started_at) >= ?`` predicate.

    A session counts in a window when it MOVED inside it, not when it began
    (see the block above ``WINDOWS``); first non-``None`` cell wins, exactly as
    SQL COALESCE did, and a row with no stamp at all is not active.
    """
    ts = row["last_activity_at"]
    if ts is None:
        ts = row["ended_at"]
    if ts is None:
        ts = row["started_at"]
    return ts is not None and ts >= window_start


def _row_sums(row):
    """The old three-column SUM inputs for one row: full prompt, out, cache."""
    return ((row["input_tokens"] or 0) + (row["cache_read_tokens"] or 0)
            + (row["cache_write_tokens"] or 0),
            row["output_tokens"] or 0,
            row["cache_read_tokens"] or 0)


def _sum_tokens(store, paths, now_s):
    """Read every store once and return the five sums the window table needs.

    ``{(key): [in, out, cache_read]}`` for the same keys the old SQL served —
    ``("workers"|"scheduled", "24h"|"7d")`` and ``("orchestrators", "cum")``.
    One listing per database for the whole window set: this scans ~50 stores
    every tick, and the four window queries used to open each of them four
    separate times. A store the door cannot read (absent, 0-byte, garbage,
    locked) is skipped, never raised; returns ``None`` when NO store answered,
    which is how "there is no state.db here" reaches the renderer as a dash
    rather than a zero.
    """
    keys = [(g, name) for g in ("workers", "scheduled") for name, _ in WINDOWS]
    keys.append(("orchestrators", "cum"))
    total = {k: [0, 0, 0] for k in keys}
    answered = False
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            rows = store.rows(path)
        except Exception:  # noqa: BLE001 — old store, garbage, or locked: skip
            continue
        answered = True
        for row in rows:
            grp, per_row = group_of(row["source"]), _row_sums(row)
            if grp == "orchestrators":
                cell = total[("orchestrators", "cum")]
                cell[0] += per_row[0]
                cell[1] += per_row[1]
                cell[2] += per_row[2]
                continue
            for name, span in WINDOWS:
                if not _active_since(row, now_s - span):
                    continue
                cell = total[(grp, name)]
                cell[0] += per_row[0]
                cell[1] += per_row[1]
                cell[2] += per_row[2]
    return None if not answered else total


def _ledger_delta(samples, since_s):
    """Token growth over the samples at/after ``since_s`` (plus the one before).

    Summed step by step and floored at 0 per step, so a deleted session (the
    lifetime total drops) costs nothing instead of making the window negative.
    New-key samples are ``[now, full-prompt in, out, cache_read]``; all three
    quantities difference independently, so an old 3-element sample would raise
    IndexError here — which is why `_update_ledger` refuses to store one.
    """
    start = 0
    for i, s in enumerate(samples):
        if s[0] <= since_s:
            start = i
    window = samples[start:]
    delta = [0, 0, 0]
    for prev, cur in zip(window, window[1:]):
        for i in (1, 2, 3):
            delta[i - 1] += max(0, cur[i] - prev[i])
    return delta


def _update_ledger(path, now_s, cum):
    """Append ``[now, in, out, cache_read]`` at most every LEDGER_STEP_S; keep 8 days.

    New-key only: a 3-element sample is an OLD-key record (`in` without cache)
    and is DROPPED, never coerced or padded — mixing the two shapes in one file
    is the corruption this rewrite exists to prevent (see the note at
    LEDGER_PATH). Best effort otherwise: an unreadable or unwritable ledger
    just means no history.
    """
    try:
        with open(path) as fh:
            samples = [s for s in json.load(fh) if len(s) == 4]
    except (OSError, ValueError, TypeError):
        samples = []
    if not samples or now_s - samples[-1][0] >= LEDGER_STEP_S:
        samples.append([now_s] + list(cum))
        samples = [s for s in samples if s[0] >= now_s - 8 * 86400]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w") as fh:
                json.dump(samples, fh)
            os.replace(tmp, path)
        except OSError:
            pass
    return samples


def _token_windows(paths, now_s, ledger_path=None, reader=None):
    """``{"workers", "scheduled", "orchestrators", "meta"}`` with 24 h/7 d ``[in, out, cache_read]``.

    Every cell is a 3-list: ``in`` is the FULL prompt
    (``input_tokens + cache_read_tokens + cache_write_tokens`` — the same
    quantity the engine side counts as ``prompt_tokens_total``), ``out`` is
    ``output_tokens``, and ``cache_read`` is ``cache_read_tokens``, kept
    separate only so the renderer can show its share of ``in``.
    ``workers`` and ``scheduled`` are windowed sums over the sources ``group_of``
    puts in that group, and a session is in a window when it was **active** in it
    (``_active_since``) rather than when it began — see the block above
    ``WINDOWS``. ``orchestrators`` is the growth of the remaining sources between
    the monitor's own ledger samples, with ``since`` = the ledger's first sample
    when it covers less than 7 days; those are the sessions that outlive the
    windows and whose per-call time the store does not keep.

    ``total`` is these three rows added and nothing else is in them: the ledger's
    cumulative deliberately excludes ``WORKER_SOURCES`` + ``SCHEDULED_SOURCES`` so
    a card's tokens cannot be billed twice, and it includes NULL-source rows so
    nothing falls between the rows. ``reasoning_tokens`` is tracked by v0.23 and
    is still deliberately not shown — it is output-side, not part of the prompt.
    """
    vals = _sum_tokens(reader or PUBLIC_STORE_READER, paths, now_s)

    out = {"workers": {}, "scheduled": {}}
    for group in ("workers", "scheduled"):
        for name, _ in WINDOWS:
            out[group][name] = None if vals is None else vals[(group, name)]
    orch = {}
    cum = None if vals is None else vals[("orchestrators", "cum")]
    if cum is None:                                   # no readable store at all
        for name, _ in WINDOWS:
            orch[name] = None
    else:
        samples = _update_ledger(ledger_path or LEDGER_PATH, now_s, cum)
        if samples[0][0] > now_s - WINDOWS[-1][1]:
            orch["since"] = samples[0][0]
        for name, span in WINDOWS:
            orch[name] = _ledger_delta(samples, now_s - span)
    orch.setdefault("since", None)                    # full 7 d of history: no caveat
    out["orchestrators"] = orch
    out["meta"] = {
        "attribution": "a session's lifetime total, charged whole to every window it "
                       "was active in (COALESCE(last_activity_at, ended_at, started_at)); "
                       "the store has no per-call time, so nothing is split across windows",
        "groups": {"workers": list(WORKER_SOURCES),
                   "scheduled": list(SCHEDULED_SOURCES),
                   "orchestrators": "every other source, NULL included (cli, local, "
                                    "telegram) — growth between ledger samples"},
        "columns": "in = input + cache reads + cache writes — the full prompt, the "
                   "same quantity as vLLM prompt_tokens_total; out = output tokens; "
                   "cached = cache_read / in, as %; reasoning_tokens exists in v0.23 "
                   "and is not counted",
    }
    return out


# ── live turns (the orchestrators section) ─────────────────────────────────
#
# Hermes v0.23 starts a REPL as `python -I -c '<~10 KB bootstrap>' -p <profile>
# chat`, so `-p <profile> chat` sits at the far end of an argv that begins with
# the interpreter. The gate this section used to have — an argv[:2] entry naming
# `hermes` — matched nothing: measured 2026-11-09 with seven REPL processes alive
# (hscc-orch, ecofire-app-orch, ecofire-bc-orch, ecofire-flows-orch, sphoin-orch,
# micro-notify-orch, headless-display-orch) it returned [], and the section
# silently disappeared instead of showing a wrong answer. Decision D3: the
# session store is the authority, not `ps`, and no argv heuristic is kept.
#
# Turn liveness is still a store fact, but a PUBLIC one since t_4885e120:
# ``coordination.list_active_turn_lease_ids()`` names the sessions holding an
# unexpired lease, already dropping a lease whose holder process is dead (the
# raw-SQL era listed a dead process's lease until its TTL, i.e. up to a few
# minutes after it stopped being true). The lease's own ``acquired_at`` has no
# public reader, so ``turn_s`` is now the age of the session's
# ``last_activity_at`` — refreshed by every turn inside a live lease — labelled
# the same way. A `sessions` row alone still proves nothing, and ``ended_at``
# is still not consulted: 871 dead `source='cli'` rows on this host have
# ``ended_at IS NULL`` purely because they died before anything stamped it, and
# a live REPL keeps writing to a session already stamped ended (seen on
# ecofire-bc-orch).

#: Sessions that are a dispatched worker, a scheduler or a subagent run — never
#: an operator at a REPL. Census over the 51 stores on this host: `cron` 3617,
#: `kanban` 1893, `cli` 1526, `telegram` 103, `subagent` 54, `oneshot` 3,
#: `local` 2 — and both `local` rows are orchestrator REPL sessions (hscc-orch,
#: ecofire-flows-orch). A live REPL turn is `local` with `created_source='cli'`;
#: older REPL sessions are recorded as plain `cli`. So this is deliberately an
#: EXCLUDE list: an unknown or NULL source renders rather than vanishing, because
#: a false negative here is an empty panel that looks like an idle fleet.
NON_ORCHESTRATOR_SOURCES = ("kanban", "cron", "subagent", "oneshot")

_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _profile_stores(home):
    """Yield ``(profile, state.db path)`` for every session store: the root
    database is ``default``, every other one is a ``profiles/<name>/`` directory's
    own ``state.db``.

    The path is built from the scanned directory, not from ``_state_db_path``,
    for the same reason ``attach_tokens`` builds it that way: that helper maps
    the NAME ``default`` onto the root db, so a profile directory literally named
    ``default`` (which exists on this host) would otherwise be resolved to the
    root file — opening the root store twice and never opening that directory's
    own database at all.

    ``_known_profile`` still decides what may become a path. The name is now a
    scanned directory entry rather than a stranger's argv, but a profile store is
    only ever addressed by a plain token naming an existing profile directory.
    """
    yield "default", _state_db_path(home, None)
    try:
        with contextlib.closing(os.scandir(os.path.join(home, "profiles"))) as scan:
            entries = sorted(scan, key=lambda e: e.name)
    except OSError:
        return
    for e in entries:
        try:
            is_dir = e.is_dir()
        except OSError:
            continue
        if is_dir and _known_profile(home, e.name):
            yield e.name, os.path.join(e.path, "state.db")


def _known_profile(home, prof):
    """True only for a real profile name: a name never becomes a path unless it
    is a plain token naming an existing ``<home>/profiles/<name>`` directory (or
    ``default``), whoever or whatever produced the name."""
    if prof == "default":
        return True
    return bool(_PROFILE_RE.fullmatch(prof)) and os.path.isdir(
        os.path.join(home, "profiles", prof))


def _clean(text):
    """Strip control characters (ANSI escapes included) from argv/db strings;
    rich markup escaping alone does not neutralise them."""
    return None if text is None else _CONTROL_RE.sub("", str(text))


def attach_orchestrators(data, hermes_home=None, now=None, reader=None):
    """Add ``data["orchestrators"]``: one row per orchestrator holding a live turn.

    A row is a session whose public turn-lease listing still names it, read
    from the store that owns it: ``profile``, ``session`` (the session id),
    ``turn_s`` (age of the session's ``last_activity_at`` — see the section
    note), lifetime ``tok_in`` / ``tok_out`` and ``state``
    (``last_activity_description``). A REPL with no live lease is idle and is
    NOT listed — the section claims *in a turn right now*, which is what its
    ``(N running)`` header says. Turn liveness comes from the lease alone:
    ``ended_at`` is not consulted, because a live REPL keeps writing to a
    session already stamped ended (seen on ecofire-bc-orch) while 871 dead
    sessions on this host were never stamped at all.

    Worker-family sources (``NON_ORCHESTRATOR_SOURCES``) never render here, so a
    dispatched card's turn cannot masquerade as an orchestrator — a live kanban
    lease in a worker profile is exactly what a running card looks like from the
    store side.

    Read-only: every store goes through the public read-only door and nothing
    here writes. A store that is missing, unreadable, locked, or whose lease
    verb fails contributes no row and never raises — the rest of the view still
    renders.
    """
    home = hermes_home or HERMES_HOME
    now_s = int(now if now is not None else time.time())
    store = reader or PUBLIC_STORE_READER
    rows = []
    for prof, path in _profile_stores(home):
        if not os.path.exists(path):
            continue
        try:
            hits = store.live_turns(path)
        except Exception:  # noqa: BLE001 — old store, garbage, or locked: no row
            continue
        for h in hits:
            if h["source"] in NON_ORCHESTRATOR_SOURCES:
                continue
            rows.append({
                "profile": prof,
                "session": _clean(h["session_id"]),
                "turn_s": None if h["last_activity_at"] is None
                          else now_s - int(h["last_activity_at"]),
                "tok_in": h["input_tokens"], "tok_out": h["output_tokens"],
                "state": _clean(h["last_activity_description"])})
    rows.sort(key=lambda r: -(r["turn_s"] if r["turn_s"] is not None else -1))
    data["orchestrators"] = rows
    return data


def attach_merge_queue(data, board=None, registry_path=None, state_path=None,
                       now=None):
    """Add ``data["merge_queue"]``: the local queue's rows, project by project.

    One call to :func:`hscc_daemon.merge_queue.view` — the same read
    ``GET /v1/merge-queue`` serves — so the monitor's :func:`merge_queue_line`
    and the route can never disagree about a PR's position or state. Read-only:
    the ledger is parsed, never ticked. The full rows stay here (``--json``
    prints this dict), whatever the compact line chooses to show.
    """
    from hscc_daemon import merge_queue
    data["merge_queue"] = merge_queue.view(
        registry_path=registry_path, state_path=state_path, board=board,
        now=now)
    return data


# ── rendering ──────────────────────────────────────────────────────────────

def fmt_age(s) -> str:
    if s is None:
        return "-"
    s = max(0, int(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def beat_style(hb_s) -> str:
    """Colour for the Beat cell — the one place the staleness bar is applied.

    An UNKNOWN beat is not a healthy beat: `hb_s` is None only when the row has
    neither a heartbeat nor a start time at all, and `or 0` used to fold that into
    "0 s old" and paint it dim like a card that just beat. Named rather than
    inlined so `STALE_HEARTBEAT_S` has a test behind it (MON-23-FIELDS suspect 4).
    """
    if hb_s is None:
        return "warn"
    return "error" if hb_s > STALE_HEARTBEAT_S else "dim"


def cached_share(cell) -> str:
    """The cached share of a token cell, as ``"88%"``.

    A cell is ``[in, out, cache_read]`` with ``in`` already containing
    ``cache_read``; the share is ``cache_read / in``. A dash, not a 0 %, when
    there is no readable number behind it or no prompt to divide —
    ``None``-cell honesty is the same rule as everywhere else in this view.
    """
    if not cell:
        return "-"
    try:
        tok_in, cache_read = cell[0] or 0, cell[2] or 0
    except (TypeError, IndexError):
        return "-"
    if not tok_in:
        return "-"
    return f"{round(100 * cache_read / tok_in)}%"


def _plain_table() -> Table:
    # same borderless grid as `hscc cluster monitor --live`
    return Table(box=None, pad_edge=False, header_style="accent", padding=(0, 2, 0, 0))


def _title_col(t: Table, width):
    t.add_column("Title", no_wrap=True, overflow="ellipsis",
                 max_width=max(20, (width or 120) - 82))


_EVENT_STYLE = {"completed": "ok", "spawned": "dim", "blocked": "warn",
                "decomposed": "warn", "reclaimed": "warn",
                "block_loop_detected": "warn", "gave_up": "error",
                "crashed": "error", "timed_out": "error", "spawn_failed": "error",
                # MON-23-FIELDS: the kinds OUTCOME_KINDS newly admits. The
                # kernel's own alarms are errors — a protocol violation, a
                # suspected hallucination, an empty completion claim, a worker
                # the kernel had to reap out from under a live session, a
                # provider rate limit — and the review lane is a warn: it needs
                # someone, not a pager.
                "protocol_violation": "error",
                "suspected_hallucinated_references": "error",
                "completion_blocked_empty_result": "error",
                "completion_blocked_hallucination": "error",
                "terminal_worker_reaped": "error",
                "rate_limited": "warn",
                "changes_requested": "warn",
                "review_requested": "warn"}


def running_table(rows, width=None) -> Table:
    t = _plain_table()
    for col, just in (("Board", "left"), ("Card", "left"), ("Worker", "left"),
                      ("Run", "right"), ("Beat", "right"), ("Tokens", "right"),
                      ("Cached", "right")):
        t.add_column(col, justify=just, no_wrap=True)
    _title_col(t, width)
    for r in rows:
        run_style = "warn" if (r["run_s"] or 0) > LONG_RUN_S else "ok"
        tok = ("-" if r.get("tok_in") is None
               else f"{fmt_tokens(r['tok_in'])}/{fmt_tokens(r['tok_out'])}")
        cached = ("-" if r.get("tok_in") is None
                  else cached_share([r["tok_in"], 0, r.get("tok_cached") or 0]))
        t.add_row(esc(r["board"]), esc(r["id"]), esc(r["worker"]),
                  Text(fmt_age(r["run_s"]), style=run_style),
                  Text(fmt_age(r["hb_s"]), style=beat_style(r["hb_s"])),
                  Text(tok, style="dim"), Text(cached, style="dim"),
                  esc(r["title"]))
    return t


def orchestrators_table(rows, width=None) -> Table:
    t = _plain_table()
    for col, just in (("Profile", "left"), ("Session", "left"),
                      ("Turn", "right"), ("Tokens", "right")):
        t.add_column(col, justify=just, no_wrap=True)
    t.add_column("state", no_wrap=True, overflow="ellipsis",
                 max_width=max(20, (width or 120) - 72))
    for r in rows:
        tok = ("-" if r.get("tok_in") is None
               else f"{fmt_tokens(r['tok_in'])}/{fmt_tokens(r['tok_out'])}")
        t.add_row(esc(_clean(r["profile"])), esc(r.get("session") or "-"),
                  Text(fmt_age(r.get("turn_s")), style="ok"),
                  Text(tok, style="dim"), esc(_clean(r.get("state")) or "-"))
    return t


#: Lines the operator cannot infer from the numbers: WHICH SOURCE every number
#: comes from (the first line — so this view and the cluster monitor are
#: comparable at a glance, and no one reconciles 230 M against 2110 M again),
#: which source went into which row, and what the columns are made of. Kept
#: short on purpose — this pane lives in a tmux split and the running table
#: below it outranks a footnote.
TOKEN_NOTES = (
    "In/Out = Hermes session tokens (input + cache reads + cache writes) "
    "· in = full prompt = engine prompt_tokens_total",
    "workers = kanban+subagent+oneshot · scheduled = cron "
    "· orchestrators = the rest (cli/local/telegram/NULL)",
    "lifetime totals charged whole to each window a session was active in "
    "· in = input + cache reads/writes, out = output, cached = cache reads / in "
    "· reasoning not counted",
)


def token_rows(tokens) -> list:
    """``[(group, [[in, out, cache_read] per window]), …]`` — the table's rows as plain numbers.

    This is the only place the arithmetic lives, so the rendered `total` row and any
    check that "the three groups add up" read the same definition. A cell is ``None``
    when nothing was readable behind it (no ``state.db``, no ledger); `total` is
    ``None`` only when every group is, so a dash never becomes a zero. A payload from
    an older producer that carries fewer groups renders the groups it has.
    """
    groups = {g: (tokens.get(g) or {}) for g in GROUPS}

    def window_total(name):
        parts = [groups[g].get(name) for g in GROUPS]
        if all(p is None for p in parts):
            return None
        return [sum((p or [0, 0, 0])[i] for p in parts) for i in (0, 1, 2)]

    rows = [(g, [groups[g].get(name) for name, _ in WINDOWS]) for g in GROUPS]
    rows.append(("total", [window_total(name) for name, _ in WINDOWS]))
    return rows


def token_table(tokens) -> list:
    """The token block: one row per group, in/out/cached per window, notes, blank row.

    Three groups that add up to `total`, not two that overlap. The old table billed
    every source that was not `kanban` or `cron` — `subagent`, `telegram`, anything
    unrecognised — as orchestrator use and let `total` absorb them, so the rows
    could not be reconciled against the sources they were named after. `total` here
    is the sum of exactly these three rows (``token_rows``), and the notes say which
    source went into which row and what the cells are made of. A window's `in` is
    the full prompt (see ``_token_windows``); the cached column is the share of it
    served from the engine's prefix cache.
    """
    t = _plain_table()
    t.add_column("Tokens", no_wrap=True)
    for name, _ in WINDOWS:
        t.add_column(f"{name} in", justify="right", no_wrap=True)
        t.add_column(f"{name} out", justify="right", no_wrap=True)
        t.add_column(f"{name} cached", justify="right", no_wrap=True)
    for group, cells in token_rows(tokens):
        row = []
        for cell in cells:
            # cached_share answers '-' for a 2-element cell from an older
            # producer too (its cell[2] read raises IndexError by design):
            # render what the payload has, never invent a share
            row += ["-", "-", "-"] if cell is None else [
                fmt_tokens(cell[0]), fmt_tokens(cell[1]), cached_share(cell)]
        t.add_row(group, *row, style="" if group == "total" else "dim")
    notes: list[str] = list(TOKEN_NOTES)
    since = (tokens.get("orchestrators") or {}).get("since")
    if since:      # the 7 d orchestrator cell is really "since <when>", so say when
        notes[-1] += " · orch growth since " + datetime.datetime.fromtimestamp(
            since).strftime("%a %H:%M")
    return [t] + [Text(n, style="dim") for n in notes] + [Text("")]


def ready_table(rows, width=None) -> Table:
    t = _plain_table()
    for col, just in (("Board", "left"), ("Card", "left"), ("Worker", "left"),
                      ("Waiting", "right")):
        t.add_column(col, justify=just, no_wrap=True)
    _title_col(t, width)
    for r in rows:
        t.add_row(esc(r["board"]), esc(r["id"]), esc(r["worker"]),
                  Text(fmt_age(r["wait_s"]), style="warn" if r["wait_s"] > 1800 else "dim"),
                  esc(r["title"]))
    return t


def boards_table(boards) -> Table:
    t = _plain_table()
    t.add_column("Board", no_wrap=True)
    for col in STATUS_COLS + ("done 24h",):
        t.add_column(col.capitalize() if col != "done 24h" else "Done 24h",
                     justify="right", no_wrap=True)
    style = {"running": "ok", "ready": "warn", "blocked": "error", "triage": "warn"}
    for b in sorted(boards, key=lambda b: (-b["counts"].get("running", 0), b["name"])):
        c = b["counts"]
        if not any(c.get(s) for s in STATUS_COLS) and not b["done_24h"]:
            continue  # idle board: nothing open, nothing finished today
        cells = [Text(str(c.get(s, 0)), style=style.get(s, "") if c.get(s) else "dim")
                 for s in STATUS_COLS]
        t.add_row(esc(b["name"]), *cells, Text(str(b["done_24h"]), style="dim"))
    return t


def events_table(events, now_s) -> Table:
    t = _plain_table()
    for col, just in (("Ago", "right"), ("Board", "left"), ("Card", "left"),
                      ("Event", "left"), ("Worker", "left")):
        t.add_column(col, justify=just, no_wrap=True)
    t.add_column("Title", no_wrap=True, overflow="ellipsis", max_width=40)
    for e in events:
        t.add_row(fmt_age(now_s - e["at"]), esc(e["board"]), esc(e["id"]),
                  Text(e["kind"], style=_EVENT_STYLE.get(e["kind"], "")),
                  esc(e["worker"]), esc(e["title"]))
    return t


def merge_queue_table(rows) -> Table:
    """One project's merge-queue rows: FIFO position, PR, card, branch, state.

    NOT the monitor's rendering: since 2.17.5 both monitors print the ONE
    compact :func:`merge_queue_line` instead of a table per project. This
    renderer stays because it is the pinned reference the iOS merge-queue
    widget is checked against — ``ios-app/scripts/merge_queue_cli_parity.py``
    feeds the committed route fixture through it to write
    ``v1_merge_queue.cli.json``, and the decode gate compares
    ``MergeQueueTableReading`` against that golden. Delete it and that gate
    goes red without the CLI changing a pixel.
    """
    t = _plain_table()
    for col, just in (("Pos", "right"), ("PR", "right"), ("Card", "left"),
                      ("Branch", "left"), ("State", "left"), ("Age", "right"),
                      ("Last result", "left")):
        t.add_column(col, justify=just, no_wrap=True)
    state_style = {"queued": "dim", "waiting": "dim", "rebasing": "warn",
                   "gating": "warn", "merging": "warn",
                   "ci-pending": "warn", "resolve": "error",
                   "merged": "ok", "failed": "error"}
    for r in rows:
        state = str(r.get("state") or "failed")
        pos = "-" if r.get("position") is None else str(r["position"])
        pr = "-" if r.get("pr") is None else f"#{r['pr']}"
        result = r.get("last_result") or "-"
        detail = r.get("detail")
        if detail and not result:
            result = str(detail)
        t.add_row(
            Text(pos, style="dim"), esc(pr), esc(r.get("card") or "-"),
            esc(r.get("branch") or "-"),
            Text(state, style=state_style.get(state, "")),
            Text(fmt_age(r.get("age_s")), style="dim"),
            esc(str(result).replace("\n", " ")))
    return t


# ── merge queue: the one global line ───────────────────────────────────────
#
# A card's work is not finished when its worker completes: it is finished when
# the PR lands. Both monitors used to say so with a table per project (this
# file) or a block of lines per project (`cards_live`), which read as
# hscc-only and ate a third of a short pane. They now share ONE formatter:
# a single `mq` line covering every enabled project that has something in it.
#
#     mq  hscc #726 gating 12m · 9q · 7w · last #733 merged 5m
#
# One segment per project, ` | ` apart, each `<proj> #<pr> <stage> <age> · Nq ·
# Mw` (`idle` in place of the PR when nothing is claimed), plus the project's
# last terminal outcome. The per-PR rows and their stored errors are GONE by
# design — `hscc merge-queue list <proj>` carries them, and `--json` still
# carries the whole read model. Read-only by construction: the data comes from
# :func:`attach_merge_queue` → :func:`merge_queue.view`, never ticked.

#: The stages the daemon stamps on its in-flight claim (the live subset of
#: ``merge_queue.MERGE_QUEUE_STATES``). Anything else a row carries is a queued
#: entry or a terminal outcome, never "what the queue is doing right now".
#: ``claimed`` is listed because the daemon's own stage vocabulary may reach the
#: ledger before a real one does; an unknown stage is simply not in-flight.
MQ_FLIGHT_STAGES = ("claimed", "rebasing", "gating", "merging", "ci-pending")

#: The label the line opens with. Short on purpose: it is the same fact in both
#: monitors and the row it lives on is shared with other sections.
MQ_LABEL = "mq"


def _pr(value) -> str:
    """A PR number as the queue line prints it: ``#747``, or ``-`` when unknown."""
    return "-" if value is None else f"#{value}"


def _iso_age_s(value, now) -> int | None:
    """Seconds since an ISO stamp (naive stamps are UTC, as the ledger writes
    them), or None when there is nothing to age.

    Only the queue's ``last`` record needs this: the rows arrive with their
    ``age_s`` already computed by the read model.
    """
    if not value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return max(0, int(now - stamp.timestamp()))


def merge_queue_projects(data) -> list[tuple]:
    """``[(name, project, in_flight_row)]`` for the projects the line covers.

    A project shows when the queue is ENABLED for it and there is SOMETHING IN
    IT — a queued entry, a wait-listed entry or a live claim. A stale ``last``
    alone is not "in it": a PR that merged yesterday must not hold the line
    open forever, and a project with nothing in it has nothing to say (rule 2
    of the operator's spec: the line is hidden entirely when no enabled project
    has anything queued, waiting or in flight). ``enabled`` comes from the read
    model, so an unregistered or registry-invisible project is treated as off —
    the same posture ``hscc merge-queue status`` prints (``disabled``), rather
    than this view inventing its own eligibility rule.
    """
    mq = (data or {}).get("merge_queue") or {}
    out = []
    for name, proj in (mq.get("projects") or {}).items():
        if not isinstance(proj, dict) or not proj.get("enabled"):
            continue
        rows = [r for r in (proj.get("rows") or []) if isinstance(r, dict)]
        flight = next((r for r in rows
                       if r.get("state") in MQ_FLIGHT_STAGES), None)
        if (flight is None
                and not (proj.get("queue_len") or proj.get("waiting_len")
                         # A hold IS something in it: a parked PR with a reason
                         # is state an operator has to see even when nothing
                         # else is queued (t_662753d6).
                         or proj.get("held_len"))):
            continue
        out.append((name, proj, flight))
    return out


def merge_queue_line(data, width=None, now=None, muted="dim") -> Text | None:
    """The whole local merge queue as ONE line, or ``None`` when there is none.

    ``data`` is a monitor's data dict (``data["merge_queue"]`` as
    :func:`attach_merge_queue` leaves it). ``width`` is the terminal width the
    line has to live in — over it, every ``· last …`` cell goes first (history,
    not state), then whole projects from the END, counted by a ``+N proj``
    marker; a single project that still overflows is cropped, never wrapped
    onto a second row. ``muted`` is each view's own grey so the line matches the
    foot it is printed in (``cards_live`` passes its ``MUTED``).

    The line is built from the read model's own fields and nothing else, so it
    cannot disagree with ``GET /v1/merge-queue``; a missing, unreadable or
    corrupt ledger simply has no projects and returns ``None``.
    """
    projects = merge_queue_projects(data)
    if not projects:
        return None
    now_s = time.time() if now is None else float(now)

    def segment(name, proj, flight):
        """(the project's always-on text, its droppable `· last …` text)."""
        main = Text()
        main.append(esc(str(name)), style=muted)
        if proj.get("paused"):
            # The one flag kept from the old per-project title: a queue that is
            # paused explains why nothing moves, and it costs nine characters.
            main.append(" (paused)", style="warn")
        if flight is None:
            main.append(" idle", style=muted)
        else:
            main.append(f" {_pr(flight.get('pr'))} ", style=muted)
            # The stage is the one live thing on the line: the same warn the
            # queue table gave a rebasing/gating/merging row.
            main.append(f"{flight.get('state')} {fmt_age(flight.get('age_s'))}",
                        style="warn")
        main.append(f" · {int(proj.get('queue_len') or 0)}q"
                    f" · {int(proj.get('waiting_len') or 0)}w", style=muted)
        held = [h for h in (proj.get("held") or []) if isinstance(h, dict)]
        if held:
            # A hold is state, not history, so it lives in the always-on part of
            # the cell — with its reason, which is the difference between a hold
            # and a PR that simply vanished from the queue (t_662753d6).
            cell = f" · held {_pr(held[0].get('pr'))}"
            reason = " ".join(str(held[0].get("reason") or "").split())
            if reason:
                cell += f" {reason[:32]}" + ("…" if len(reason) > 32 else "")
            main.append(cell, style=muted)
            if len(held) > 1:
                main.append(f" +{len(held) - 1}", style=muted)
        last = proj.get("last")
        tail = None
        if isinstance(last, dict) and last.get("pr") is not None:
            tail = Text(style=muted)
            tail.append(f" · last {_pr(last.get('pr'))}"
                        f" {last.get('result') or '-'}"
                        f" {fmt_age(_iso_age_s(last.get('at'), now_s))}")
        return main, tail

    segs = [segment(name, proj, flight) for name, proj, flight in projects]

    def build(kept, with_last):
        line = Text(no_wrap=True, overflow="crop")
        line.append(f"{MQ_LABEL}  ", style="title")
        for i, (main, tail) in enumerate(kept):
            if i:
                line.append(" | ", style=muted)
            line.append_text(main)
            if with_last and tail is not None:
                line.append_text(tail)
        return line

    line = build(segs, True)
    if width and len(line) > width:
        line = build(segs, False)                    # 1. drop every `last …`
    if width and len(line) > width and len(segs) > 1:
        keep = len(segs)                             # 2. drop whole projects
        while keep > 1:
            keep -= 1
            probe = build(segs[:keep], False)
            probe.append(f"  +{len(segs) - keep} proj", style=muted)
            if len(probe) <= width:
                line = probe
                break
    return line


def board_error_panel(errors, title="board read failed"):
    """A loud red panel listing EVERY board-read error.

    Used when a pass read no boards at all: the calm ``no worker is running``
    line describes a healthy idle fleet, and on a blind install (t_a594ce03:
    all 23 boards ``No module named 'hermes_state'``) it was the only thing an
    operator saw. A panel is deliberately used instead of the old footer slice
    so no error is truncated to the last two lines.
    """
    body = Group(*(Text(esc(err), style="error") for err in errors))
    return Panel(body, title=Text(title, style="error"),
                 border_style="error")


def render(data, interval=DEFAULT_INTERVAL, snapshot=False, width=None, height=None) -> Group:
    cap, per = data["caps"]
    n_run = len(data["running"])
    used = f"{n_run}/{cap}" if cap else str(n_run)
    full = cap is not None and n_run >= cap
    when = "snapshot (use --live to refresh)" if snapshot else f"every {interval}s"
    stamp = datetime.datetime.fromtimestamp(data["at"]).strftime("%H:%M:%S")
    head = Text(f"hscc kanban monitor — {len(data['boards'])} board(s) — ", style="title")
    head.append(f"{used} slots", style="error" if full else "title")
    if per:
        head.append(f" (≤{per}/profile)", style="dim")
    head.append(f" — {when} — {stamp}", style="title")
    parts = [head]
    # One token surface, not two. The old view could print a `tokens 24h in …` line
    # *and* the table, from two different queries over two different source sets, and
    # leave the operator to reconcile them; the table is the only token output now and
    # the `tokens_24h` key is one of its own cells (see `attach_tokens`).
    tok_lines = token_table(data["tokens"]) if data.get("tokens") else []
    parts += tok_lines
    # when every slot is taken the ready cards on other boards strand
    # silently — the one case worth a line of its own
    warn = full and bool(data["ready"])
    if warn:
        parts.append(Text("global cap full: other boards' ready cards wait", style="warn"))
    blind = not data["boards"] and bool(data["errors"])
    if data["running"]:
        parts.append(running_table(data["running"], width))
    elif not blind:
        parts.append(Text("no worker is running", style="dim"))
    if blind:
        parts.append(board_error_panel(data["errors"]))
    tok_height = sum(r.row_count + 1 if isinstance(r, Table) else 1 for r in tok_lines)
    used_lines = (1 + (1 if warn else 0) + tok_height
                  + (len(data["running"]) + 1 if data["running"]
                     else (len(data["errors"]) + 3 if blind else 1)))
    # Optional sections in priority order; in a short pane (`--live` in a tmux
    # split) the lower ones are dropped instead of scrolling the view.
    live_boards = [b for b in data["boards"]
                   if any(b["counts"].get(c) for c in STATUS_COLS) or b["done_24h"]]
    optional = []
    orchs = data.get("orchestrators")
    if orchs:
        optional.append((len(orchs) + 3, [
            Text(""), Text(f"orchestrators ({len(orchs)} running)", style="title"),
            orchestrators_table(orchs, width)]))
    if data["ready"]:
        optional.append((len(data["ready"]) + 3, [
            Text(""), Text(f"ready, waiting for a slot ({len(data['ready'])})", style="title"),
            ready_table(data["ready"], width)]))
    optional.append((len(live_boards) + 3, [
        Text(""), Text("boards", style="title"), boards_table(data["boards"])]))
    mq_line = merge_queue_line(data, width=width)
    if mq_line is not None:
        # One row for every enabled project with something in the queue — the
        # old view spent three rows per project on a title, a blank and a
        # table, and printed only when the project happened to be hscc.
        optional.append((2, [Text(""), mq_line]))
    if data["events"]:
        optional.append((len(data["events"]) + 3, [
            Text(""), Text("last hour", style="title"), events_table(data["events"], data["at"])]))
    budget = None if height is None else height - used_lines - len(data["errors"]) - 1
    for need, section in optional:
        if budget is not None and need > budget:
            break
        parts += section
        if budget is not None:
            budget -= need
    if not blind:
        for err in data["errors"]:
            parts.append(Text(esc(err), style="error"))
    if not snapshot:
        parts.append(Text("Ctrl-C to quit", style="dim"))
    return Group(*parts)


def run_live(console, interval: int = DEFAULT_INTERVAL, board: str | None = None,
             kanban_db=None) -> int:
    from rich.live import Live

    try:
        with Live(console=console, auto_refresh=False, screen=False) as live:
            while True:
                data = attach_merge_queue(attach_orchestrators(attach_tokens(collect(
                    kanban_db=kanban_db, board=board, registered_only=True))),
                    board=board)
                live.update(render(data, interval, width=console.width, height=console.height),
                            refresh=True)
                time.sleep(interval)
    except KeyboardInterrupt:
        return 0
