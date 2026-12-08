#!/usr/bin/env python3
"""CI driver: scan the PR title/body and every PR commit message (t_8354ff9e).

WHY A DRIVER AND NOT INLINE BASH: the population is JSON — `gh pr view
--json title,body` and `gh api /pulls/N/commits` — and a message may contain
anything, including text that looks like a shell or jq structure. Shell glue
over that is where silent skips live; the driver parses the JSON properly and
feeds each blob to the guard's OWN message mode
(`scripts/address_guard.py`, message/body section). NO SECOND REGEX — every
pattern lives in the guard module, loaded here by importlib like the other
scripts in this repo do.

PER-SOURCE SCOPES. Offenders print as `pr:<line>: ...` and
`commit <short-sha>:<line>: ...`, so the author can find the exact message
without a value ever being echoed.

NEVER PRINTS A MATCHED VALUE — the guard's message-mode report is value-free
by construction, and this driver adds only fixed strings and JSON structure
handling to it. One deliberate extra: a JSON decode failure prints only
`json.loads raised ValueError` (TYPE names), never the exception text —
`JSONDecodeError.__str__` can carry a source excerpt, and the "source" here
is a commit message that may be the leak.

Exit codes, mirroring the guard: 0 clean, 1 offender found, 2 cannot run.
An explicitly named --names-file that is missing/unreadable is rc=2, NOT a
name-less pass — the CI secret is passed this way, and a step whose secret
failed to materialise must fail closed, the same posture as the redactor.

Stdlib only, like the guard itself.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "address_guard", REPO / "scripts" / "address_guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("scripts/address_guard.py is not loadable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_json(path, guard):
    """Parse one gh-produced JSON file. On failure, rc=2 with a message that
    carries only the exception TYPE — the file content is PR text and may be
    the leak itself."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
        return json.loads(raw)
    except (OSError, ValueError) as exc:
        raise guard.GuardError(
            f"{Path(path).name}: json read raised {type(exc).__name__}") from exc


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Scan PR title/body + commit messages via the address guard")
    ap.add_argument("--pr-json", required=True,
                    help="file: `gh pr view --json title,body` output")
    ap.add_argument("--commits-json", required=True,
                    help="file: `gh api /pulls/N/commits --paginate` output")
    ap.add_argument("--names-file", default=None,
                    help="private banned names for the guard's message mode "
                         "(may be an EMPTY file; a MISSING one is rc=2)")
    args = ap.parse_args(argv)

    try:
        guard = _load_guard()
    except (RuntimeError, OSError) as exc:
        print(f"scan_pr_messages: CANNOT RUN — guard load raised "
              f"{type(exc).__name__}", file=sys.stderr)
        return 2

    try:
        patterns = (guard.private_name_patterns(guard.load_names_file(args.names_file))
                    if args.names_file else [])
        pr = _read_json(args.pr_json, guard)
        commits = _read_json(args.commits_json, guard)
        title = str(pr["title"])
        body = str(pr.get("body") or "")
        if not isinstance(commits, list):
            raise guard.GuardError("commits json is not a list")
    except guard.GuardError as exc:
        # GuardError messages are fixed strings by construction (the guard
        # names only {p.name}; here only file names and type names).
        print(f"scan_pr_messages: CANNOT RUN — {exc}", file=sys.stderr)
        return 2
    except (KeyError, TypeError, RuntimeError) as exc:
        print(f"scan_pr_messages: CANNOT RUN — {type(exc).__name__}",
              file=sys.stderr)
        return 2

    offenders = guard.message_offenders(title + "\n" + body, patterns, "pr")
    for i, c in enumerate(commits):
        try:
            sha = str(c["sha"])
            message = str(c["commit"]["message"])
        except (KeyError, TypeError) as exc:
            print(f"scan_pr_messages: CANNOT RUN — commits[{i}] raised "
                  f"{type(exc).__name__}", file=sys.stderr)
            return 2
        offenders += guard.message_offenders(
            message, patterns, "commit " + sha[:10])

    if offenders:
        print(guard.message_report(offenders, scope="pull request"),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
