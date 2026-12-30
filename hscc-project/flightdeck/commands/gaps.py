"""gaps.py — `hscc project gaps`: what was built and not finished (read-only).

Presents :mod:`flightdeck.core.gaps`. Only gaps and unanswered questions are
printed; ``--all`` adds the clean rows. The exit code is 0 for every readable
outcome (a gap is a report, not an error) and 2 when the project or the
registry cannot be read. Nothing in the repo, on the board or on GitHub is
changed; the only write is the ``git fetch`` that ``--no-fetch`` leaves out.
"""

from __future__ import annotations

import argparse
import json
import sys

from ..core import gaps, registry
from ._theme import escape, make_console, panel

SHOWN = 5        # items per row; --json always carries all of them
_COLOUR = {"gap": "warn", "unchecked": "error", "accepted": "dim", "ok": "ok"}


def _by_repo(projects) -> list[tuple[str, str]]:
    """[(names, repo path)]: two projects on one repo are one question."""
    names: dict[str, list[str]] = {}
    for p in projects:
        names.setdefault(p.repo, []).append(p.name)
    return [(" + ".join(n), repo) for repo, n in names.items()]


def _lines(rows, show_all) -> list[str]:
    out = []
    for r in rows:
        if r["state"] in ("ok", "accepted") and not show_all:
            continue
        tag = _COLOUR[r["state"]]
        out.append(f"[{tag}]{r['state']}[/{tag}] {escape(r['check'])}: {escape(r['detail'])}")
        out += [f"    - {escape(i)}" for i in r["items"][:SHOWN]]
        if len(r["items"]) > SHOWN:
            out.append(f"    … {len(r['items']) - SHOWN} more (--json lists all)")
    return out or ["[ok]nothing missing[/ok]"]


def run(args: argparse.Namespace, registry_path: str) -> int:
    try:
        projects = registry.load_registry(registry_path)
        if args.name:
            projects = [registry.get_project(args.name, registry_path)]
    except registry.RegistryError as exc:
        print(f"gaps: {exc}", file=sys.stderr)
        return 2
    scan = getattr(args, "scan", None) or gaps.scan
    result = [{"project": names, "rows": scan(repo, fetch=not args.no_fetch)}
              for names, repo in _by_repo(projects)]
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return 0
    console = make_console()
    if not result:
        console.print(panel("gaps", "no project in the registry"))
    for entry in result:
        console.print(panel(f"gaps — {escape(entry['project'])}",
                            "\n".join(_lines(entry["rows"], args.all))))
    return 0


def build_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "gaps",
        help="what was built and not finished: unreleased work, old PRs, "
             "undocumented settings, README behind the code (read-only)",
        epilog="example: hscc project gaps hscc   (without a name: every project). "
               "A gap you decided to keep goes in the repo's .hscc-gaps file, "
               "one 'check name: reason' per line.",
    )
    p.add_argument("name", nargs="?", default=None, help="project name (default: all)")
    p.add_argument("--all", action="store_true", help="also show clean and accepted rows")
    p.add_argument("--no-fetch", action="store_true",
                   help="skip `git fetch`: answer from the last fetched state")
