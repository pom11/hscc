"""Single-pad item view, delegated to the orchpad CLI (t_24bcd722).

The ``GET /v1/orchpad/overview`` sibling answers "how is every pad doing"
(cross-pad totals, verbatim passthrough). This module answers the other
question — "what is ON the configured pad" — as item rows a widget can
render. The source is still exactly one orchpad command:

    orchpad show [PAD_DIR] --json --color never

With no ``pad_dir`` argument orchpad resolves its own configured pad
(``$ORCHPAD_HOME``, else ``~/.orchpad``); this module never hard-codes a
path and never re-implements that ladder. The binary resolution is shared
with ``orchpad_overview.resolve_orchpad_bin`` — one rule for where orchpad
lives, so the two surfaces can never disagree about it.

Widget-safety is the reason the projection lives HERE rather than in the
route (the same reason ``run_overview`` owns the speak line): every consumer
of this payload — the route, a future agent tool — gets the SAME capped
view, and the 200-char notes rule cannot be re-forgotten downstream.

HARD RULE (card t_24bcd722): ``notes`` never exceeds ``NOTES_CAP``
characters, truncated server-side. ``has_notes`` / ``has_url`` stay booleans
so a surface can badge an item without owning the url or the full notes.

Key sets are unconditional: EVERY return path (success, empty pad, missing
binary, timeout, unparsable JSON) returns the same top-level keys and every
item carries the same 15 keys. A widget decoder can then treat absence of
data as empty values, never as a schema change.
"""

from __future__ import annotations

import json
import subprocess
from typing import Optional

from hscc_daemon.orchpad_overview import resolve_orchpad_bin

NOTES_CAP = 200  # hard card rule: note text never leaves the server past 200
DEFAULT_TIMEOUT_S = 20.0

SHOW_ARGS = ["show", "--json", "--color", "never"]

#: The item keys this module publishes, in stable order. Not enforced as a
#: runtime guard — it is the shape ``_project_item`` builds and the tests
#: compare against, written down once instead of in three places.
ITEM_KEYS = ("id", "kind", "description", "boards", "status", "priority",
             "due", "tags", "parent", "subtasks", "has_notes", "has_url",
             "notes", "created", "updated")


def _fail(error: str) -> dict:
    """The degraded answer — SAME key set as the healthy one, by construction."""
    return {"ok": False, "boards": [], "items": [], "stats": {},
            "error": error, "speak": "Orchpad pad view unavailable."}


def run_pad_view(pad_dir: Optional[str] = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """Project the configured pad (or ``pad_dir``) into a widget-safe view.

    Never raises: a missing/broken orchpad is ``ok: False`` data with the
    real reason, not an exception and not a 500 — the same degradation
    contract ``run_overview`` publishes.
    """
    # resolve_orchpad_bin is the ONE binary rule (PATH, then interpreter
    # sibling) — shared with the overview surface so both resolve identically.
    bin_path = resolve_orchpad_bin()
    if not bin_path:
        return _fail("orchpad is not installed (hscc doctor shows the "
                     "orchpad row; install via hscc-bootstrap)")
    argv = [bin_path, *SHOW_ARGS]
    if pad_dir:
        argv.append(str(pad_dir))
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return _fail(f"orchpad timed out after {timeout_s:g}s")
    except Exception as exc:  # noqa: BLE001 — spawn failure of ANY kind is data
        # OSError is the documented shape (binary vanished mid-run); the
        # swallow is deliberately broader: a spawn that dies ANY other way
        # must still answer the same 6-key degraded shape, because this
        # payload is polled by widget decoders that treat a schema change
        # as a broken surface.
        return _fail(f"orchpad failed to start: {exc}")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return _fail(f"orchpad exited {proc.returncode}"
                     + (f": {tail[-1]}" if tail else ""))
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError) as exc:
        return _fail(f"orchpad JSON unparsable: {exc}")
    if not isinstance(data, dict):
        return _fail("orchpad JSON is not an object at the top level")
    pads = data.get("pads") or []
    if not pads:
        # An empty configured pad is a real answer, not a failure.
        return {"ok": True, "boards": [], "items": [],
                "stats": data.get("stats") or {},
                "error": None, "speak": "Pad is empty."}
    pad = pads[0]  # `show` without --all-under answers exactly one pad
    boards = [str(b.get("name", "")) for b in (pad.get("boards") or [])]
    raw_items = [item for board in (pad.get("boards") or [])
                 for item in (board.get("items") or []) if isinstance(item, dict)]
    items = project_items(raw_items)
    stats = data.get("stats") or {}
    return {"ok": True, "boards": boards, "items": items, "stats": stats,
            "error": None, "speak": _speak(items, boards)}


def project_items(raw_items: list) -> list:
    """Project orchpad item dicts into the 15-key widget rows, pad order kept.

    ``subtasks`` is derived here (children point at parents in the store;
    the reverse index is a read-side concern). IDENTITY is passed through
    UNCOERCED: orchpad ids are integers (measured — 1, 2, …), and a
    ``str()`` anywhere here would ship rows whose ``id`` and ``subtasks``
    disagree on type and break a typed decoder. Notes are capped to
    ``NOTES_CAP`` — the hard rule — and only the derived booleans reveal a
    url's existence.

    Each id is served AT MOST ONCE, first occurrence winning. ``show
    --json`` emits a multi-board item once per board (measured with the
    real writer: ``-m 2 board-1 board-2`` → two copies, and every copy
    already carries the FULL boards list, so keeping the first loses no
    board); without this collapse the payload would serve duplicate ids —
    an ``Identifiable`` collision for SwiftUI, a ``speak`` count inflated
    past ``stats.total``, and a duplicated child double-listed in its
    parent's ``subtasks``. Dedup runs BEFORE the subtasks index is built,
    which is what keeps that index free of repeats too.
    """
    seen: set = set()
    unique: list = []
    for raw in raw_items:
        ident = raw.get("id")
        if ident in seen:
            continue
        seen.add(ident)
        unique.append(raw)
    subtasks: dict = {}
    for raw in unique:
        parent = raw.get("parent")
        if parent is not None:
            subtasks.setdefault(parent, []).append(raw.get("id"))
    return [_project_item(raw, subtasks.get(raw.get("id"), []))
            for raw in unique]


def _project_item(raw: dict, subtask_ids: list) -> dict:
    notes = str(raw.get("notes") or "")[:NOTES_CAP]
    return {
        "id": raw.get("id"),
        "kind": raw.get("kind"),
        "description": str(raw.get("description") or ""),
        "boards": [str(b) for b in (raw.get("boards") or [])],
        "status": raw.get("status"),
        "priority": raw.get("priority"),
        "due": raw.get("due"),
        "tags": [str(t) for t in (raw.get("tags") or [])],
        "parent": raw.get("parent"),
        "subtasks": subtask_ids,
        "has_notes": bool(raw.get("notes")),
        "has_url": bool(raw.get("url")),
        "notes": notes,
        "created": raw.get("created_at"),
        "updated": raw.get("updated_at"),
    }


def _speak(items: list, boards: list) -> str:
    if not items:
        return "Pad is empty."
    return (f"{len(items)} item{'s' if len(items) != 1 else ''} across "
            f"{len(boards)} board{'s' if len(boards) != 1 else ''}.")
