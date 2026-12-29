"""brief.py — the ONE brief comment a card gets when it enters an effort.

NESTED 10, design part 4
(``docs/design/2026-12-24-nested-projects.md``): "When a card enters an
effort, hscc adds ONE comment with the brief path, a digest of the brief
and the effort's decisions. If the brief changes before the card starts,
the comment is refreshed. Running cards are not touched." — and the
card's harder law: ONE comment per card, idempotent, NEVER duplicated on
re-run.

The refresh clause met a measured backend: ``hermes_cli.kanban_db``
offers ``add_comment`` (l.1617) and ``list_comments`` (l.1646) and NO
UPDATE or DELETE for ``task_comments`` — a posted comment cannot be
replaced. So the two clauses are reconciled through the comment's own
identity: the marker line ``hscc:brief <sha>`` commits the content, a
re-run compares shas, and a changed digest yields the ``stale`` VERDICT
rather than a second post. True refresh needs an upstream
``update_comment`` — proposed upstream, never faked with a duplicate.

The Playbook line follows the PLAYBOOK 03 wording agreement: exactly the
single line ``Playbook: <path>``, the path printed verbatim from the
caller's argument — the resolver lives in another lane
(``hscc-roles/playbook_status.py``, PR 1134, unmerged at this base), so
this module derives NO path of its own.

No I/O lives here except :func:`digest_brief`'s read of the brief file;
comment reads/writes are call-site functions the caller passes, which is
what keeps every law of this file testable without a board.
"""

from __future__ import annotations

import hashlib
import os
import re

#: First-line marker of a brief comment. Matching is prefix-matching —
#: any comment that opens with it is AN hscc brief comment, whoever typed
#: it: the ONE-comment law protects the card, not the author.
BRIEF_MARKER = "hscc:brief"

#: The author on record when the sweeper posts: the brief is hscc's act,
#: not a person's opinion (``add_comment`` requires a non-empty author).
BRIEF_AUTHOR = "hscc"

_SHA_RE = re.compile(r"\A[0-9a-f]{12}\Z")

#: :func:`digest_brief` shape — at most this many non-empty lines, each
#: clipped to this width (an ellipsis marks the cut). A card comment is a
#: postcard, not a mirror of the brief: the path rides with it for the
#: full text.
DIGEST_LINES = 6
DIGEST_WIDTH = 100

_STALE_NOTE = (
    "an hscc:brief comment with DIFFERENT content is already on the card; "
    "kanban_db cannot edit or delete a comment, so the stale one stays — "
    "ONE comment is the law, refresh is an upstream update_comment ask"
)


class BriefError(Exception):
    """A brief that cannot be read. The fault, named, is the message."""


# --------------------------------------------------------------------------- #
# The brief's own words
# --------------------------------------------------------------------------- #

def digest_brief(path) -> list[str]:
    """The brief's leading lines — markup-stripped, clipped, honest.

    Same read law as effort_status's ``_goal_of`` (expanduser, blank lines
    skipped, a leading ``#`` is markup). An unreadable brief RAISES
    :class:`BriefError` naming the path and the fault: a comment that
    promised the brief and carried nothing would be a quiet zero with the
    effort's name on it.
    """
    resolved = os.path.expanduser(str(path))
    try:
        with open(resolved, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise BriefError(
            f"brief {resolved} unreadable: {type(exc).__name__}: {exc}") from exc
    out: list[str] = []
    for line in raw.splitlines():
        line = line.strip().lstrip("#").strip()
        if not line:
            continue
        if len(line) > DIGEST_WIDTH:
            line = line[:DIGEST_WIDTH] + "…"
        out.append(line)
        if len(out) >= DIGEST_LINES:
            break
    return out


# --------------------------------------------------------------------------- #
# The comment — construction and identity
# --------------------------------------------------------------------------- #

def comment_body(*, effort: str, brief: str, digest: list[str],
                 decisions: list[str], playbook: str | None = None) -> str:
    """The ONE comment for a card entering ``effort`` — a pure string.

    Layout (stable so a re-run's sha comparison is fair):

        hscc:brief <sha-of-everything-below>

        Playbook: <verbatim — only when supplied>
        Brief: <path>

        Brief digest:
        - <brief line>…

        Decisions:
        - <entry>…                (empty store: ``none recorded``)

    The sha covers everything below the marker, so any change to brief
    path, brief text, decisions or playbook moves the marker — the
    identity a re-run compares. ``decisions`` entries render verbatim
    (the store's reader already formats them; an UNKNOWN line included).
    ``playbook`` is printed verbatim and NEVER touched — no second path
    derivation lives here while another lane owns the resolver.
    """
    lines: list[str] = []
    if playbook is not None:
        lines.append(f"Playbook: {playbook}")
    lines.append(f"Brief: {brief}")
    lines.append("")
    lines.append("Brief digest:")
    lines.extend(f"- {d}" for d in digest)
    lines.append("")
    if decisions:
        lines.append("Decisions:")
        lines.extend(f"- {d}" for d in decisions)
    else:
        lines.append("Decisions: none recorded")
    body = "\n".join(lines)
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    return f"{BRIEF_MARKER} {sha}\n\n{body}"


def card_sha(body) -> str | None:
    """The content sha of a brief comment — ``None`` for anything else.

    Only 12 lowercase hex after the marker counts: a hand-written
    ``hscc:brief hello`` is an ordinary comment wearing a costume, and
    treating it as a brief post would let a fake marker silence the
    sweeper on a card that was never briefed.
    """
    first = str(body or "").splitlines()[0] if body else ""
    if not first.startswith(BRIEF_MARKER + " "):
        return None
    rest = first[len(BRIEF_MARKER) + 1:].strip()
    return rest if _SHA_RE.match(rest) else None


# --------------------------------------------------------------------------- #
# The ONE-comment law
# --------------------------------------------------------------------------- #

def ensure_card_brief(card: dict, body: str, *, comments_for, add_comment):
    """Post, keep, or report STALE — the ONE-comment law in one call.

    * no brief comment on the card  →  ``add_comment`` ONCE → ``posted``.
    * a brief comment with THIS sha  →  nothing written → ``unchanged``.
    * a brief comment with ANOTHER sha  →  nothing written → ``stale`` +
      a note naming the missing surface. The design's "refreshed" clause
      has no backend (no UPDATE/DELETE on ``task_comments``); a fresh
      post would be exactly the duplicate the card forbids, so the
      verdict carries the news and the card stays single-commented.

    ``comments_for(card_id)`` and ``add_comment(card_id, body)`` are the
    caller's I/O, referenced at the call site by the command — the seam
    law this lane's tests replace.
    """
    want = card_sha(body)
    existing = [c.get("body") for c in (comments_for(str(card.get("id"))) or [])]
    have = {s for s in (card_sha(b) for b in existing) if s is not None}
    if want in have:
        return "unchanged", ""
    if have:
        return "stale", _STALE_NOTE
    add_comment(str(card.get("id")), body)
    return "posted", ""
