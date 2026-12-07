#!/usr/bin/env python3
"""Refuse AI-assistant attribution names in this PUBLIC repository.

pom11/hscc is public. Agents that build this repo kept naming the assistant
that reviewed their work: in test comments, PR bodies, and a squashed commit
message that reached main (the merge queue squashes every commit message of a
PR into main, so a commit message is as public as a file). The operator's
rule: no AI attribution anywhere, ever. This module is the one detector; its
callers are

  * ``.githooks/pre-commit``  -- ``--staged``: files in the index
  * ``.githooks/commit-msg``  -- ``--message FILE``: the commit message
  * ``.github/workflows/address-guard.yml`` -- ``--tracked`` on every push and
    PR, plus ``--stdin`` over the PR title, body and every commit message
  * ``scripts/tests/test_ai_name_guard.py`` -- the pytest gate

The names are assembled from fragments so this file never carries them
literally (a guard that matches itself cannot be enforced). Write "the
reviewer" or "the operator" instead of an assistant's name.

Stdlib only, no network: the hooks run it on every commit.
Exit codes: 0 clean, 1 offender found, 2 cannot run.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

# Assembled at import time; never write these words literally in the repo.
_NAMES = ("cl" + "aude",)
PATTERN = re.compile("|".join(re.escape(n) for n in _NAMES), re.IGNORECASE)


def find(text: str) -> list[int]:
    """1-based line numbers of ``text`` that carry a forbidden name."""
    return [i for i, line in enumerate(text.splitlines(), 1) if PATTERN.search(line)]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _scan_paths(paths: list[str], read) -> list[str]:
    hits = []
    if PATTERN.search("\n".join(paths)):
        hits += [f"{p}: (file name)" for p in paths if PATTERN.search(p)]
    for p in paths:
        try:
            data = read(p)
        except (OSError, subprocess.CalledProcessError):
            continue
        if b"\0" in data[:8192]:
            continue  # binary
        for n in find(data.decode("utf-8", "replace")):
            hits.append(f"{p}:{n}")
    return hits


def scan_tracked() -> list[str]:
    paths = [p for p in _git("ls-files", "-z").split("\0") if p]

    def read(p):
        with open(p, "rb") as fh:
            return fh.read()
    return _scan_paths(paths, read)


def scan_staged() -> list[str]:
    paths = [p for p in _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0") if p]

    def read(p):
        return subprocess.run(["git", "show", f":{p}"], check=True, capture_output=True).stdout
    return _scan_paths(paths, read)


def scan_text(label: str, text: str) -> list[str]:
    return [f"{label}:{n}" for n in find(text)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--tracked", action="store_true", help="scan every tracked file")
    g.add_argument("--staged", action="store_true", help="scan the files in the index")
    g.add_argument("--message", metavar="FILE", help="scan a commit message file")
    g.add_argument("--stdin", metavar="LABEL", help="scan stdin (PR title/body, commit log)")
    a = ap.parse_args(argv)
    try:
        if a.tracked:
            hits = scan_tracked()
        elif a.staged:
            hits = scan_staged()
        elif a.message:
            with open(a.message, encoding="utf-8", errors="replace") as fh:
                text = "\n".join(l for l in fh.read().splitlines() if not l.startswith("#"))
            hits = scan_text("commit message", text)
        else:
            hits = scan_text(a.stdin, sys.stdin.read())
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"ai_name_guard: cannot run: {exc}", file=sys.stderr)
        return 2
    if hits:
        print("ai_name_guard: AI-assistant name found (public repo: write 'the reviewer'):", file=sys.stderr)
        for h in hits:
            print(f"  {h}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
