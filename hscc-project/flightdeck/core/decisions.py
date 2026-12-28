"""Shared decisions store: ONE append-only, dated file per effort.

Build task 9 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), part 5:
"``hscc project decide EFFORT "text"`` appends a dated decision."

Where it lives — under the TREE dir, one file per effort::

    <dir of tree.yaml>/decisions/<effort>.md

An effort's name is already refused by the tree's own law if it contains
``/`` or whitespace (:func:`_checked_name` repeats that refusal here,
because a store never trusts the caller that reached it).

Entry format — one decision, one line::

    - 2026-12-24T09:00:00+02:00 — gate on claim, not dispatch

Law enforced here:

* **append-only**: an append opens with ``"a"`` and can only add bytes;
  the previous bytes are never rewritten, for no reason whatsoever.
* **dated**: every entry carries a full ISO timestamp with a UTC offset,
  the operator's own zone — never a bare date, never a floating time.
* **one line per decision**: text containing a newline is REFUSED, not
  re-wrapped — silently re-wrapping edits the decision.
* **a missing file is a checked nothing**: reads answer ``[]``. "None
  recorded" is then, and only then, an answer that looked.
* **a file that cannot be read is never the empty list**: it answers one
  ``UNKNOWN`` line naming the fault (the lane's standing law — unknown
  is never zero).
* **hand edits survive**: a line that is not an entry shape is returned
  verbatim, shown rather than silently dropped.

The registry file is never opened here at all (release law of the whole
nested lane); a ``registry_path`` only ever contributes a directory,
through :func:`tree.resolve_tree_path`.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import tree as _tree

DECISIONS_DIRNAME = "decisions"

#: One stored entry: ``- <iso-stamp> — <text>``.
_ENTRY_RE = re.compile(r"^- (\S+) — (.*)$")


class DecisionError(Exception):
    """A refusal to record: nothing was opened, nothing was written."""


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def _checked_name(effort) -> str:
    """Effort names double as file names — the tree's own name law, enforced
    here too so the store never escapes its directory on a caller's say-so."""
    if not isinstance(effort, str) or not effort.strip():
        raise DecisionError(f"effort name must be a non-empty string, got {effort!r}")
    if "/" in effort or any(c.isspace() for c in effort):
        raise DecisionError(
            f"effort name {effort!r} must not contain '/' or whitespace")
    return effort


def decisions_dir(registry_path: str | None = None) -> Path:
    """``<dir of tree.yaml>/decisions`` — the tree dir the design names."""
    return _tree.resolve_tree_path(registry_path).parent / DECISIONS_DIRNAME


def path_for(effort: str, registry_path: str | None = None) -> Path:
    return decisions_dir(registry_path) / f"{_checked_name(effort)}.md"


# --------------------------------------------------------------------------- #
# Append
# --------------------------------------------------------------------------- #

def append_decision(effort: str, text: str, *,
                    registry_path: str | None = None,
                    when: datetime | None = None) -> str:
    """Append ONE dated decision; return the entry as stored (stamp first).

    ``when`` exists for tests and for any caller that must say WHEN a
    decision was taken; the default is the operator's own clock, offset and
    all. Every refusal raises :class:`DecisionError` BEFORE the file is
    opened — a refused decide leaves no file, no directory, no bytes.
    """
    _checked_name(effort)
    if not isinstance(text, str) or not text.strip():
        raise DecisionError(
            f"decision text is empty — decide records a decision, not a "
            f"placeholder (got {text!r})")
    if "\n" in text or "\r" in text:
        raise DecisionError(
            "a decision is one line — newlines are refused, not re-wrapped; "
            "record each decision as its own decide")
    body = text.strip()

    stamp = (when or datetime.now().astimezone()).isoformat(timespec="seconds")
    path = path_for(effort, registry_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    prefix = ""
    if path.exists() and path.stat().st_size > 0 \
            and not path.read_bytes().endswith(b"\n"):
        # a hand-touched last line must not swallow this entry; adding a
        # newline APPENDS a byte — it never rewrites the ones before it
        prefix = "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{prefix}- {stamp} — {body}\n")
    return f"{stamp} — {body}"


# --------------------------------------------------------------------------- #
# Read
# --------------------------------------------------------------------------- #

def read_decisions(effort: str, *,
                   registry_path: str | None = None) -> list[str]:
    """The effort's entries, in the order recorded.

    No file → ``[]``: a checked nothing, which is an answer. An unreadable
    file → ONE ``UNKNOWN`` line naming the fault — never ``[]``, which
    would claim the check happened. A line that is not an entry shape
    (someone edited the file) is returned as it stands: visible, dropped
    by nobody.
    """
    path = path_for(effort, registry_path)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"UNKNOWN — decisions file {path} unreadable: "
                f"{type(exc).__name__}: {exc}"]
    out: list[str] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        m = _ENTRY_RE.match(line)
        out.append(f"{m.group(1)} — {m.group(2)}" if m else line)
    return out
