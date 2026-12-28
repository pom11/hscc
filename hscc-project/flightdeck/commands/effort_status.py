"""effort_status.py — ``hscc project status EFFORT``: text and JSON, ONE source.

Build task 8 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``). Design part 1 specifies the
surface: "Status of an effort: goal, cards per board and state, what is held
and why, … decisions, … ``--json`` has the same content. A board that cannot
be read is shown as unknown, never as zero."

**One source.** :func:`collect_effort_status` is the only thing that reads
anything; it returns one dict. ``--json`` prints that dict, the human surface
prints :func:`render_status` — a rendering OF the dict, never a second set of
reads. The two can therefore not disagree, which is the failure this command
would otherwise be most famous for.

**Three roll-ups** (the card's scope, all readable today):

* *lanes* — one row per entry in the effort's ``uses``: its board and its
  cards per state. An entry the registry lacks, an entry with no ``board``, and
  a board that cannot be read are each an UNKNOWN row NAMING the fault — the
  design's acceptance row "an effort over two boards, one unreadable: status
  says unknown for it", plus the two ways a lane can be silently missing.
* *holds* — the gate's named refusals, read through NESTED 07's
  :func:`hscc_daemon.gate_holds.collect_holds` (the single reader of the
  carrier-0021 ``dispatch_gated`` plane) and rendered through
  :func:`hscc_daemon.gate_holds.render_holds` (the single line shape). Only
  the effort's OWN boards are asked about.
* *decisions* — the store NESTED 09 shipped
  (:mod:`flightdeck.core.decisions`): an empty list is a CHECKED nothing
  (no file yet — "none recorded"), and a file that cannot be read carries
  its own ``UNKNOWN`` line. A ``None`` answer survives only as the
  defensive render branch for an injected reader that is not wired.

**Deliberately NOT here** (design part 1 lists them; this card does not):
open pull requests and "what waits for the operator". Both need a source that
does not exist yet, and an empty section for either would be a quiet zero.

Every read is a module-level function so a test (and any later caller) can
inject a double: nothing here touches a real ``~/.flightdeck`` or a live board
unless it is the default.
"""

from __future__ import annotations

import argparse
import json as _json
import os
import sys
from typing import Callable, Optional

from ..core import registry, tree

#: What the human surface prints when the decisions reader answers ``None``
#: — a reader that was NOT WIRED, not a checked empty. The default reader
#: has answered from the store since NESTED 09; this branch stays for an
#: injected reader only, and is still NEVER a count.
NOT_WIRED = ("UNKNOWN — the decisions reader answered None; no status of "
             "the store was obtained")

#: Card states in reporting order; anything unrecognised is appended sorted,
#: so an unexpected status is still shown rather than dropped.
_STATE_ORDER = ("todo", "ready", "running", "blocked", "review", "done",
                "archived")


# --------------------------------------------------------------------------- #
# The three readers (the ONLY I/O in this module)
# --------------------------------------------------------------------------- #

def read_lane_cards(board: str) -> dict:
    """``{state: count}`` for one board, settled cards included.

    ``include_archived=True`` because an effort's status that hides its
    finished work cannot answer "is it done?". A read that raises is NOT
    caught here — the caller turns it into the lane's named UNKNOWN.
    """
    from ..core import kanban                                    # noqa: PLC0415
    counts: dict[str, int] = {}
    for card in kanban.list_cards(board, include_archived=True):
        state = str(card.get("status") or "").strip() or "unknown"
        counts[state] = counts.get(state, 0) + 1
    return counts


def read_holds(boards) -> dict:
    """The gate's holds on THESE boards — via NESTED 07's single reader.

    ``collect_holds`` lists every board because that is what a host-wide
    status needs; an effort's status needs its own subset, so the filtering is
    done here and the whole answer stays the reader's shape (``holds`` +
    ``errors``). Errors pass through UNfiltered on purpose: a board
    enumeration failure can be the reason one of OUR boards read as empty, and
    an error we dropped is a quiet zero with our name on it.
    """
    from hscc_daemon import gate_holds                           # noqa: PLC0415
    res = gate_holds.collect_holds(registered_only=True) or {}
    wanted = set(boards)
    return {"holds": [h for h in (res.get("holds") or [])
                      if h.get("board") in wanted],
            "errors": list(res.get("errors") or [])}


def read_decisions(name: str, registry_path=None) -> Optional[list]:
    """The effort's shared decisions — read from the NESTED 09 store.

    The store file is under the tree dir, which hangs off the registry path
    the CLI was handed (``None`` resolves to the default, like
    :func:`tree.resolve_tree_path`). A missing file answers ``[]`` — a
    CHECKED nothing — and an unreadable one answers ``UNKNOWN`` naming the
    fault; the store never returns a misleading empty.
    """
    from ..core import decisions as decisions_store                # noqa: PLC0415
    return decisions_store.read_decisions(name, registry_path=registry_path)


# --------------------------------------------------------------------------- #
# One source: the roll-up dict
# --------------------------------------------------------------------------- #

def collect_effort_status(node, t: "tree.Tree", projects, *,
                          registry_path=None,
                          cards_for: Callable[[str], dict] = read_lane_cards,
                          holds_for: Callable[[set], dict] = read_holds,
                          decisions_for: Callable[..., Optional[list]]
                          = read_decisions) -> dict:
    """The effort's whole status as ONE dict — every surface renders this.

    ``node`` is the tree node (already resolved and checked to be an effort by
    the command), ``t`` the tree, ``projects`` the loaded registry rows.
    Nothing here raises for a bad lane or an unreadable board: an unknown is
    DATA (``cards: None`` + ``unknown`` + an ``errors`` row), so one dead board
    can never take the whole status down with it.
    """
    by_name = {p.name: p for p in projects}
    lanes, errors = [], []

    for entry in (node.uses or []):
        lane = {"entry": entry, "board": None, "cards": None, "unknown": None}
        proj = by_name.get(entry)
        if proj is None:
            lane["unknown"] = f"no such registry entry {entry!r}"
        elif not getattr(proj, "board", None):
            lane["unknown"] = (f"board not set on registry entry {entry!r} — "
                               "the CURRENT Hermes board is never guessed at")
        else:
            board = str(proj.board)
            lane["board"] = board
            try:
                lane["cards"] = dict(cards_for(board) or {})
            except Exception as exc:                              # noqa: BLE001
                lane["unknown"] = f"board {board!r} unreadable: {exc}"
        if lane["unknown"]:
            errors.append(f"lane {entry}: {lane['unknown']}")
        lanes.append(lane)

    boards = {l["board"] for l in lanes if l["board"]}
    holds, hold_errors, holds_unknown = [], [], None
    try:
        res = holds_for(boards) or {}
        holds = list(res.get("holds") or [])
        hold_errors = list(res.get("errors") or [])
    except Exception as exc:                                      # noqa: BLE001
        # A hold reader that dies says UNKNOWN. "No holds" is the answer that
        # must never be the fallback: a card nobody can explain is the design's
        # named failure ("a card held forever with no visible reason").
        holds_unknown = f"holds: UNKNOWN — {type(exc).__name__}: {exc}"

    for err in hold_errors:
        errors.append(f"holds: {err}")

    return {
        "effort": node.name,
        "kind": node.kind,
        "parent": node.parent,
        "uses": list(node.uses or []),
        "brief": node.brief,
        "goal": _goal_of(node.brief),
        "resources": [{"name": r.name, "mode": r.mode}
                      for r in t.resources_for(node.name)],
        "lanes": lanes,
        "holds": holds,
        "hold_errors": hold_errors,
        "holds_unknown": holds_unknown,
        "decisions": decisions_for(node.name, registry_path),
        "errors": errors,
    }


def _goal_of(brief) -> Optional[str]:
    """The brief's first line — the closest thing to a goal the tree holds.

    The tree node has no ``goal`` field; the design puts the goal in the brief,
    so this reads its first non-empty line (a leading ``#`` is markup, not
    content). An unreadable brief answers ``None`` and the surface SAYS the
    brief could not be read — a missing goal is never invented.
    """
    if not brief:
        return None
    try:
        with open(os.path.expanduser(str(brief)), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip().lstrip("#").strip()
                if line:
                    return line
    except OSError:
        return None
    return None


# --------------------------------------------------------------------------- #
# The human surface — a rendering of the dict, nothing else
# --------------------------------------------------------------------------- #

def _states_line(cards) -> str:
    if cards is None:
        return ""
    known = [s for s in _STATE_ORDER if s in cards]
    rest = sorted(s for s in cards if s not in _STATE_ORDER)
    return " ".join(f"{s}={cards[s]}" for s in known + rest) or "(no cards)"


def _lane_line(lane: dict) -> str:
    if lane["unknown"]:
        return f"  {lane['entry']}  UNKNOWN — {lane['unknown']}"
    return (f"  {lane['entry']}  board={lane['board']}  "
            f"{_states_line(lane['cards'])}")


def _hold_lines(doc: dict) -> list:
    """NESTED 07's :func:`gate_holds.render_holds` — the one hold line shape.

    When the reader that produced these holds is itself gone, say UNKNOWN
    rather than reformatting the rows with a private shape.
    """
    if doc["holds_unknown"]:
        return [doc["holds_unknown"]]
    if not doc["holds"] and not doc["hold_errors"]:
        return []
    try:
        from hscc_daemon import gate_holds                       # noqa: PLC0415
    except ImportError as exc:                                    # pragma: no cover
        return [f"holds: UNKNOWN — gate reader unavailable ({exc})"]
    return gate_holds.render_holds(doc["holds"], doc["hold_errors"])


def render_status(doc: dict) -> list:
    """The effort status as plain lines — a pure rendering of ``doc``."""
    lines = [f"effort: {doc['effort']}", f"kind: {doc['kind']}"]
    lines.append(f"parent: {doc['parent']}" if doc["parent"] else "parent: (none)")

    if doc["brief"]:
        lines.append(f"brief: {doc['brief']}")
        lines.append(f"goal: {doc['goal']}" if doc["goal"] else
                     f"goal: UNKNOWN — brief not readable at {doc['brief']}")
    else:
        lines.append("brief: (not set)")

    if doc["resources"]:
        lines.append("resources: " + ", ".join(
            f"{r['name']} ({r['mode']})" for r in doc["resources"]))
    else:
        lines.append("resources: (none)")

    lines.append("")
    lines.append("lanes:")
    if doc["lanes"]:
        lines.extend(_lane_line(l) for l in doc["lanes"])
    else:
        lines.append("  (this effort uses no registry entry)")

    lines.append("")
    hold_lines = _hold_lines(doc)
    if doc["holds_unknown"]:
        lines.append(hold_lines[0])
    elif not hold_lines:
        lines.append("holds: none")
    else:
        lines.append("holds (ready, refused by the one-writer gate):")
        lines.extend(f"  {line}" for line in hold_lines)

    lines.append("")
    if doc["decisions"] is None:
        lines.append(f"decisions: {NOT_WIRED}")
    elif not doc["decisions"]:
        lines.append("decisions: none recorded")
    else:
        lines.append("decisions:")
        lines.extend(f"  {d}" for d in doc["decisions"])
    return lines


# --------------------------------------------------------------------------- #
# Command
# --------------------------------------------------------------------------- #

def _fail(msg: str) -> int:
    print(f"project status: {msg}", file=sys.stderr)
    return 1


def cmd_status(args: argparse.Namespace) -> int:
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
                     "an effort has lanes, holds or decisions")

    # The three readers are named HERE, at call time, so a test (or a later
    # surface) can replace the module attribute and this command follows —
    # collect's own defaults stay for direct callers.
    doc = collect_effort_status(node, t, projects,
                                registry_path=args.registry,
                                cards_for=read_lane_cards,
                                holds_for=read_holds,
                                decisions_for=read_decisions)
    if getattr(args, "json", False):
        print(_json.dumps(doc, indent=2))
        return 0
    for line in render_status(doc):
        print(line)
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "status",
        help="one effort's roll-up: lanes, holds and decisions (--json too)",
        epilog=(
            "examples:\n"
            "  hscc project status checkout\n"
            "  hscc project --json status checkout\n"
            "Note: an effort is a tree node of kind 'effort' — see "
            "`hscc project tree`. A board that cannot be read reports "
            "UNKNOWN, never zero."
        ),
    )
    p.add_argument("name", metavar="NAME", help="the effort to report on")
    # NO --registry of our own: a subparser default would OVERRIDE the global
    # `hscc project --registry PATH` value (tree.py's shape for the same
    # reason). The registry — and therefore tree.yaml — is cli.py's to carry.
    p.set_defaults(func=cmd_status)


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py — same shape as every other command module here."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project status --help`")
    return func(args)
