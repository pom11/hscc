"""decide.py — ``hscc project decide EFFORT "text"``: one dated decision, appended.

Build task 9 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), part 5:

    "Shared decisions. ``hscc project decide EFFORT "text"`` appends a dated
    decision. Attached orchestrators get the list at session start, cards get
    it through part 4. Explicit and ordered, not left to semantic recall."

This task is the WRITE side and the store itself
(:mod:`flightdeck.core.decisions`); the READS land with the later cards that
consume them (part 4's brief comment, part 11's session start).

What the command checks BEFORE anything is written:

* the tree loads (a broken/newer file is reported by core and untouched);
* EFFORT names a node — an unknown name is refused, naming it;
* the node is an effort — an umbrella or repo records nothing: decisions
  belong to the effort they were taken for;
* the text is not empty — a decide of nothing is a placeholder, not a
  decision.

Every refusal exits 1 having created NO file and NO directory. Success
prints the entry and the file it now lives in; ``--json`` prints the same
facts as one record. ``registry.yaml`` and ``tree.yaml`` keep their bytes —
this command writes only under ``<tree dir>/decisions/``.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..core import decisions, registry, tree


def _fail(msg: str) -> int:
    print(f"project decide: {msg}", file=sys.stderr)
    return 1


def cmd_decide(args: argparse.Namespace) -> int:
    name, text = args.effort, args.text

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
            f"no tree file at {path} — nothing is grouped, so there is no "
            f"effort {name!r} to record for (run the tree link command first)")
    node = t.node(name)
    if node is None:
        return _fail(f"{name!r} — no such effort. `project tree` lists "
                     "every node and kind.")
    if node.kind != "effort":
        return _fail(f"{name!r} is kind '{node.kind}', not 'effort' — "
                     "decisions belong to the effort they were taken for")

    try:
        entry = decisions.append_decision(name, text,
                                          registry_path=args.registry)
    except decisions.DecisionError as exc:
        return _fail(str(exc))

    where = decisions.path_for(name, args.registry)
    when, _, body = entry.partition(" — ")
    if getattr(args, "json", False):
        print(_json.dumps({"effort": name, "when": when, "text": body,
                           "path": str(where)}, indent=2))
        return 0
    print(f"recorded: {entry}")
    print(f"file: {where}")
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "decide",
        help="append one dated decision to an effort's shared list",
        epilog=(
            "examples:\n"
            "  hscc project decide checkout \"gate on claim, not dispatch\"\n"
            "  hscc project --json decide checkout \"freeze the schema\"\n"
            "Decisions are append-only and live under the tree dir "
            "(<tree dir>/decisions/<effort>.md); nothing here rewrites or "
            "removes one."
        ),
    )
    p.add_argument("effort", metavar="EFFORT",
                   help="the effort the decision belongs to (a tree node)")
    p.add_argument("text", metavar="TEXT",
                   help="the decision, as one line")
    # NO --registry of our own: a subparser default would OVERRIDE the global
    # `hscc project --registry PATH` value (tree.py's shape, and the trap the
    # NESTED 08 laws proved).
    p.set_defaults(func=cmd_decide)


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py — same shape as every other command module here."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project decide --help`")
    return func(args)
