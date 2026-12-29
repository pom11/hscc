"""hscc kanban blocked — SHOW why a card is blocked and recover it.

Hermes' operator-driven ``reclaim_task`` CANNOT recover a ``blocked`` card.
Its early guard — ``hermes_cli/kanban_db.py``::

    if row["status"] != "running" and row["claim_lock"] is None:
        return False   # Nothing to reclaim — already ready / blocked / done.

— returns False whenever a task is NOT running AND has no ``claim_lock``.
That is exactly the state the dispatcher's circuit-breaker auto-block leaves
tasks in (``status='blocked'`` with ``claim_lock=NULL``; on the 1.0.2 runtime
the auto-block write lands in ``hermes_cli/kanban_db_dispatch.py``'s
``_record_task_failure``, which clears the lock, never sets ``block_kind``
and posts no comment — hence "blocked with no reason"). Both are quoted as
CODE, not line numbers — the offsets moved with the 1.0.2 restructure, and
the pre-1.0.2 numbers this docstring used to carry went stale with it.
Reproduced live on card t_ab177036: ``kdb.reclaim_task()`` returned
False for two blocked cards, which had to be recovered with a direct DB update.

So this module gives the operator a WORKING recovery path: it uses the same
direct-DB-update mechanism (``status='blocked' → 'ready'``) that un-stuck the
cards, and it SHOWS why a card is blocked (``block_kind``, ``last_failure_error``,
plus block comments) before the operator decides to recover it.

CRITICAL reuse: like autodown's ``_has_active_work``, this module never
re-implements board enumeration. It reuses ``autodown._load_kanban_db_or_default``
for the import and ``autodown._enum_board_names`` (added by card t_e751e652)
for board slugs — forwarded to, never copied, so there is exactly one
enumeration in the tree. So the boards "that block autodown" are exactly
the boards "that blocked lists" — a divergence would be its own bug.

Recovery is NEVER automatic and NEVER bulk: ``--recover`` takes exactly ONE
task id, and only a human decides a blocked card is safe to re-run.

stdlib only. Wired into the ``hscc kanban`` group (see hscc.py::main and
kanban_cli.py::VALID_SUBCOMMANDS — this card coordinates with t_e751e652,
which owns that group).
"""

from __future__ import annotations

import datetime
import json
import sys

from hscc_daemon import autodown
from hscc_daemon import board_pin
from hscc_daemon import cli_theme as theme

HELP_TEXT = """\
HSCC kanban blocked — see WHY a card is blocked and recover it.

Autodown and the dispatcher can both leave cards ``blocked`` with little or no
explanation (the dispatcher's circuit-breaker auto-block sets ``block_kind``
NULL and posts no comment — Hermes behaviour, its 1.0.2 auto-block write
living in ``kanban_db_dispatch._record_task_failure``). Hermes'
``reclaim_task`` cannot recover such a card — its early guard
(``status != 'running'`` and ``claim_lock IS NULL`` -> False) refuses
exactly this state — so this verb provides a WORKING recovery path via the
same direct DB update that un-stuck those cards.

Usage: hscc kanban <subcommand> [args]

  hscc kanban blocked [--json]
                              List every BLOCKED task across ALL boards, with
                              why it's blocked (block_kind, last error, block
                              comments), oldest first.
  hscc kanban blocked --recover <task_id> [--reason <text>]
                              Recover exactly ONE blocked task to ready. Never
                              automatic, never bulk — a judgement call about
                              whether the work is safe to re-run.
  hscc kanban stale [--older-than <days>] [--json]   (card t_e751e652)
                              List non-terminal cards across all boards.
  hscc kanban pause <board>... [--reason <text>]
  hscc kanban resume <board>... | paused | enforce
                              Hold whole boards by project priority (reclaim
                              + block running/ready; resume restores exactly
                              those).
  hscc kanban monitor [--live] [--interval <s>] [--board <slug>]
                              Workers on every board: running, ready, counts,
                              last hour's outcomes (read-only).
  hscc kanban --help          This help
"""

# Flags that mean "print help, execute nothing" at the subcommand level
# (BROKEN B10, card t_a166be3d). Intercepted in cmd_kanban BEFORE dispatch.
SUB_HELP = ("--help", "-h")

# Per-subcommand help, printed INSTEAD of running the verb when --help/-h
# appears anywhere in that verb's argv (B10: the base only honoured --help as
# the GROUP's first token — `blocked --help` fell through into the listing
# branch and ran the whole board enumeration, which logged interlock WARNs and
# wrote ~/.hscc/daemon.log while "printing help"; `blocked --recover <id>` is
# the mutating sibling of the very same code path). Lines stay <= 78 columns,
# matching the api_cli / autodown_cli per-verb convention. Wording is verbatim
# from the group HELP_TEXT entries above — re-flowed, never reworded — and only
# flag-shaped bracket tokens are used (Rich eats bare-word brackets as markup).
SUBCOMMAND_HELP = {
    "blocked": """\
hscc kanban blocked [--json]

List every BLOCKED task across ALL boards, with why it's blocked
(block_kind, last error, block comments), oldest first.

  hscc kanban blocked --recover <task_id> [--reason <text>]
      Recover exactly ONE blocked task to ready. Never automatic,
      never bulk — a judgement call about whether the work is safe
      to re-run.

'--theme <name>' selects the human palette.""",
# No `stale` entry on purpose: that verb is owned by kanban_cli
# (t_e751e652) and cmd_kanban DELEGATES its --help there, so the wording
# has exactly one source in the tree. If kanban_cli is absent (the same
# ImportError window the dispatch already handles) the delegation reports
# that instead of printing help for a verb that does not exist here.
}


def _board_names(kanban_db, registered_only: bool = False):
    """Enumerate board slugs via the SAME seam autodown._has_active_work uses.

    One line, on purpose: this forwards to ``autodown._enum_board_names``
    (added by card t_e751e652, since merged) exactly the way the other
    consumers do (kill_switch.py, kanban_live.py, dispatcher_wedge.py). The
    enumeration — including the "lib that cannot list boards means the single
    ``default`` board" back-compat rule and the raise-on-failure contract — is
    owned by that helper, so there is one code path, not two.

    (GAP-C-2: this function used to carry an inline copy of the helper's body
    as a "not merged yet" fallback. That window closed when t_e751e652 merged,
    the copy never ran, and a second copy of the enumeration is exactly the
    divergence this module's CRITICAL reuse note forbids. Guarded by
    ``tests/test_kanban_blocked.py::TestBoardEnumerationSeam``.)
    """
    return autodown._enum_board_names(
        kanban_db, registered_only=registered_only)


def _age_days(created_at, now):
    """Human-friendly age of a task in (floor) days, from a unix created_at."""
    try:
        ts = float(created_at)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return max(0, int((now - ts) // 86400))


def _block_summary(row):
    """Short human string describing WHY a card is blocked, from its row."""
    parts = []
    kind = row["block_kind"] if "block_kind" in row.keys() else None
    err = row["last_failure_error"] if "last_failure_error" in row.keys() else None
    fails = row["consecutive_failures"] if "consecutive_failures" in row.keys() else None
    if kind:
        parts.append(f"kind={kind}")
    if fails:
        parts.append(f"{fails} consecutive failure(s)")
    if err:
        parts.append(f"error={err}")
    if not parts:
        return "(no block reason recorded)"
    return "; ".join(parts)


def _block_comments(conn, task_id, cap=5):
    """Return up to ``cap`` most-recent comments on a blocked task.

    Reads ``task_comments`` directly — hermes' own public ``list_comments``
    reads the same table, and this is the filter-and-cap over it that a
    listing needs — dropping the automatic resume/claim noise so the operator
    sees why the card is actually stuck. Tolerates any table shape a board
    has: a stubbed or legacy board degrades to "no comments", never an error.
    """
    out = []
    try:
        rows = conn.execute(
            "SELECT author, body, created_at FROM task_comments "
            "WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
            (task_id, cap + 8),
        ).fetchall()
    except Exception:
        return out
    for r in rows:
        author = r["author"] if "author" in r.keys() else None
        body = r["body"] if "body" in r.keys() else None
        body = (body or "").strip()
        if not body:
            continue
        if author in ("hscc-resume", "hermes"):
            continue
        out.append(body)
        if len(out) >= cap:
            break
    return out


def list_blocked_tasks(kanban_db=None, registered_only: bool = False):
    """List every BLOCKED task across all boards, with why, oldest first.

    Reuses autodown's enumeration: ``_load_kanban_db_or_default`` for the
    import + ``_board_names`` for board slugs (the same seam ``_has_active_work``
    uses). Returns ``{boards, tasks, errors}`` where each task dict carries
    ``board`` ``id`` ``status`` ``assignee`` ``age_days`` ``block_kind``
    ``why`` ``title`` ``comments``. Unreadable boards are captured in errors and
    never crash the listing.
    """
    if kanban_db is None:
        # t_4564c680: this is a documented list verb (``hscc kanban blocked``),
        # and the seam it borrows reports an unreachable library by appending a
        # WARN to ``$HSCC_HOME/daemon.log``. Borrow the logger for the ONE load
        # call so the read stays read-only; the reason stays in the ``errors``
        # payload below, and the WARN budget is deferred, not spent.
        with autodown.silent_read():
            kanban_db = autodown._load_kanban_db_or_default()
    if kanban_db is None:
        return {"boards": 0, "tasks": [], "errors": ["kanban lib unreachable"]}

    boards, multi = _board_names(kanban_db, registered_only=registered_only)
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    tasks = []
    errors = []

    for board in boards:
        try:
            # t_b014c2b8: read of the whole fleet — a worker shell's pin would
            # otherwise re-read one board once per slug.
            # Read-only door: this only SELECTs, and hermes' write door is a
            # WRITE path even for a caller that means to read — 1.0.2's
            # connect() runs schema init, column migrations and run backfills
            # inside the open. A listing has no business standing behind it.
            # Comments are read on the same connection, before it closes.
            # t_4dcb34e6: this door is advertised read-only, and a worker shell's
            # pin conflict is reported by ``board_pin._emit`` appending a WARN to
            # ``$HSCC_HOME/daemon.log`` — a file write inside the read. Borrow the
            # route for the open: the conflict still reaches the operator's stderr
            # (unconditionally, per ``board_pin._echo_muted_warn``) and ``_WARNED``
            # is given back rather than spent, so the daemon keeps its alarm.
            with board_pin.silent_read(), \
                    board_pin.open_board_ro(kanban_db, board, multi=multi) as conn:
                rows = conn.execute(
                    "SELECT id, assignee, created_at, block_kind, status, "
                    "last_failure_error, consecutive_failures, title "
                    "FROM tasks WHERE status = 'blocked'"
                ).fetchall()
                found = [(row, _block_comments(conn, row["id"])) for row in rows]
        except Exception as e:
            label = board if board else "default"
            errors.append(f"board {label!r} unreadable: {e}")
            continue

        for row, comments in found:
            tid = row["id"]
            tasks.append({
                "board": board if board else "default",
                "id": tid,
                "status": row["status"],
                "assignee": row["assignee"] if "assignee" in row.keys() else None,
                "age_days": _age_days(row["created_at"], now),
                "block_kind": (row["block_kind"]
                               if "block_kind" in row.keys() else None),
                "why": _block_summary(row) or "(no block reason recorded)",
                "title": (row["title"] if "title" in row.keys() else "") or "",
                "comments": comments,
            })
    # Oldest first (board hygiene's convention, matching the stale command):
    # the card that has sat blocked longest surfaces first.
    tasks.sort(key=lambda t: (t["age_days"] if t["age_days"] is not None else 0,
                              t["board"], t["id"]), reverse=True)
    return {"boards": len(boards), "tasks": tasks, "errors": errors}


def recover_blocked_task(task_id, reason=None, kanban_db=None):
    """Recover exactly ONE blocked task back to ``ready``.

    Hermes' ``reclaim_task`` cannot do this (see module docstring) and we must
    not patch Hermes, so recovery uses the SAME direct DB update the operator
    used to un-stick those cards, opened through Hermes' public
    ``connect_closing()`` door (via ``board_pin.open_board``). On the 1.0.2
    runtime a delegated child's board path is fenced READ-ONLY inside that
    door, so an accidental ``--recover`` from a worker shell fails closed at
    the door itself — the never-automatic rule is enforced by hermes, not
    only by this CLI's wording.

    Returns ``(label, True)`` on success (``label`` = board slug or 'default').
    Returns ``(None, False)`` when the id is not found on any board, or is not
    currently ``blocked`` (never mutate a non-blocked card). A ``reason`` (on
    the CLI: ``--reason``) is recorded as a durable comment + event so there is
    ALWAYS an audit trail for why the card was re-run.
    """
    if kanban_db is None:
        # t_4564c680: the ONE import-seam call this verb borrows. ``--recover``
        # is the mutating sibling of the listing, but this call is a read of
        # Hermes' library and the WARN it emits is the daemon's alarm, not this
        # command's. The mute is scoped to that single load (NOT the UPDATE
        # below), and the WARN budget is deferred rather than spent, so the
        # reason stays recorded in ``autodown._KANBAN_LOAD`` for the surface
        # that owns the answer (``hscc autodown status``).
        with autodown.silent_read():
            kanban_db = autodown._load_kanban_db_or_default()
    if kanban_db is None:
        return None, False

    boards, multi = _board_names(kanban_db)

    for board in boards:
        try:
            # t_b014c2b8: a write of a named task id, and ids repeat across
            # boards — under a worker's pin this UPDATE would flip a DIFFERENT
            # board's blocked card to ready (and log the recovery against the
            # board we named). Refuse instead, naming both values.
            with board_pin.open_board(kanban_db, board, multi=multi,
                                      mode="write") as conn:
                cur = conn.execute(
                    "UPDATE tasks SET status = 'ready', claim_lock = NULL, "
                    "claim_expires = NULL, worker_pid = NULL, "
                    "consecutive_failures = 0 "
                    "WHERE id = ? AND status = 'blocked'",
                    (task_id,),
                )
                if cur.rowcount != 1:
                    continue
                # Commit the status change NOW — Hermes' connect_closing does
                # not auto-commit, and we must not lose the recovery on close.
                conn.commit()
                _record_recovery(kanban_db, conn, task_id, reason, board)
            return (board if board else "default"), True
        except board_pin.BoardPinConflict:
            raise
        except Exception:
            # A write error on one board must not abort the scan.
            continue
    return None, False


def _record_recovery(kanban_db, conn, task_id, reason, board):
    """Append a durable 'recovered' event + a comment, best-effort.

    The comment goes through the loaded Hermes lib's PUBLIC ``add_comment``
    verb when it provides one (1.0.2: ``hermes_cli.kanban_db.add_comment`` —
    it writes the ``task_comments`` row, the paired ``commented`` event and
    its own commit), so the trail is written the way hermes writes it. A lib
    without that verb (an injected stub, a pre-verb Hermes) falls back to the
    direct ``task_comments`` insert. There is NO public append-event verb in
    any Hermes version — ``_append_event`` is private — so the ``task_events``
    ``recovered`` row stays a direct insert into the tables hermes'
    ``hermes kanban tail`` and ``build_worker_context`` read. Never raises.
    """
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    try:
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, 'recovered', ?, ?)",
            (task_id, json.dumps({"reason": reason, "board": board,
                                  "via": "hscc kanban blocked --recover"}),
             now_ts),
        )
    except Exception:
        pass
    body = (
        "Recovered from blocked to ready by operator (hscc kanban blocked "
        "--recover)."
        + (f" Reason: {reason}" if reason else "")
    )
    add_comment = getattr(kanban_db, "add_comment", None)
    if callable(add_comment):
        try:
            add_comment(conn, task_id, "hscc-recover", body)
            return
        except Exception:
            pass  # a public-verb failure degrades to the direct insert
    try:
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) "
            "VALUES (?, 'hscc-recover', ?, ?)",
            (task_id, body, now_ts),
        )
    except Exception:
        pass
    try:
        conn.commit()
    except Exception:
        pass


def _error(msg, json_mode):
    """Emit a clear error and return a non-zero exit code."""
    if json_mode:
        print(json.dumps({"error": msg, "exit": 1}))
    else:
        print(f"Error: {msg}", file=sys.stderr)
    return 1


def _strip_theme(args):
    """Remove ``--theme <name>`` / ``--theme=<name>`` tokens from an argv slice.

    ``--theme`` only selects the palette for the human view; it is not part of
    the machine ``--json`` contract. Mirrors ``autodown_cli._strip_theme`` so
    the kanban group honors the same flag via its own argv (hscc.py passes the
    kanban argv through unstripped). Returns ``(cleaned, theme_name_or_None)``.
    """
    theme_name = None
    cleaned = []
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--theme":
            if i + 1 < n:
                theme_name = args[i + 1]
                i += 2
                continue
            i += 1
            continue
        if a.startswith("--theme="):
            theme_name = a.split("=", 1)[1]
            i += 1
            continue
        cleaned.append(a)
        i += 1
    return cleaned, theme_name


def _console(theme_name=None, **kwargs):
    """A themed Console for the kanban human view (theme auto-detects).

    Applies the anti-collapse width convention: on a real TTY Rich uses the
    actual terminal width; on a non-tty stdout (pipe / capture) the console is
    fixed at width 200 so wide piped rows keep their content instead of
    wrapping (no explicit ``width=`` wins otherwise).
    """
    if sys.stdout.isatty():
        kwargs.pop("width", None)
    else:
        kwargs.setdefault("width", 200)
    return theme.make_console(theme_name, **kwargs)


def cmd_blocked(rest, json_mode, theme_name=None):
    """``hscc kanban blocked`` — list blocked cards or recover one.

    With ``--recover <id>`` recovers exactly ONE blocked card to ready (never
    automatic, never bulk; unknown/non-blocked id ⇒ clear error, non-zero
    exit). Otherwise lists every blocked task across all boards with why it is
    blocked, oldest first.
    """
    if "--recover" in rest:
        if rest.count("--recover") > 1:
            return _error("--recover takes exactly ONE task id", json_mode)
        i = rest.index("--recover")
        if i + 1 >= len(rest) or rest[i + 1].startswith("-"):
            return _error("--recover requires a task id", json_mode)
        task_id = rest[i + 1]
        reason = None
        if "--reason" in rest:
            j = rest.index("--reason")
            if j + 1 < len(rest):
                reason = rest[j + 1]
        # Exactly one target — reject stray positionals that aren't the
        # --recover id or a --reason value.
        positionals = [
            a for a in rest
            if not a.startswith("-")
            and a != task_id
            and a != reason
        ]
        if positionals:
            return _error("--recover recovers exactly ONE task", json_mode)
        try:
            label, ok = recover_blocked_task(task_id, reason=reason)
        except RuntimeError as e:
            return _error(str(e), json_mode)
        if not ok:
            return _error(
                f"cannot recover {task_id!r}: not found as a blocked task "
                "on any board", json_mode)
        if json_mode:
            print(json.dumps({"recovered": task_id, "board": label,
                              "reason": reason, "exit": 0}))
        else:
            msg = theme.esc(f"recovered {task_id} (board '{label}') to ready")
            if reason:
                # --reason is operator free text: DATA, markup-escaped.
                msg += f" — reason: {theme.esc(reason)}"
            _console(theme_name).print(theme.make_status_panel(
                msg, status="ok", title="kanban"))
        return 0

    # Otherwise: list blocked tasks on REGISTERED project boards only.
    result = list_blocked_tasks(registered_only=True)
    tasks = result["tasks"]
    # NESTED 07: a card the one-writer gate holds stays READY — it would be
    # invisible here forever. Design: the hold reason is shown in
    # `hscc kanban blocked`. Read through the same dispatch_gated plane the
    # 0021 carrier books; never a silent not-started.
    from . import gate_holds as _gh                            # noqa: PLC0415
    held = _gh.collect_holds(registered_only=True)

    if json_mode:
        print(json.dumps({
            "boards": result["boards"],
            "tasks": tasks,
            "errors": result["errors"] + held["errors"],
            "holds": held["holds"],
        }))
    else:
        console = _console(theme_name)
        if not tasks and not result["errors"] and not held["holds"] \
                and not held["errors"]:
            console.print(theme.make_status_panel(
                "no blocked cards on any board",
                status="ok", title="kanban"))
            return 0
        if tasks:
            table = theme.make_table("blocked cards")
            table.add_column("board", no_wrap=True)
            table.add_column("id", no_wrap=True)
            table.add_column("kind", no_wrap=True)
            table.add_column("age", justify="right", no_wrap=True)
            table.add_column("why")
            for t in tasks:
                kind = t["block_kind"] or "-"
                age = (f"{t['age_days']}d"
                       if t["age_days"] is not None else "?d")
                why = t["why"]
                for c in t["comments"]:
                    first = c.strip().replace("\n", " ")
                    if len(first) > 160:
                        first = first[:160] + "…"
                    why += "\ncomment: " + first
                # Board/id/kind/why are kanban-DB strings — a card title or a
                # block reason can quote a path with brackets. Escape the ROW.
                table.add_row(theme.esc(t["board"]), theme.esc(t["id"]),
                              theme.esc(kind), theme.esc(age), theme.esc(why))
            console.print(table)
        hold_lines = _gh.render_holds(held["holds"])
        if hold_lines:
            print("gate-held cards (ready, refused by the one-writer gate):")
            for line in hold_lines:
                # render_holds output is board-DB DATA (reasons can quote
                # paths); plain print is markup-inert — no Rich in this path.
                print("  " + line)
        all_errors = result["errors"] + held["errors"]
        if all_errors:
            print("\nWarnings (boards not fully scanned):", file=sys.stderr)
            for e in all_errors:
                print(f"  - {e}", file=sys.stderr)
    return 0


def cmd_kanban(argv):
    """Dispatch ``hscc kanban <subcommand>``; returns an exit code, never raises.

    Owns the ``blocked`` subcommand (this module). Also owns ``stale`` when
    card t_e751e652's ``kanban_cli`` module is present on disk — the ``hscc
    kanban`` verb has exactly ONE dispatcher, so ``hscc kanban stale`` keeps
    working regardless of merge order. ``--json`` is honored by every
    subcommand. With no subcommand (or ``--help``) prints this group's help and
    exits 0, matching the other group verbs. ``--theme`` selects the human
    palette (stripped before dispatch, like autodown_cli).
    """
    if not argv or argv[0] in ("--help", "-h"):
        _console().print(HELP_TEXT)
        return 0

    # --help/-h ANYWHERE after the subcommand prints that verb's help and
    # executes NOTHING (BROKEN B10). Raw-argv scan, before --json/--theme
    # stripping and before dispatch, exactly as cmd_api does it: the base only
    # honoured --help as the GROUP's first token, so `hscc kanban blocked
    # --help` fell through into the listing branch and enumerated every board
    # (autodown interlock WARN lines on stderr + ~/.hscc/daemon.log written
    # under the caller's HOME) — while `blocked --recover <id>`, the mutating
    # sibling of that same branch, was one token away. Scanning the RAW argv
    # means a help flag can never be swallowed as a flag value
    # (e.g. `blocked --recover --help`).
    if len(argv) > 1 and any(a in SUB_HELP for a in argv[1:]):
        sub = argv[0]
        if sub == "blocked":
            _console().print(SUBCOMMAND_HELP["blocked"])
            return 0
        if sub in ("stale", "monitor", "pause", "resume", "paused", "enforce"):
            # Single source of truth: `stale`/`monitor` help is kanban_cli's wording, so
            # hand the help request to the module that owns the verb (it never
            # acts on a --help argv). If that module is absent from the tree,
            # report that rather than advertise a verb this build lacks.
            try:
                from hscc_daemon import kanban_cli as _kcli
            except ImportError:
                return _error(
                    "stale is not available yet (card t_e751e652 not merged)",
                    "--json" in argv)
            # Pass the argv UNSTRIPPED ("stale" first): kanban_cli's own raw
            # scan then prints the VERB help. Handing it the tail would make
            # argv[0] a flag and print the GROUP help instead — a help surface
            # that answers a different question than the operator asked.
            return _kcli.cmd_kanban(list(argv))
        # Unknown verb + --help: the group help (there is no verb help to show).
        _console().print(HELP_TEXT)
        return 0

    json_mode = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    # Strip --theme <name> / --theme=<name> too. hscc.py passes raw args[1:]
    # through to cmd_kanban (it does not run _strip_theme_arg for this group),
    # so --theme selection for the human palette is handled here.
    argv, theme_name = _strip_theme(argv)

    sub = argv[0]
    rest = argv[1:]

    if sub == "blocked":
        return cmd_blocked(rest, json_mode, theme_name)

    # Delegate `stale` (t_e751e652) and `monitor` (t_cce254b9) to kanban_cli.
    if sub in ("stale", "monitor", "pause", "resume", "paused", "enforce"):
        try:
            from hscc_daemon import kanban_cli as _kcli
            delegated = [sub, *rest]
            if json_mode:
                # --json was stripped above; kanban_cli re-parses it itself.
                delegated.append("--json")
            if theme_name:
                # Re-inject the palette so the delegated stale renders with the
                # same theme the user asked for (kanban_cli.cmd_kanban strips it).
                delegated.append(f"--theme={theme_name}")
            return _kcli.cmd_kanban(delegated)
        except ImportError:
            return _error(
                "stale is not available yet (card t_e751e652 not merged)",
                json_mode)

    print(f"Error: unknown kanban subcommand: {sub}", file=sys.stderr)
    print(f"Valid subcommands: blocked, stale, monitor, pause, resume, paused, enforce", file=sys.stderr)
    return 1
