"""sync_hermes.py — ``hscc project sync-hermes``: repo entries to the
shared Hermes store (design part 6, NESTED 12).

Thin surface over :func:`flightdeck.core.hermes_sync.sync`: load the
registry (read-only), run one sync pass, render the rows — text and
``--json`` from the SAME rows.

Why the verb is ``sync-hermes`` and not the design's bare ``sync``: the
design names ``hscc project sync``, but that verb was taken long ago by
the ADOPTION command (existing repos/topics/boards → the registry,
sync.py). Two meanings on one name is how "sync" becomes a lie; the new
store-facing verb is named for its target instead. Adoption semantics in
``sync.py`` are untouched.

Exit law: a completed pass — including named skips — is rc 0; a fault
(Hermes not installed, a store error, an unreadable registry) is rc 1
with the reason on stderr, never a clean-looking nothing.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..core import hermes_sync, registry


def _fail(msg: str) -> int:
    print(f"project sync-hermes: {msg}", file=sys.stderr)
    return 1


def render_text(doc: dict) -> list[str]:
    lines = []
    for r in doc["rows"]:
        note = f"  ({r['reason']})" if r["reason"] else ""
        hermes = r["hermes"] or "-"
        board = r["board"] or "none"
        lines.append(f"{r['project']:<20} {r['status']:<10} "
                     f"{r['repo']}  hermes={hermes}  board={board}{note}")
    c = doc["counts"]
    lines.append("counts: " + "  ".join(f"{k}={v}" for k, v in c.items()))
    lines.append("board links: never set — a bound board sends scratch "
                 "cards to <repo>/.worktrees/, bypassing the configured "
                 "root (design RISK note)")
    return lines


def cmd_sync_hermes(args: argparse.Namespace) -> int:
    try:
        projects = registry.load_registry(args.registry)
        doc = hermes_sync.sync(projects, db_path=getattr(args, "db", None))
    except (registry.RegistryError, hermes_sync.HermesSyncError, OSError) as exc:
        return _fail(str(exc))
    except Exception as exc:  # a store fault: name it, rc 1 — never a clean no-op
        return _fail(f"{type(exc).__name__}: {exc}")
    if getattr(args, "json", False):
        print(_json.dumps(doc, indent=2))
        return 0
    for line in render_text(doc):
        print(line)
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "sync-hermes",
        help="write repo entries (folder + attached orch) to the shared "
             "Hermes store",
        epilog=(
            "examples:\n"
            "  hscc project sync-hermes\n"
            "  hscc project --json sync-hermes\n"
            "Repo entries only: each registry entry becomes one Hermes\n"
            "project (its folder + its <name>-orch profile), matched by\n"
            "PRIMARY folder to what already exists. A match is only added\n"
            "to, never renamed, re-boarded or taken over. No board is ever\n"
            "set here (worktree-bypass RISK — board links wait for their\n"
            "own proof). Writes nothing until a person runs it; the\n"
            "registry itself keeps its bytes. The separate `sync` verb\n"
            "stays the adoption command and is untouched."
        ),
    )
    p.add_argument("--db", default=None, metavar="PATH",
                   help="projects.db path override (tests / unusual installs)")
    # NO --registry of our own (the NESTED 08 trap, decide.py's note).
    p.set_defaults(func=cmd_sync_hermes)


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py — same shape as every other command module here."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project sync-hermes --help`")
    return func(args)
