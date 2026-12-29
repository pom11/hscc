"""HSCC `kanban` CLI verb group — board hygiene for autodown.

Exposes ``hscc kanban stale`` so an operator can SEE and CLEAN the stale
cards that the autodown C3 interlock treats as work-in-progress.

Board hygiene is now load-bearing for autodown: the C3 interlock refuses to
tear down while ANY non-terminal kanban card exists on ANY board, so ONE
forgotten card anywhere blocks power-saving permanently. ``stale`` lists
every non-terminal task across ALL boards so the operator can find those
cards, and ``stale --archive <id>`` archives exactly one by explicit id.

CRITICAL reuse: this module NEVER re-implements board enumeration. It calls
``hscc_daemon.autodown.list_stale_tasks`` / ``archive_stale_task``, which
consume the SAME enumeration ``_has_active_work`` uses
(``_load_kanban_db_or_default`` + ``_enum_board_names``). So the boards "that
block autodown" are exactly the boards "that stale lists" — a divergence
between the two would be its own bug. See autodown.py::_enum_board_names.

Archive is never automatic and never bulk: ``--archive`` takes exactly ONE
task id, and it is a judgement call about whether the work is actually done
— autodown must not be able to unblock itself by deleting evidence of work.

Mirrors the ``api`` verb-group wiring (hscc.py:main() dispatches ``kanban``
→ ``cmd_kanban``; unknown subcommands exit non-zero, same as
api_cli.cmd_api, api_cli.py:275-297).
"""

import json
import sys

from hscc_daemon import autodown
from hscc_daemon import cli_theme as theme

VALID_SUBCOMMANDS = ("stale", "monitor", "pause", "resume", "paused", "enforce")

# The default for ``--older-than`` is decided here (a week) so the common
# case surfaces genuinely-forgotten cards, not active work; the predicate
# itself carries the same constant so ``kanban_cli`` and the daemon agree.
DEFAULT_STALE_DAYS = autodown.DEFAULT_STALE_DAYS

HELP_TEXT = """\
HSCC kanban board hygiene — find and clean the stale cards that block autodown.

Board hygiene is load-bearing for autodown: the C3 interlock treats ANY
non-terminal card on ANY board as work-in-progress and refuses to tear down,
so one forgotten card blocks power-saving forever. This verb surfaces and
cleans those cards.

Usage: hscc kanban <subcommand> [args]

  hscc kanban stale [--older-than <days>] [--json]
                              List every non-terminal task across ALL boards,
                              oldest first (board, id, status, assignee, age,
                              title). Default --older-than is %d days; pass
                              --older-than 0 for ALL non-terminal cards.
  hscc kanban stale --archive <task_id>
                              Archive exactly ONE task by id. Never automatic,
                              never bulk — this is a judgement call about
                              whether the work is actually done.
  hscc kanban monitor [--live] [--interval <s>] [--board <slug>]
                              What the workers on every board are doing:
                              running cards (worker, run time, heartbeat),
                              ready cards waiting for a slot, per-board
                              counts and the last hour's outcomes.
  hscc kanban --help          This help
""" % DEFAULT_STALE_DAYS

# Flags that mean "print help, execute nothing" at the subcommand level
# (BROKEN B10, card t_a166be3d — the same class api_cli/autodown_cli already
# fix). Intercepted in cmd_kanban BEFORE the verb runs.
SUB_HELP = ("--help", "-h")

# Per-subcommand help, printed INSTEAD of running the verb when --help/-h
# appears anywhere in that verb's argv. Before this, `hscc kanban stale --help`
# reached _cmd_stale and enumerated every board (autodown's C3 interlock reads,
# which log WARN lines and write ~/.hscc/daemon.log) while printing "help" —
# and `stale --archive <id>`, the mutating sibling of that same branch, was one
# token away. Lines stay <= 78 columns (the api_cli/autodown_cli per-verb
# convention); wording is this module's own group HELP_TEXT verbatim, so the
# two surfaces cannot drift. Only flag-shaped bracket tokens are used: Rich
# swallows bare-word brackets as markup.
_PAUSE_HELP = """\
hscc kanban pause <board>... [--reason TEXT] [--json]
hscc kanban resume <board>... [--json]
hscc kanban paused [--json]
hscc kanban enforce [--json]

Hold whole boards so the fleet's slots go to higher-priority projects.
pause    reclaims every running card (its worker stops, the worktree stays) and
         blocks it and every ready card with a PAUSED reason; todo cards stay
         parent-gated; kanban.auto_decompose is held off while any board is
         paused (triage cards cannot be blocked).
resume   unblocks EXACTLY the cards pause blocked (each goes to ready or back to
         todo per its parents); cards blocked before the pause stay blocked.
paused   lists paused boards and what they hold.
enforce  blocks cards that became ready/running on a paused board since
         the pause.
State: ~/.hscc/state/kanban_paused.json.
"""

SUBCOMMAND_HELP = {
    "pause": _PAUSE_HELP, "resume": _PAUSE_HELP, "paused": _PAUSE_HELP, "enforce": _PAUSE_HELP,
    "stale": """\
hscc kanban stale [--older-than <days>] [--json]

List every non-terminal task across ALL boards, oldest first (board,
id, status, assignee, age, title). Default --older-than is %d days;
pass --older-than 0 for ALL non-terminal cards.

  hscc kanban stale --archive <task_id>
      Archive exactly ONE task by id. Never automatic, never bulk —
      this is a judgement call about whether the work is actually
      done.

'--theme <name>' selects the human palette.""" % DEFAULT_STALE_DAYS,
    # Audit F8 (docs/audits/2026-11-23-agent-surface.md:158) named this verb's
    # honest situation: the SAME read already has a route door, but under a
    # different name (`GET /v1/kanban/running`), and nothing on the monitor
    # surface said so. The pointer below is the fix — a name, not a new door:
    # no tool and no mutation was invented for `kanban monitor` (the row's
    # --live loop is a TTY panel; `kanban pause/resume/paused/enforce` stay
    # CLI-only per decision D6). Pinned by
    # hscc-api/tests/test_kanban_monitor_route_pointer.py.
    "monitor": """\
hscc kanban monitor [--live] [--interval <s>] [--board <slug>] [--json]

What the workers on every board are doing: running cards (board,
worker, run time, heartbeat age), ready cards waiting for a slot,
per-board counts by status, and the last hour's outcomes. The
header shows the global kanban.max_in_progress slots in use.
One compact `mq` line under them covers the local merge queue
for every enabled project with something in it; the per-PR
detail is `hscc merge-queue list <proj>`.
Read-only: never claims, promotes or archives.

Route parity: GET /v1/kanban/running answers this same read
              from the same kanban_live collect pass, for a
              caller with no TTY. Read-only there too.

  --live          refresh until Ctrl-C (default every 5s)
  --interval <s>  refresh period for --live (whole seconds, >= 1)
  --board <slug>  only this board
  --json          one snapshot as JSON (not with --live)

'--theme <name>' selects the human palette.""",
}


def _parse_older_than(rest):
    """Pull optional ``--older-than N`` out of ``rest``.

    Returns ``(older_than, error)``. ``older_than`` is None if the flag is
    absent. An absent flag means the caller should use the module default. A
    non-integer or negative value is an error (never silently coerced).
    ``0`` is valid and means "list every non-terminal card".
    """
    if "--older-than" not in rest:
        return None, None
    i = rest.index("--older-than")
    if i + 1 >= len(rest):
        return None, "--older-than requires a value (a non-negative integer)"
    raw = rest[i + 1]
    try:
        value = int(raw)
    except (ValueError, TypeError):
        return None, f"--older-than must be a non-negative integer, got {raw!r}"
    if value < 0:
        return None, f"--older-than must be a non-negative integer, got {raw!r}"
    return value, None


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


def _cmd_stale(rest, json_mode, theme_name=None):
    """``hscc kanban stale`` — list or archive stale cards.

    With ``--archive <id>`` archives exactly ONE task and nothing else
    (unknown id ⇒ clear error, non-zero exit — never invented). Otherwise
    lists every non-terminal task across all boards, oldest first, honoring
    ``--older-than``. All board reading/writing is delegated to autodown's
    reused enumeration and archive helpers.
    """
    # --archive <task_id>: archive exactly one task by id.
    if "--archive" in rest:
        if rest.count("--archive") > 1:
            return _error("--archive takes exactly ONE task id", json_mode)
        i = rest.index("--archive")
        if i + 1 >= len(rest) or rest[i + 1].startswith("-"):
            return _error("--archive requires a task id", json_mode)
        task_id = rest[i + 1]
        # Exactly one archive target — reject any stray positional args.
        if len([a for a in rest if not a.startswith("-")]) > 1:
            return _error("--archive archives exactly ONE task", json_mode)
        try:
            label, ok = autodown.archive_stale_task(task_id)
        except RuntimeError as e:
            return _error(str(e), json_mode)
        if not ok:
            return _error(
                f"no task with id {task_id!r} found on any board", json_mode)
        if json_mode:
            print(json.dumps({"archived": task_id, "board": label, "exit": 0}))
        else:
            _console(theme_name).print(theme.make_status_panel(
                theme.esc(f"archived {task_id} (board '{label}')"),
                status="ok", title="kanban"))
        return 0

    # Otherwise: list stale tasks.
    older_than, err = _parse_older_than(rest)
    if err:
        return _error(err, json_mode)
    if older_than is None:
        older_than = DEFAULT_STALE_DAYS

    from hscc_daemon import board_pin
    # t_4564c680: ``hscc kanban stale`` (no ``--archive``) is the documented
    # list verb, and the enumeration it reuses reports an unreachable Hermes
    # library by appending one WARN to ``$HSCC_HOME/daemon.log``. Borrow the
    # logger for this ONE read call: the reason is still in
    # ``result["errors"]``, which this handler prints on stderr below and puts
    # in the ``--json`` payload, and the WARN budget is deferred rather than
    # spent. ``--archive`` (the mutating mode above) is deliberately NOT
    # wrapped — a write that cannot reach the board set keeps its WARN.
    # t_4dcb34e6's pin-conflict leaf nests, not widens.
    with autodown.silent_read(), board_pin.silent_read():
        result = autodown.list_stale_tasks(
            older_than=older_than, registered_only=True)
    tasks = result["tasks"]

    if json_mode:
        print(json.dumps({
            "boards": result["boards"],
            "tasks": tasks,
            "errors": result["errors"],
            "older_than": older_than,
        }))
    else:
        console = _console(theme_name)
        if not tasks and not result["errors"]:
            console.print(theme.make_status_panel(
                "no stale cards — no non-terminal task is older than "
                f"{older_than} day{'s' if older_than != 1 else ''}",
                status="ok", title="kanban"))
            return 0
        if tasks:
            table = theme.make_table("stale cards")
            table.add_column("board", no_wrap=True)
            table.add_column("id", no_wrap=True)
            table.add_column("status", no_wrap=True)
            table.add_column("assignee", no_wrap=True)
            table.add_column("age", justify="right", no_wrap=True)
            table.add_column("title")
            for t in tasks:
                assignee = t["assignee"] or "-"
                age = f"{t['age_days']}d"
                # Card titles/ids are arbitrary DB text — the exact DATA class
                # that crashes Rich markup parsing on a '[/bold]' (t_716cf37c).
                table.add_row(
                    theme.esc(t["board"]), theme.esc(t["id"]),
                    theme.esc(t["status"]), theme.esc(assignee),
                    theme.esc(age), theme.esc(t["title"]))
            console.print(table)
        if result["errors"]:
            print("\nWarnings (boards not fully scanned):", file=sys.stderr)
            for e in result["errors"]:
                print(f"  - {e}", file=sys.stderr)
    return 0


def _parse_monitor_args(rest):
    """``(opts, error)`` for ``hscc kanban monitor``. Unknown tokens are errors."""
    from hscc_daemon import kanban_live
    opts = {"live": False, "interval": kanban_live.DEFAULT_INTERVAL, "board": None}
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--live":
            opts["live"] = True
        elif tok in ("--interval", "-i", "--board"):
            val = rest[i + 1] if i + 1 < len(rest) else None
            if val is None or val.startswith("-"):
                return opts, f"'{tok}' needs a value"
            if tok == "--board":
                opts["board"] = val
            else:
                try:
                    opts["interval"] = int(val)
                except ValueError:
                    return opts, f"'{tok}' must be a whole number of seconds, got {val!r}"
                if opts["interval"] < 1:
                    return opts, f"'{tok}' must be at least 1"
            i += 1
        else:
            return opts, f"unknown argument for 'hscc kanban monitor': {tok}"
        i += 1
    return opts, None


def _cmd_monitor(rest, json_mode, theme_name=None):
    """``hscc kanban monitor`` — read-only view of the workers on every board."""
    from hscc_daemon import board_pin
    from hscc_daemon import kanban_live
    opts, err = _parse_monitor_args(rest)
    if err:
        return _error(err, json_mode)
    if json_mode and opts["live"]:
        return _error("--json is a single snapshot; drop --live", json_mode)
    # t_4dcb34e6 §1 + §3 (t_c8b80284): this door is advertised read-only, and the
    # read underneath it speaks two WARN routes that append to
    # ``$HSCC_HOME/daemon.log`` — ``kanban_live._caps_warn_route`` (a caps config
    # that cannot be read; kanban_live.py:145 -> :156 via _read_caps -> collect)
    # and ``board_pin._warn_route`` (a worker shell's board-pin conflict, reached
    # through the read-only board open in ``collect``). Both are borrowed for this
    # ONE handler body, so ``--live`` counts as one long read and every tick stays
    # quiet; each module's own once-per-process budget is deferred, not spent, and
    # each route comes back in ``finally``. One `with` line, both halves: a
    # half-muted door would still create the file. The daemon's ``stream_silence``
    # consumer of ``collect`` is NOT in scope (audit §3) — it keeps writing the
    # file exactly as before.
    with board_pin.silent_read(), kanban_live.silent_read():
        if json_mode:
            print(json.dumps(kanban_live.attach_merge_queue(
                kanban_live.attach_orchestrators(kanban_live.attach_tokens(
                    kanban_live.collect(board=opts["board"], registered_only=True))),
                board=opts["board"]), default=list))
            return 0
        console = _console(theme_name)
        if opts["live"]:
            return kanban_live.run_live(console, interval=opts["interval"],
                                        board=opts["board"])
        data = kanban_live.attach_merge_queue(
            kanban_live.attach_orchestrators(kanban_live.attach_tokens(
                kanban_live.collect(board=opts["board"], registered_only=True))),
            board=opts["board"])
        console.print(kanban_live.render(data, snapshot=True, width=console.width))
        return 1 if data["errors"] and not data["boards"] else 0


def _cmd_pause(sub, rest, json_mode, theme_name=None):
    """pause / resume / paused / enforce (kanban_pause)."""
    from hscc_daemon import kanban_pause as kp
    reason = ""
    if "--reason" in rest:
        i = rest.index("--reason")
        if i + 1 >= len(rest):
            return _error("--reason needs a value", json_mode)
        reason = rest[i + 1]
        rest = rest[:i] + rest[i + 2:]
    boards = [b for b in rest if not b.startswith("-")]
    if sub in ("pause", "resume") and not boards:
        return _error(f"usage: hscc kanban {sub} <board>...", json_mode)
    if sub == "pause":
        out = kp.pause(boards, reason)
    elif sub == "resume":
        out = kp.resume(boards)
    elif sub == "enforce":
        out = kp.enforce()
    else:
        state = kp.load_state()
        out = {b: {"paused_at": state[b].get("paused_at"), "reason": state[b].get("reason"),
                   "cards": [c["id"] for c in state[b].get("cards") or []],
                   "triage_left": state[b].get("triage_left") or []}
               for b in kp.paused_boards(state)}
    if json_mode:
        print(json.dumps(out, indent=2))
        return 0
    con = _console(theme_name)
    if not out:
        con.print("no boards paused" if sub in ("paused", "enforce") else "nothing to do")
        return 0
    for board, info in out.items():
        con.print(f"[accent]{theme.esc(board)}[/accent]  {theme.esc(json.dumps(info))}")
    return 0


def cmd_kanban(argv):
    """Dispatch ``hscc kanban <subcommand>``; returns an exit code (never raises).

    With no subcommand (or ``--help``/``-h``) prints the group help and exits
    0, matching how the other group verbs handle their no-subcommand/``--help``
    case (api_cli.cmd_api, api_cli.py:275-284). Unknown subcommands exit
    non-zero.

    ``--json`` (for scripting) is honored by every subcommand. ``--theme``
    selects the human palette (stripped before dispatch, like autodown_cli).
    """
    if not argv or argv[0] in ("--help", "-h"):
        _console().print(HELP_TEXT)
        return 0

    # --help/-h ANYWHERE after the subcommand prints that verb's help and
    # executes NOTHING (BROKEN B10, card t_a166be3d). Raw-argv scan before
    # --json/--theme stripping and before dispatch, as cmd_api does it: the
    # base only honoured --help as the group's first token, so `stale --help`
    # reached _cmd_stale and ran the board enumeration while printing "help".
    if len(argv) > 1 and any(a in SUB_HELP for a in argv[1:]):
        _console().print(SUBCOMMAND_HELP.get(argv[0], HELP_TEXT))
        return 0

    json_mode = "--json" in argv
    # Strip --json so no subcommand has to re-filter it from its own rest.
    argv = [a for a in argv if a != "--json"]
    # Strip --theme <name> / --theme=<name> too. hscc.py passes raw args[1:]
    # through to cmd_kanban (it does not run _strip_theme_arg for this group),
    # so --theme selection for the human palette is handled here.
    argv, theme_name = _strip_theme(argv)

    sub = argv[0]
    rest = argv[1:]

    if sub == "stale":
        return _cmd_stale(rest, json_mode, theme_name)
    if sub == "monitor":
        return _cmd_monitor(rest, json_mode, theme_name)
    if sub in ("pause", "resume", "paused", "enforce"):
        return _cmd_pause(sub, rest, json_mode, theme_name)

    _console(theme_name).print(f"Error: unknown kanban subcommand: {sub}")
    _console(theme_name).print(
        f"Valid subcommands: {', '.join(VALID_SUBCOMMANDS)}")
    return 1
