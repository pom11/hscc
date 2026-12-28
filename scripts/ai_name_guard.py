#!/usr/bin/env python3
"""Refuse AI-assistant attribution names in this PUBLIC repository.

pom11/hscc is public. Agents that build this repo kept naming the assistant
that reviewed their work: in test comments, PR bodies, and a squashed commit
message that reached main (the merge queue squashes every commit message of a
PR into main, so a commit message is as public as a file). The operator's
rule: no AI attribution anywhere, ever. This module is the one detector; its
callers are

  * ``.githooks/pre-commit``  -- ``--staged``: files in the index
  * ``.githooks/commit-msg``  -- ``--message-file FILE``: the commit message
    file git hands the hook (``$1``)
  * ``.github/workflows/address-guard.yml`` -- ``--tracked`` on every push and
    PR, plus ``--stdin`` over the PR title, body and every commit message
  * ``scripts/tests/test_ai_name_guard.py`` -- the pytest gate
  * humans / orchestrators, pre-push -- ``--message TEXT``: TEXT *is* the
    message, scanned as content, never opened as a path (t_72da91e1: the old
    shape opened it as a path, so every real multi-line message died with
    rc=2 "cannot run" and the check silently never ran)

The names are assembled from fragments so this file never carries them
literally (a guard that matches itself cannot be enforced). Write "the
reviewer" or "the operator" instead of an assistant's name.

Stdlib only, no network: the hooks run it on every commit.
Exit codes: 0 clean, 1 offender found, 2 cannot run. rc=2 is a file/git read
failure only (``--tracked`` / ``--staged`` / ``--message-file``): a message
given to ``--message`` is scanned directly and can never "cannot run".
"""

from __future__ import annotations

import argparse
import os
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
    # (t_ccb2b95c F-4) A bare `git ls-files` restricts to the CALLER's
    # subtree, and a relative open() reads from the cwd — so a pre-flight
    # run from a subdirectory reported a tracked tree it never saw.
    # "--tracked" is documented as EVERY tracked file: resolve the
    # toplevel, read the whole index, root the reads there — the same
    # posture as address_guard._git (always `git -C <repo>`).
    top = _git("rev-parse", "--show-toplevel").strip()

    paths = [p for p in _git("-C", top, "ls-files", "-z").split("\0") if p]

    def read(p):
        with open(os.path.join(top, p), "rb") as fh:
            return fh.read()
    return _scan_paths(paths, read)


def scan_staged() -> list[str]:
    # ACMRT, not ACMR: both commit-time gates must judge the SAME staged
    # population (t_ccb2b95c F-3; the two-gates-one-verdict law lives in
    # address_guard.py's module docstring) — a typechange (T) path is
    # scanned by the address gate's ACMRT filter and must not escape here.
    paths = [p for p in _git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z").split("\0") if p]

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
    g.add_argument("--message", metavar="TEXT", help="scan this commit message STRING as content (never a path)")
    g.add_argument("--message-file", metavar="FILE", help="scan a commit message file (what the commit-msg hook passes)")
    g.add_argument("--stdin", action="store_true", help="scan stdin")
    a = ap.parse_args(argv)
    # --message reads no file, so a real message can never land in the
    # rc=2 "cannot run" branch: before t_72da91e1 it opened its argument as
    # a path and every multi-line message exited 2 -- a silent no-check.
    #
    # Message modes judge the WHOLE text, # lines included (t_ccb2b95c
    # F-5): the old _strip_comments rested on a false premise -- git strips
    # '#' lines only for EDITOR commits; `git commit -m` uses
    # cleanup=whitespace and COMMITS them (git-commit(1), --cleanup=
    # default), so an exempted '#'-line was committed history the tool had
    # called clean. The other message gate (address_guard --message-file)
    # always judged raw lines; one population for both.
    if a.message is not None:
        hits = scan_text("commit message", a.message)
    else:
        try:
            if a.tracked:
                hits = scan_tracked()
            elif a.staged:
                hits = scan_staged()
            elif a.message_file is not None:
                with open(a.message_file, encoding="utf-8", errors="replace") as fh:
                    hits = scan_text("commit message", fh.read())
            else:
                hits = scan_text("stdin", sys.stdin.read())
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
