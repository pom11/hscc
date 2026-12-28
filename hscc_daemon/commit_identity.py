"""Commit-identity policy for this PUBLIC repo — the single authority.

An author/committer identity on any commit here must be one of:

  * the operator's pom11 identity (name ``pom11``, the noreply email), or
  * a fleet role name — the identifiers under ``hscc-roles/roles/`` (e.g.
    ``backend-engineer``, ``ios-engineer``), the identities worker commits
    have carried historically (``<role> <role@hscc.local>`` and friends).

Anything else — most notably the machine's local account identity, in either
of its observed shapes (``<account>@users.noreply.github.com``) — must never
author a commit that reaches a PR: a squash-merge publishes a
``Co-authored-by`` line for EVERY distinct commit author, so a foreign
identity lands on PUBLIC main (PR #880). GitHub composes that trailer
server-side, so identity is enforced where it is still cheap: the
``.githooks/pre-commit`` gate (via ``scripts/commit_identity_guard.py``) and
the merge queue's pre-merge check (``merge_queue.py``), both of which import
this module. Detection must live HERE only — inline ``-c user.name=...``
overrides and ``GIT_AUTHOR_*`` env are legitimate git features, so the check
runs against the RESOLVED identity, never the config file.
"""

from __future__ import annotations

import os

#: The operator's identity name as it appears on main.
POM11 = "pom11"

#: The operator's public identity: the GitHub noreply address. The personal
#: mailbox seen in old history is deliberately NOT an allowed identity — a
#: private address must not be recognised by, let alone written into, a
#: public repo's policy (t_c921576a; no history rewrite is an operator call).
POM11_EMAILS = frozenset({
    "60760299+pom11@users.noreply.github.com",
})


def _default_roles_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "hscc-roles", "roles")


def known_role_names(roles_dir: str | None = None) -> frozenset:
    """Role identifiers from ``hscc-roles/roles/*.yaml`` (filename stems).

    Extension matched case-insensitively (``.md`` vs ``.MD``); a missing or
    unreadable directory answers as the empty set, never raises.
    """
    names = set()
    try:
        entries = os.listdir(roles_dir or _default_roles_dir())
    except OSError:
        return frozenset()
    for fn in entries:
        stem, ext = os.path.splitext(fn)
        if ext.lower() in (".yaml", ".yml") and stem:
            names.add(stem)
    return frozenset(names)


def is_allowed_identity(name: str, email: str,
                        role_names: frozenset | None = None) -> bool:
    """True for the pom11 identity or a known fleet role name."""
    name = (name or "").strip()
    email = (email or "").strip().lower()
    if name == POM11 and (not email or email in POM11_EMAILS):
        return True
    if role_names is None:
        role_names = known_role_names()
    return name in role_names


def filter_co_authors(identities, role_names: frozenset | None = None) -> list:
    """The merge queue's Co-authored-by builder.

    ``identities`` is an iterable of ``(name, email)`` pairs — the distinct
    commit-author identities a squash would publish ``Co-authored-by``
    trailers for. Returns the kept subset: everything that is neither the
    pom11 identity nor a known role name is DROPPED.
    """
    return [ident for ident in identities
            if is_allowed_identity(ident[0], ident[1], role_names)]


def disallowed_identities(identities, role_names: frozenset | None = None) -> list:
    """The complement of ``filter_co_authors`` — what a merge must refuse."""
    return [ident for ident in identities
            if not is_allowed_identity(ident[0], ident[1], role_names)]
