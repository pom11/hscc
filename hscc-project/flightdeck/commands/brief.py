"""brief.py — ``hscc project brief EFFORT``: the ONE brief comment sweep.

NESTED 10, design part 4. When a card enters an effort, the card gets ONE
comment with the brief path, a digest of the brief and the effort's
decisions — :mod:`flightdeck.core.brief` owns that law; this module walks
the effort's lanes and applies it to every card of the effort that has NOT
started yet.

Why a command and not the gate: the 0021 gate is a veto and the design
binds it to "fast: no network, no subprocess" — a comment write has no
business in the claim path. This verb IS the re-run entry point the card's
idempotency law names: run it again and nothing new is posted; a later
watcher (or an orchestrator's own pass) calls the same surface.

Eligibility (design part 4 + the card-line grammar of part 3):
the card declares this ``Effort``, or declares none and its board belongs
to exactly one effort. Malformed lines, other efforts' cards and started
cards are SKIPPED with a named reason — a skip is a verdict, printed,
never a silence.

The Playbook line is NOT posted here: the resolver (``playbook_path``)
lives in the unmerged PLAYBOOK lane (PR 1134) and the wording agreement
forbids a second derivation. When that lane lands, the ``comment_body``
call below gains ``playbook=<resolver answer>`` and prints it verbatim.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..core import brief as brief_core
from ..core import card_lines, registry, tree

#: States a card is no longer "entering" from. The design says "running
#: cards are not touched", read wide: claim is the start, so every
#: post-claim state — and a set ``started_at`` on its own — means leave
#: the card exactly as it is.
_STARTED = ("running", "review", "done", "archived")


# --------------------------------------------------------------------------- #
# Board I/O (module-level functions, referenced at the call sites)
# --------------------------------------------------------------------------- #

def read_cards(board: str):
    """The live cards of one board (archived ones never re-enter)."""
    from ..core import kanban                                      # noqa: PLC0415
    return kanban.list_cards(board)


def read_card_comments(card_id: str):
    """One card's comments — the reader the ONE-comment law decides on."""
    from ..core import kanban                                      # noqa: PLC0415
    return kanban.list_card_comments(card_id)


def add_comment(card_id: str, body: str):
    """Post as hscc — the author the brief-comment law records."""
    from ..core import kanban                                      # noqa: PLC0415
    kanban.add_card_comment(card_id, body, brief_core.BRIEF_AUTHOR)


# --------------------------------------------------------------------------- #
# The sweep
# --------------------------------------------------------------------------- #

def _effort_boards(t: "tree.Tree", by_name: dict) -> dict:
    """``{effort: [board, …]}`` — an effort owns a board when one of its
    ``uses`` entries carries it on the registry. A lane without a board is
    invisible HERE and named by the lane walk below, never guessed."""
    out: dict[str, list[str]] = {}
    for n in t.nodes:
        if n.kind != "effort":
            continue
        boards: list[str] = []
        for entry in (n.uses or []):
            proj = by_name.get(entry)
            board = getattr(proj, "board", None) if proj is not None else None
            if board and str(board) not in boards:
                boards.append(str(board))
        out[n.name] = boards
    return out


def _brief_one(card: dict, board: str, effort_name: str,
               owners: dict, body: str):
    """One card's verdict under the ONE-comment law (a skip is a verdict)."""
    status = str(card.get("status") or "").strip()
    if card.get("started_at") or status in _STARTED:
        return "skipped", "already started — running cards are not touched"
    try:
        parsed = card_lines.parse_card_lines(card.get("body") or "")
    except card_lines.MalformedCardLineError as exc:
        # malformed lines are lint's hold reason (NESTED 03), not a
        # comment subject: brief nothing, say why, move on.
        return "skipped", f"malformed card line — {exc}"
    effort = parsed.effort
    if effort is None:
        on_board = sorted(e for e, boards in owners.items() if board in boards)
        if len(on_board) == 1:
            effort = on_board[0]           # the design's implicit single effort
        elif len(on_board) > 1:
            return "skipped", (f"no Effort line; board {board} belongs to "
                               f"{len(on_board)} efforts "
                               f"({', '.join(on_board)})")
        else:
            return "skipped", (f"no Effort line; board {board} belongs to "
                               f"no effort")
    if effort != effort_name:
        return "skipped", f"effort is {effort!r} — another effort's card"
    return brief_core.ensure_card_brief(card, body,
                                        comments_for=read_card_comments,
                                        add_comment=add_comment)


def cmd_brief(args: argparse.Namespace) -> int:
    name = args.name
    try:
        projects = registry.load_registry(args.registry)
    except registry.RegistryError as exc:
        return _fail(str(exc))
    names = [p.name for p in projects]
    path = tree.resolve_tree_path(args.registry)
    try:
        t = tree.load_tree(str(path), registry_names=names)
    except tree.TreeError as exc:
        return _fail(str(exc))
    if t is None:
        return _fail(
            f"no tree file at {path} — nothing is grouped, so no effort "
            f"{name!r} exists (run the tree link command to start one)")
    node = t.node(name)
    if node is None:
        return _fail(f"{name!r} — no such effort. `project tree` lists "
                     "every node and kind.")
    if node.kind != "effort":
        return _fail(f"{name!r} is kind '{node.kind}', not 'effort' — only "
                     "an effort has a brief to brief from")
    if not node.brief:
        return _fail(f"{name!r} has no brief — there is nothing to post; "
                     "set 'brief:' on the effort node first")

    try:
        digest = brief_core.digest_brief(node.brief)
    except brief_core.BriefError as exc:
        return _fail(str(exc))

    from ..core import decisions as decisions_store                # noqa: PLC0415
    decisions = decisions_store.read_decisions(name,
                                               registry_path=args.registry)
    body = brief_core.comment_body(effort=name, brief=node.brief,
                                   digest=digest, decisions=decisions)

    by_name = {p.name: p for p in projects}
    owners = _effort_boards(t, by_name)

    rows, errors = [], []
    for entry in (node.uses or []):
        proj = by_name.get(entry)
        board = (str(proj.board) if proj is not None
                 and getattr(proj, "board", None) else None)
        if board is None:
            # lane reads the NESTED 08 law: an UNKNOWN row NAMING the
            # fault; one dead lane never stops the other lanes.
            reason = (f"no such registry entry {entry!r}" if proj is None
                      else f"board not set on registry entry {entry!r}")
            errors.append(f"lane {entry}: UNKNOWN — {reason}")
            continue
        try:
            cards = list(read_cards(board) or [])
        except Exception as exc:                                   # noqa: BLE001
            errors.append(f"lane {entry}: board {board!r} unreadable: "
                          f"{type(exc).__name__}: {exc}")
            continue
        for card in cards:
            verdict, note = _brief_one(card, board, name, owners, body)
            row = {"board": board, "card": str(card.get("id")),
                   "verdict": verdict}
            if note:
                row["note"] = note
            rows.append(row)

    if getattr(args, "json", False):
        print(_json.dumps({"effort": name, "brief": node.brief,
                           "rows": rows, "errors": errors}, indent=2))
        return 1 if errors else 0
    for r in rows:
        line = f"{r['board']}/{r['card']}  {r['verdict']}"
        print(line + (f" — {r['note']}" if r.get("note") else ""))
    for e in errors:
        print(e)
    return 1 if errors else 0


# --------------------------------------------------------------------------- #
# Command
# --------------------------------------------------------------------------- #

def _fail(msg: str) -> int:
    print(f"project brief: {msg}", file=sys.stderr)
    return 1


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "brief",
        help="post the ONE brief comment (brief path, digest, decisions) "
             "to every unstarted card of an effort",
        epilog=(
            "examples:\n"
            "  hscc project brief checkout\n"
            "  hscc project --json brief checkout\n"
            "Idempotent: a card already carrying this content reads "
            "unchanged and nothing is posted; a card whose brief moved "
            "since reads stale (kanban_db cannot edit a comment — never "
            "a second post). Started cards are never touched."
        ),
    )
    p.add_argument("name", metavar="EFFORT",
                   help="the effort whose unstarted cards get the brief")
    # NO --registry of our own (tree.py's law): a subparser default would
    # OVERRIDE the global `hscc project --registry PATH` value.
    p.set_defaults(func=cmd_brief)


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py — same shape as every other command module here."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project brief --help`")
    return func(args)
