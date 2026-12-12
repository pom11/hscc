"""digest.py — a READABLE, BOUNDED digest of a project's history.

``project digest <name>`` synthesises the project's real history into a short
human extract sized for a few thousand tokens — NEVER the raw transcripts.

The DECISION CONTENT and message COUNTERS come from the DEFAULT profile's
``state.db`` ``messages`` table, read through Hermes' PUBLIC storage
interface — ``persistence_assembly.open_persistence_reader`` + the store's
``messages.read_transcript`` (default view = ACTIVE only, i.e. exactly the
``active = 1`` rows). ``hermes_state``/``SessionDB`` is a deprecated
stand-in there (removal named v0.27.0) and is NOT imported by this module.
The archive markdown export ``~/.hermes/archive/telegram/<project>/`` is used
ONLY for the per-session header metadata (title / session_id / started /
ended) — never for bodies or counts, because its renderer re-inlines raw
``tool_calls`` JSON as text — exactly the corruption this module must never
repeat.

Decision extraction applies a strict whitelist over the ``messages`` rows (all
must hold): ``role in ('user','assistant')`` (excludes ``tool``/``system``/
``session_meta``), NOT an assistant message with ``tool_calls`` set (excludes
the JSON leak), content must not start with ``[CONTEXT COMPACTION`` (excludes
the compaction notice), and ``active = 1``.

This is a SYNTHESIS, never a merge: it reads/mutates nothing about the sessions
themselves. It never physically merges sessions (no tool_call adjacency, no
compaction-header hijack), never writes to ``state.db``, the registry, or a
kanban board. It only ever READS archive markdown headers and ``state.db``
messages through the public read-only storage door
(``open_persistence_reader`` — a reader never creates, migrates or repairs a
store).

Bounding (the hard requirement)
------------------------------
Per thread the digest keeps only: title, date range, message count, a SHORT
``decision`` extract, and the resume line. The ``decision`` extract mirrors
``map_sessions.bounded_sample``: the first N + last N user/assistant message
bodies with the omitted middle marked, hard-capped — so one huge session can
never blow the digest. If a session genuinely needs a model to summarise, that
stays an injectable seam that fails CLOSED to the head/tail extract; the digest
never emits a raw transcript body.

ENV FAULT VS DATA (mandatory)
-----------------------------
An unreadable Hermes runtime — one where the public storage door cannot be
imported, or where it refuses to open/read the DEFAULT profile's store —
raises into ``runtime_error`` on the digest, never an empty digest implying
the project has no history. A store that does not exist yet is ALSO rendered
as ``runtime_error`` here, because the digest's reader door cannot tell
"absent" from "unopenable" without a second privileged look; either way the
honest answer is "cannot read", never "no history". The archive files
themselves need no runtime to read, but the resume lines reference Hermes
profiles, so an environment fault must still be reported distinctly rather
than silently rendered as "no data".
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# Default archive export root (matches archive.py DEFAULT_OUT_DIR). The digest
# reads the per-project subdirectory ``<root>/<name>/``.
DEFAULT_ARCHIVE_DIR = "~/.hermes/archive/telegram"

# Total cap on the assembled digest text (a few thousand tokens is the target;
# this is the hard ceiling every caller can rely on).
DIGEST_MAX_CHARS = 12000

# Per-thread ``decision`` extract limits (mirror map_sessions.bounded_sample):
# first N + last N user/assistant message bodies, omitted middle marked, hard
# char cap so one huge session can never blow the digest.
SLICE_HEAD = 3
SLICE_TAIL = 2
SLICE_MAX_CHARS = 2000

# The resume profile for archived (Telegram) sessions — they live on the DEFAULT
# profile, never the <name>-orch one. Matches the card's "profile = default for
# telegram".
DIGEST_PROFILE = "default"

# A session file's metadata header, as archive.py renders it. Parsed (never
# regexed over the whole file) so a malformed file can never crash the digest.
# Each line has the shape ``- **<field>**: <value>`` — the ``^- `` prefix is
# part of the archive render, not of the value.
_META_RE = {
    "session_id": re.compile(r"^-\s*\*\*session id\*\*:\s*`([^`]*)`"),
    "started": re.compile(r"^-\s*\*\*started\*\*:\s*(.*)$"),
    "ended": re.compile(r"^-\s*\*\*ended\*\*:\s*(.*)$"),
}


def _resolve(path: str | None, default: str) -> Path:
    return Path(os.path.expanduser(path or default))


def _door_import_fault() -> str | None:
    """Return import-fault text when the public storage door is unimportable.

    The door is ``persistence_assembly`` + ``persistence`` — "the one door
    from application code to persistence" on the 1.0.2 runtime. Its import
    pulls the runtime's own config/YAML deps, so any import-time exception
    means THIS interpreter cannot host the runtime; the digest must surface
    that as ``runtime_error``, never as an empty digest implying "no
    history". Deliberately does NOT touch the deprecated
    ``hermes_state``/``SessionDB`` stand-in (removal named v0.27.0).
    """
    try:
        import persistence  # noqa: F401  (the probe IS the import)
        import persistence_assembly  # noqa: F401
    except Exception as exc:  # noqa: BLE001 — the exception IS the report
        return (
            f"cannot import the Hermes public storage interface "
            f"(persistence/persistence_assembly): {type(exc).__name__}: {exc}. "
            f"The `hscc` CLI runs under {sys.executable}; the door ships inside "
            "the Hermes runtime tree, so run e.g. "
            "~/.hermes/hermes-agent/venv/bin/hscc project digest — or install "
            "hscc-cli into that venv (hscc-bootstrap)."
        )
    return None


class _DoorReader:
    """One open public-door reader: forwards ``.messages`` / ``.scope`` to the
    bound handle, ``close()`` releases the door exactly once. The seam shape
    a test fake mirrors (``.messages.read_transcript`` + ``.close()``).
    """

    def __init__(self, ctx, handle):
        self._ctx = ctx
        self._handle = handle
        self._closed = False

    @property
    def messages(self):
        return self._handle.messages

    @property
    def scope(self):
        return self._handle.scope

    def close(self):
        if not self._closed:
            self._closed = True
            self._ctx.__exit__(None, None, None)


def _open_default_store_reader(profile):
    """Open ``profile``'s store READ-ONLY through the public storage door.

    1.0.2 public surface: ``persistence_assembly.profile_scope`` +
    ``open_persistence_reader`` + the handle's ``ready()`` eager open.
    ``profile`` is a profile NAME or a pre-resolved ``ProfileScope`` (tests
    target a temp home that way). A reader never creates, migrates or
    repairs a store, so an absent store is indistinguishable from an
    unopenable one from here — either raises, and the caller records the
    honest ``runtime_error`` rather than rendering "no history". Returns the
    opened door (a duck-typed reader: ``.messages`` + ``.close()``).
    """
    import persistence_assembly as assembly

    if not isinstance(profile, assembly.ProfileScope):
        profile = assembly.profile_scope(profile)
    # open_persistence_reader is a context manager; drive its protocol by
    # hand so the digest owns ONE door across the session loop, released by
    # close() in build_digest's finally.
    ctx = assembly.open_persistence_reader(profile.profile_dir)
    try:
        handle = ctx.__enter__()
        handle.ready()  # eager open: an unopenable store raises HERE, not mid-loop
    except BaseException:
        ctx.__exit__(*sys.exc_info())
        raise
    return _DoorReader(ctx, handle)


def _read_active_transcript(reader, session_id: str) -> list[dict]:
    """ACTIVE-view transcript rows for ``session_id`` via the public door.

    ``reader.messages.read_transcript`` is called with NO request argument:
    the door's own default (``request: TranscriptRead = TranscriptRead()``)
    IS the ACTIVE view — exactly the ``active = 1`` rows, chronological,
    decoded — so the production read is identical while the call itself
    needs no runtime import. That matters because tests inject a duck-typed
    reader (returning the same ``as_wire_row`` dicts directly; rows without
    ``as_wire_row`` pass through unchanged): an injected seam must run in an
    interpreter without the Hermes runtime tree on sys.path, and importing
    ``TranscriptRead`` here made every injected read fail-soft to
    ``message_count=0`` on such a runner (PR #964's red leg).
    """
    rows = []
    for row in reader.messages.read_transcript(session_id):
        rows.append(row.as_wire_row() if hasattr(row, "as_wire_row") else row)
    return rows


def _resolve_session_reader(_session_db):
    """Resolve the reader-provider seam (default: the public-door opener).

    ``None`` means "open the DEFAULT profile's store read-only via
    ``_open_default_store_reader``"; an injected callable (the test seam) is
    used as-is and must return a duck-typed public-door reader (``.messages``
    + ``.close()``).
    """
    return _session_db if _session_db is not None else _open_default_store_reader


def _read_transcript_fn():
    """The transcript-read seam (module-indirected for tests; production
    reads the real door — a swap here would be a mutation, never a bypass).
    """
    return _read_active_transcript


def _fill_from_reader(entry: dict, reader) -> None:
    """Populate ``entry``'s ``message_count`` and ``decision`` from ``reader``.

    ``reader`` is an opened public-door reader (production: read-only via
    ``open_persistence_reader``) or ``None`` (then the fields keep their
    defaults: count 0, empty decision). ``message_count`` counts the
    session's ACTIVE rows — the exact number ``project sessions`` shows — so
    digest and sessions reconcile by construction. The ``decision`` extract
    uses ONLY the whitelisted subset of those rows (see
    ``_is_message_whitelisted``).

    All reads go through the public ``messages.read_transcript`` (default
    ACTIVE view = ``active = 1`` only); no hand-rolled SQL, no
    ``hermes_state``. Fail-soft: any per-session error leaves the entry at
    its defaults rather than sinking the whole digest.
    """
    sid = entry.get("session_id")
    if reader is None or not sid:
        entry.setdefault("message_count", 0)
        entry.setdefault("decision", "")
        return
    try:
        messages = _read_transcript_fn()(reader, sid)  # default view = ACTIVE only
    except Exception:
        entry.setdefault("message_count", 0)
        entry.setdefault("decision", "")
        return
    entry["message_count"] = len(messages)
    whitelisted = [m for m in messages if _is_message_whitelisted(m)]
    entry["decision"] = _bounded_decision(whitelisted)


# --------------------------------------------------------------------------- #
# Archive file parsing (bounded; a malformed file cannot crash the digest)
# --------------------------------------------------------------------------- #

def _parse_session_header(path: Path) -> dict:
    """Parse ONE archive markdown file for the per-session HEADER metadata.

    Returns ``title``, ``session_id``, ``started``, ``ended`` (raw strings from
    the header; ``(unknown)``-style when absent). The body and message count are
    deliberately NOT read from this file — they come from ``state.db`` (see
    ``_fill_from_reader``) because the archive renderer re-inlines raw
    ``tool_calls`` JSON as text. Never raises on a malformed file — everything
    falls back to defaults so one bad file cannot sink the whole digest.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()

    title = ""
    for ln in lines:
        if ln.startswith("# "):
            title = ln[2:].strip()
            break

    meta: dict[str, str] = {}
    for ln in lines:
        if ln.strip() == "---":
            break
        for field, pat in _META_RE.items():
            m = pat.search(ln)
            if m:
                meta[field] = m.group(1).strip()
                break

    return {
        "title": title or path.stem,
        "session_id": meta.get("session_id", ""),
        "started": meta.get("started", ""),
        "ended": meta.get("ended", ""),
    }


def _is_message_whitelisted(msg: dict) -> bool:
    """The decision-whitelist: a ``messages`` row that may appear in a digest.

    ALL conditions must hold (orchestrator-settled, do not relax):
      * ``role in ('user','assistant')``            — excludes tool/system/session_meta
      * NOT (assistant with ``tool_calls`` set)     — excludes the JSON leak
      * content must NOT start with ``[CONTEXT COMPACTION`` — excludes the
        active compaction notice (no reliable column flag marks that row;
        ``compacted`` marks the SUPERSEDED rows, not the notice)
      * ``active = 1``                              — excludes inert/rewound rows
    """
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return False
    if role == "assistant" and msg.get("tool_calls"):
        return False
    content = msg.get("content") or ""
    if content.startswith("[CONTEXT COMPACTION"):
        return False
    if not msg.get("active", 1):  # belt-and-suspenders; get_messages already filters
        return False
    return True


def _bounded_decision(messages: list[dict]) -> str:
    """A short, bounded extract of the session's own human words.

    ``messages`` is the WHITELISTED, ordered (chronological) subset already
    filtered by ``_is_message_whitelisted``. Mirrors ``map_sessions.bounded_sample``:
    first ``SLICE_HEAD`` + last ``SLICE_TAIL`` user/assistant message bodies with
    the omitted middle marked, hard-capped at ``SLICE_MAX_CHARS``. Flattens each
    message to a one-liner.
    """
    words = [
        (m.get("role", ""), (m.get("content") or "").strip())
        for m in messages
        if (m.get("content") or "").strip()
    ]
    if not words:
        return ""

    def flat(role: str, text: str) -> str:
        body = text.replace("\n", " ").strip()[:800]
        return f"[{role}] {body}"

    rendered = [flat(r, t) for r, t in words]
    head_chunk = rendered[:SLICE_HEAD]
    tail_chunk = rendered[-SLICE_TAIL:] if len(rendered) > SLICE_HEAD + SLICE_TAIL else []
    middle = ["(… %d message(s) omitted …)" % (len(rendered) - SLICE_HEAD - SLICE_TAIL)] if tail_chunk else []
    sample = "\n".join(head_chunk + middle + tail_chunk)
    if len(sample) > SLICE_MAX_CHARS:
        sample = sample[:SLICE_MAX_CHARS]
        sample += "\n[… decision extract truncated: over %d chars]" % SLICE_MAX_CHARS
    return sample


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #

def list_session_files(archive_dir: Path) -> list[Path]:
    """The ``.md`` session files in ``archive_dir``, in deterministic order."""
    if not archive_dir.is_dir():
        return []
    return sorted(p for p in archive_dir.iterdir() if p.is_file() and p.suffix == ".md")


def _sort_entries(entries: list[dict]) -> list[dict]:
    """Newest-first (by started), session_id tiebreak — matches discovery."""
    def key(e: dict) -> tuple:
        started = e.get("started", "") or ""
        return (started, e.get("session_id", "") or "")
    return sorted(entries, key=key, reverse=True)


def build_digest(
    name: str,
    *,
    archive_dir: str | None = None,
    mapping_path: str | None = None,
    _runtime_error_fn=None,
    _session_db=None,
) -> dict:
    """Build a bounded digest of project ``name``'s archive history.

    Reads each session's HEADER metadata (title/session_id/started/ended) from
    the per-project archive markdown files (``<archive_dir>/<name>/``), and the
    session's `message_count` and `decision` from Hermes' `state.db`
    ``messages`` table via the PUBLIC storage door
    (``open_persistence_reader`` + ``messages.read_transcript``, ACTIVE view)
    — the same rows ``project sessions`` shows — so digest and sessions
    reconcile. ``mapping_path`` is the optional canonical binding store.
    Returns a dict::

        {
          "project": name,
          "archive_dir": "<resolved absolute path>",
          "sessions": [ <entry>, ... ],   # newest first
          "total_messages": <int>,
          "runtime_error": <str | None>,  # set when the session store cannot
                                         # be imported/opened/read (never
                                         # rendered as "no history")
        }

    Each ``entry`` is ``{title, session_id, message_count, started, ended,
    decision, resume}`` where ``resume`` is the ``hermes -p default --resume
    <id>`` line and ``message_count``/``decision`` come from ``state.db`` (the
    count of ACTIVE rows — identical to ``project sessions``). The digest NEVER
    merges or mutates sessions — it only reads. ``archive_dir``/``mapping_path``
    default to the real paths and are injectable for tests; ``_runtime_error_fn``
    injects the env-fault probe and ``_session_db`` injects the store-reader
    provider (see ``_resolve_session_reader``) so tests control both
    deterministically.
    """
    root = _resolve(archive_dir, DEFAULT_ARCHIVE_DIR)
    proj_dir = root / name

    rt = None
    if _runtime_error_fn is None:
        rt = _door_import_fault()
    else:
        rt = _runtime_error_fn()

    files = list_session_files(proj_dir)
    entries = [_parse_session_header(p) for p in files]

    # Open the DEFAULT profile's store read-only through the public door ONCE
    # and fill message_count + decision from its transcripts. An open failure
    # is a failed LOOK, not a data fact: it lands in runtime_error (the
    # digest's reader door cannot tell an absent store from an unopenable
    # one), so message_count=0 can never silently render as "no history".
    reader = None
    if rt is None:
        try:
            reader = _resolve_session_reader(_session_db)("default")
        except Exception as exc:
            rt = (f"cannot read the session store: {type(exc).__name__}: {exc}")
    try:
        for e in entries:
            _fill_from_reader(e, reader)
    finally:
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass

    # Resume line: archived (Telegram) sessions live on the DEFAULT profile.
    for e in entries:
        sid = e["session_id"]
        if sid:
            e["resume"] = f"hermes -p {DIGEST_PROFILE} --resume {sid}"
        else:
            e["resume"] = ""

    entries = _sort_entries(entries)
    total_messages = sum(e["message_count"] for e in entries)

    return {
        "project": name,
        "archive_dir": str(proj_dir.resolve()),
        "sessions": entries,
        "total_messages": total_messages,
        "runtime_error": rt,
    }


# --------------------------------------------------------------------------- #
# Human-readable text output (bounded)
# --------------------------------------------------------------------------- #

def _trim(value: str, limit: int = 80) -> str:
    v = (value or "").strip()
    return v if len(v) <= limit else v[: limit - 1] + "…"


def format_digest(digest: dict) -> str:
    """Render a digest as bounded, human-readable text (never a raw transcript).

    The whole text is capped at ``DIGEST_MAX_CHARS`` as a hard guarantee; the
    per-thread ``decision`` extracts are already individually bounded.
    """
    name = digest["project"]
    lines: list[str] = []
    lines.append(f"# project {name} — digest")
    lines.append(f"archive: {digest['archive_dir']}")

    if digest.get("runtime_error"):
        lines.append("")
        lines.append("cannot read session history: " + digest["runtime_error"])
        lines.append("  - retry under the Hermes venv, e.g.")
        lines.append("    ~/.hermes/hermes-agent/venv/bin/hscc project digest " + name)
        return "\n".join(lines)

    entries = digest.get("sessions", [])
    total_msgs = digest.get("total_messages", 0)
    if not entries:
        lines.append("")
        lines.append(f"no archived history for {name!r} (nothing under the "
                     "archive directory).")
        lines.append("  - `hscc project archive` exports Telegram history here; "
                     "`hscc project link <name> <session-id>` can add sessions.")
        return "\n".join(lines)

    lines.append("")
    lines.append(f"{len(entries)} session(s), {total_msgs} message(s) total.")
    lines.append("")

    for e in entries:
        date_range = f"{_trim(e['started']) or '(unknown)'} .. {_trim(e['ended']) or '(open/unknown)'}"
        lines.append(f"## {e['title']}")
        lines.append(f"session: {e['session_id']}")
        lines.append(f"dates: {date_range}")
        lines.append(f"messages: {e['message_count']}")
        if e["decision"]:
            lines.append("decided / outcome:")
            for dl in e["decision"].splitlines():
                lines.append("  " + dl)
        else:
            lines.append("decided / outcome: _(no user/assistant messages in this session)_")
        if e.get("resume"):
            lines.append("resume: " + e["resume"])
        lines.append("")

    text = "\n".join(lines)
    if len(text) > DIGEST_MAX_CHARS:
        text = text[:DIGEST_MAX_CHARS]
        text += "\n[… digest truncated: over %d chars]" % DIGEST_MAX_CHARS
    return text
