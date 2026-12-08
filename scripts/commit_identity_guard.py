#!/usr/bin/env python3
"""pre-commit entry: block a commit whose resolved identity is outside the
fleet set (pom11 / a known role name).

Why the hook checks the RESOLVED identity (``git var``) and not a config
file: the #880 incident commits were authored as the machine's local account
by an inline ``git -c user.name=... -c user.email=... commit`` — legitimate
git, wrong identity. Only ``git var GIT_AUTHOR_IDENT`` / ``GIT_COMMITTER_IDENT``
sees through ``-c`` overrides and ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` env.

The policy lives in hscc_daemon/commit_identity.py — ONE authority, shared
with the merge queue's pre-merge check. This file is plumbing: resolve
python's import path, read the two identities, ask the policy, exit.

Skips silently (exit 0) only when the policy module is absent — e.g. a
hook-test sandbox that copies just part of the tree, mirroring the
ai_name_guard precedent inside the hook itself.
"""

import os
import re
import subprocess
import sys


def _resolved_identity(var: str):
    """``git var GIT_{AUTHOR,COMMITTER}_IDENT`` parsed to (name, email)."""
    proc = subprocess.run(["git", "var", var], capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    match = re.match(r"^(.*?)\s*<([^>]*)>\s*(?:\d+ .*)?$", value)
    if match:
        return match.group(1).strip(), match.group(2)
    return value, ""


def main(argv) -> int:
    args = list(argv)
    if "--repo" in args:  # hook passes it for shape-parity; git var uses cwd
        idx = args.index("--repo")
        del args[idx:idx + 2]
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    try:
        from hscc_daemon import commit_identity as policy
    except ImportError:
        return 0  # policy absent (hook-test sandbox); nothing to enforce
    roles = policy.known_role_names()
    blocked = []
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        ident = _resolved_identity(var)
        if ident is None:
            print(f"commit-identity: cannot resolve {var} — commit blocked.",
                  file=sys.stderr)
            return 1
        if not policy.is_allowed_identity(ident[0], ident[1], roles):
            blocked.append(f"  {var}: {ident[0]} <{ident[1]}>")
    if blocked:
        print("commit-identity: BLOCKED — commits to this PUBLIC repo must be "
              "authored as the operator's pom11 identity or a fleet role name "
              f"(known roles: {len(roles)}).", file=sys.stderr)
        print("\n".join(blocked), file=sys.stderr)
        print("  Commit with the configured identity instead of an inline "
              "`-c user.name=...` / GIT_AUTHOR_* override.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
