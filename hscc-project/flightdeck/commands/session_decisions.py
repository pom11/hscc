"""session_decisions.py — ``hscc project session-decisions SESSION_ID``.

Build task 11 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), part 5: "Attached
orchestrators get the list at session start ... Explicit and ordered, not
left to semantic recall."

This is the entry a session-start hook calls and an operator can run by
hand: given the orchestrator session that is starting, print the
effort's dated decisions — bounded (NESTED 11's own law, default 20 most
recent), in the store's order, or answer the named no-op for a
non-effort. Text and ``--json`` render the very same rows.

Answers:

* an effort's orchestrator → one block per effort that uses its project
  (a checked nothing shows as ``no decisions recorded yet`` — zero that
  looked, never silence);
* a non-effort session → rc 0, one ``no-op:`` line naming the reason;
* a fault (unreadable registry, broken tree) → rc 1 on stderr naming it.

Reads only — registry, tree and decisions keep their bytes.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..core import orch_start
from ..core import registry as _registry
from ..core import tree as _tree


def _fail(msg: str) -> int:
    print(f"session-decisions: {msg}", file=sys.stderr)
    return 1


def render_text(doc: dict) -> list[str]:
    """The block as lines — every renderer line comes from doc's rows."""
    if doc["noop"]:
        return [f"no-op: {doc['reason']}"]
    lines = [f"session {doc['session']} → project {doc['project']}"]
    for e in doc["efforts"]:
        lines.append("")
        if not e["decisions"]:
            lines.append(f"effort {e['effort']}: no decisions recorded yet")
            continue
        n = len(e["decisions"])
        suffix = (f", {e['hidden_earlier']} earlier" if e["hidden_earlier"]
                  else "")
        lines.append(f"effort {e['effort']} "
                     f"({n} shown{suffix}, newest last):")
        for row in e["decisions"]:
            lines.append(f"- {row}")
        if e["hidden_earlier"]:
            lines.append(f"  ({n} shown, {e['hidden_earlier']} earlier — "
                         f"{e['path']})")
    return lines


def cmd_session_decisions(args: argparse.Namespace) -> int:
    try:
        doc = orch_start.pull(args.session, registry_path=args.registry)
    except (_registry.RegistryError, _tree.TreeError, OSError) as exc:
        return _fail(str(exc))
    if getattr(args, "json", False):
        print(_json.dumps(doc, indent=2))
        return 0
    for line in render_text(doc):
        print(line)
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "session-decisions",
        help="the decisions an orchestrator session pulls at its start",
        epilog=(
            "examples:\n"
            "  hscc project session-decisions sess-abc123\n"
            "  hscc project --json session-decisions sess-abc123\n"
            "Answers the effort's dated decisions for the registry project\n"
            "that owns the session — a bounded, recent block. A session no\n"
            "project owns, or one whose project no effort uses, is a no-op\n"
            "that says so (rc 0). Reads only: nothing here writes."
        ),
    )
    p.add_argument("session", metavar="SESSION_ID",
                   help="the orchestrator session that is starting")
    # NO --registry of our own: a subparser default would OVERRIDE the global
    # `hscc project --registry PATH` value (the NESTED 08 trap, decide.py's
    # note).
    p.set_defaults(func=cmd_session_decisions)


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py — same shape as every other command module here."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project session-decisions "
                     "--help`")
    return func(args)
