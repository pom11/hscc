"""Local curation tools for the Memori BYODB store.

The recall/feedback tools read memory; these CURE it — browse, delete, rewrite
and merge the facts in the local SQLite DB. They mirror the one existing
write-side tool, ``backfill_embeddings``: a thin ``sqlite3`` layer over the
SDK's own table layout (``memori_entity_fact`` / ``memori_entity``), with the
embedding function injected as an argument so nothing here needs the memori
SDK (or a live DB) at import or test time.

SAFETY CONTRACT. Every mutating path (``forget_facts`` apply, ``edit_fact``,
``compact_facts`` apply) snapshots the DB to a timestamped sibling
(``<db>.bak-YYYYmmddTHHMMSS``) through sqlite3's ONLINE BACKUP API
(``Connection.backup`` — not a raw file copy, so no -wal pre-checkpoint is
needed and a concurrent reader/writer cannot tear the snapshot), then runs
``PRAGMA integrity_check`` ON THE BACKUP and proceeds only if it reports
``'ok'``. A missing, un-readable or integrity-damaged backup is removed and
aborts the mutation with the live DB untouched — fail-closed: nothing is
ever written against an unverified backup. ``list_facts`` and every dry-run
are pure reads — no backup, no write.

The mutating functions default to ``apply=False`` (dry-run): they report what
WOULD change and write nothing. Deletion/rewrite only happens on an explicit
``apply=True``.
"""

from __future__ import annotations

import datetime as dt
import math
import re
import sqlite3
import struct
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

# Recall reads embeddings written as little-endian float32 (the SDK's
# memori.embeddings.format_embedding_for_db → struct.pack("<Nf", *vec));
# backfill_embeddings.pack is the same encoder. We reuse that format here so a
# fact we re-embed stays readable by memori.recall.
DEFAULT_MODEL = "all-MiniLM-L6-v2"
DEFAULT_SIMILARITY_THRESHOLD = 0.92
SNIPPET_CHARS = 120
MAX_PAGE = 200
# Upper bound on how many facts ONE compact_facts run WINDOW pairwise-scans.
# The grouping is pure-Python O(n^2) cosine (deliberately — NO faiss or any
# other vector-index dependency rides in for it), so an unbounded sweep over
# a growing store is a quadratic cliff. This is a PER-WINDOW bound, not a
# whole-store veto: a store larger than the cap is swept in `after_id`-
# paginated windows (1057-F4 — a 2000-store veto against a 47k-fact store
# made the documented compaction path permanently unrunnable).
MAX_PAIRWISE_FACTS = 2000


def _embed_default(texts: list[str], model: str) -> list[list[float]]:
    """The write-side embed path, imported lazily so tests never load fastembed."""
    from memori.embeddings import embed_texts

    return embed_texts(texts, model=model)


@contextmanager
def _connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    # `with sqlite3.connect(...)` commits/rolls back but never CLOSES the
    # connection (sqlite3's CMDB does not close). This one closes in every
    # exit path, commits on the happy path (every mutation here is followed
    # by an explicit commit anyway — the outer commit is then a no-op).
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    # ON DELETE CASCADE on memori_entity_fact_mention only fires when this is on;
    # without it a forget leaves orphan mentions behind.
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def pack(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack(blob: bytes | None) -> list[float] | None:
    if not blob:
        return None
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def _now_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S")


def _write_backup(src: sqlite3.Connection, dst: sqlite3.Connection) -> None:
    """Snapshot ``src`` into the ``dst`` connection via sqlite3's online
    BACKUP API. One call on purpose: a raw file copy needs a -wal
    pre-checkpoint and tears under a concurrent writer; the backup API is a
    consistent snapshot transaction and needs neither. Kept as its own
    seam so tests can spy/fake the ``backup()`` call itself."""
    src.backup(dst)


def _backup_is_intact(backup: Path) -> str:
    """Run PRAGMA integrity_check over the backup FILE; return its verdict.

    Returns ``'ok'`` only for a healthy database; anything else (a
    complaint, or an unreadable file raising sqlite3.Error) is a failed
    verdict the caller must treat as unusable."""
    try:
        conn = sqlite3.connect(str(backup), timeout=30)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return f"unreadable: {exc}"
    return str(row[0]) if row else "<integrity_check returned no row>"


MAX_BACKUP_SIBLINGS = 10
# The two names our own code writes. A snapshot a person named by hand
# ("…-prejunk", "pre-upgrade-…") never matches and is never pruned.
_AUTO_BACKUP_RE = re.compile(r"\.bak-\d{8}(?:T\d{6}(?:\.?\d{6})?|-\d{6})$")


def _prune_backups(db: Path, keep: int = MAX_BACKUP_SIBLINGS) -> list[str]:
    """Retention for the timestamped siblings F3 measured unbounded: 6
    ``.bak-*`` copies ≈146 MB beside a 125 MB live DB, +1 full copy per
    mutating call, nothing ever pruning.

    Keeps the NEWEST ``keep`` siblings, deletes the rest. The two naming
    formats that exist (``.bak-YYYYmmddTHHMMSS[.ffffff]`` from
    ``_make_backup``, ``.bak-YYYYmmdd-HHMMSS`` from the old backfill CLI)
    both sort lexicographically == chronologically, so one sort covers
    them. Only siblings of THIS db are ever touched; a deletion error
    propagates — silent retention failure is how the pile grew. Returns
    the removed names for the caller's report."""
    siblings = sorted(
        (p for p in db.parent.glob(f"{db.name}.bak-*")
         if _AUTO_BACKUP_RE.fullmatch(p.name[len(db.name):])),
        reverse=True)
    removed: list[str] = []
    for old in siblings[keep:]:
        old.unlink()
        removed.append(old.name)
    return removed


def _make_backup(db_path: str | Path) -> Path:
    """Snapshot the DB to a timestamped sibling and VERIFY the snapshot.

    Uses the online ``backup()`` API into a fresh sibling file, then gates
    on ``PRAGMA integrity_check`` of that BACKUP — a raw byte compare would
    both miss real damage and reject valid snapshots (the backup API may
    legitimately rewrite pages). Raises before any mutation if the backup
    can't be made or doesn't verify, and removes the untrusted file — the
    caller must never write past a failed backup.
    """
    db = Path(db_path)
    if not db.is_file():
        raise FileNotFoundError(f"no memori DB at {db}")

    backup = db.with_name(f"{db.name}.bak-{_now_stamp()}")
    if backup.exists():
        # Two mutations inside one wall-clock second: a second-granularity
        # name would silently OVERWRITE the first backup. Microseconds only
        # appear when the plain name is already taken, so the common shape
        # stays exactly <db>.bak-YYYYmmddTHHMMSS.
        backup = db.with_name(
            f"{db.name}.bak-{dt.datetime.now().strftime('%Y%m%dT%H%M%S.%f')}"
        )

    src = sqlite3.connect(str(db), timeout=30)
    try:
        dst = sqlite3.connect(str(backup), timeout=30)
        try:
            _write_backup(src, dst)
        finally:
            dst.close()
    except BaseException:
        # A failed backup() can still leave a torn destination file.
        backup.unlink(missing_ok=True)
        raise
    finally:
        src.close()

    verdict = _backup_is_intact(backup)
    if verdict != "ok":
        # Do not leave a half-trusted artifact lying next to the live DB.
        backup.unlink(missing_ok=True)
        raise RuntimeError(
            f"backup verification failed: integrity_check reported {verdict!r}"
        )
    # Retention runs only AFTER a verified new snapshot exists — a failed
    # backup never deletes history — and the fresh one is by construction
    # newest, so it can never be a prune victim.
    _prune_backups(db)
    return backup


def _delete_fact(conn: sqlite3.Connection, fact_ids: list[int]) -> None:
    """Delete facts, clearing their mentions first (explicitly, so it holds
    whether or not the connection's foreign_keys pragma is on)."""
    placeholders = ",".join("?" * len(fact_ids))
    conn.execute(
        f"DELETE FROM memori_entity_fact_mention WHERE fact_id IN ({placeholders})",
        fact_ids,
    )
    conn.execute(
        f"DELETE FROM memori_entity_fact WHERE id IN ({placeholders})",
        fact_ids,
    )


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ LIST ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def list_facts(
    db_path: str | Path,
    *,
    fact_id: int | None = None,
    date_start: str | None = None,
    date_end: str | None = None,
    entity: str | None = None,
    contains: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Browse facts as compact rows, newest first. Read-only.

    Filters: exact ``fact_id``, a ``date_start``/``date_end`` day range
    (inclusive, compared on the date part so a plain ISO date bounds a whole
    day), ``entity`` (external id), and ``contains`` (case-insensitive
    substring of content). ``limit``/``offset`` page; ``total`` counts all
    matches so the caller knows how many pages exist.
    """
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))

    where: list[str] = []
    params: list[Any] = []
    if fact_id is not None:
        where.append("f.id = ?")
        params.append(int(fact_id))
    if date_start:
        where.append("substr(f.date_created, 1, 10) >= substr(?, 1, 10)")
        params.append(date_start)
    if date_end:
        where.append("substr(f.date_created, 1, 10) <= substr(?, 1, 10)")
        params.append(date_end)
    if entity:
        where.append("e.external_id = ?")
        params.append(entity)
    if contains:
        where.append("f.content LIKE ? ESCAPE '\\'")
        params.append("%" + _like_escape(contains) + "%")

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    # Joined to memori_entity so an entity filter and an entity label both come
    # from the same source of truth (external_id), not from a duplicated column.
    from_sql = "FROM memori_entity_fact f LEFT JOIN memori_entity e ON e.id = f.entity_id"

    with _connect(db_path) as conn:
        total = conn.execute(
            f"SELECT count(*) {from_sql}{where_sql}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT f.id, f.date_created, e.external_id, f.content "
            f"{from_sql}{where_sql} "
            "ORDER BY f.date_created DESC, f.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

    items = [
        {
            "id": r["id"],
            "date": r["date_created"],
            "entity": r["external_id"],
            "snippet": (r["content"] or "")[:SNIPPET_CHARS],
        }
        for r in rows
    ]
    return {"total": total, "count": len(items), "offset": offset, "items": items}


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ FORGET ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def forget_facts(
    db_path: str | Path,
    *,
    ids: list[int] | None = None,
    older_than: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Delete facts by explicit ``ids`` OR by an ``older_than`` day cutoff.

    DRY-RUN BY DEFAULT: returns the matching ids and a count, deletes nothing.
    With ``apply=True`` it first takes a verified timestamped backup, then
    deletes exactly those rows (and their mentions). At least one selector is
    required — there is no "delete everything" path.
    """
    if not ids and not older_than:
        return {"error": "provide ids or older_than (refusing to match everything)"}

    where: list[str] = []
    params: list[Any] = []
    if ids:
        placeholders = ",".join("?" * len(ids))
        where.append(f"f.id IN ({placeholders})")
        params.extend(int(i) for i in ids)
    if older_than:
        where.append("substr(f.date_created, 1, 10) < substr(?, 1, 10)")
        params.append(older_than)
    where_sql = " WHERE " + " AND ".join(where)

    with _connect(db_path) as conn:
        matched = [
            row["id"]
            for row in conn.execute(
                f"SELECT f.id FROM memori_entity_fact f{where_sql} "
                "ORDER BY f.date_created DESC, f.id DESC",
                params,
            ).fetchall()
        ]

        report: dict[str, Any] = {"matched": len(matched), "ids": matched, "apply": bool(apply)}
        if not apply or not matched:
            return report

        backup = _make_backup(db_path)  # no write happens before this returns
        report["backup"] = str(backup)
        _delete_fact(conn, matched)
        conn.commit()
        report["deleted"] = len(matched)
    return report


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ EDIT ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def edit_fact(
    db_path: str | Path,
    *,
    fact_id: int,
    content: str,
    date: str | None = None,
    embed: Callable[[list[str], str], list[list[float]]] | None = None,
    model: str = DEFAULT_MODEL,
) -> dict[str, Any]:
    """Rewrite one fact's text and re-embed it. Mutating (always applies).

    Keeps the fact's id/date/counts untouched unless ``date`` is given (which
    rewrites ``date_created``). The new text is re-embedded through the same
    write-side embed path the capture flow uses, so ``memori.recall`` still
    returns it. A verified timestamped backup precedes the write.
    """
    embed = embed or _embed_default
    if not content or not content.strip():
        return {"error": "content is required"}

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, content FROM memori_entity_fact WHERE id = ?", (int(fact_id),)
        ).fetchone()
        if row is None:
            return {"error": f"no fact with id {fact_id}"}

        backup = _make_backup(db_path)  # verified copy before any write
        report: dict[str, Any] = {"id": int(fact_id), "backup": str(backup)}

        vectors = embed([content], model)
        if not vectors or not vectors[0]:
            raise RuntimeError(f"embedding returned no vector for fact {fact_id}")
        blob = pack(vectors[0])

        conn.execute(
            "UPDATE memori_entity_fact "
            "SET content = ?, content_embedding = ?, date_updated = datetime('now')"
            + (", date_created = ?" if date else "")
            + " WHERE id = ?",
            [content, blob, *([date] if date else []), int(fact_id)],
        )
        conn.commit()
        report["re_embedded"] = True
    return report


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ COMPACT ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return -1.0
    return dot / (na * nb)


def _group_near_dupes(
    facts: list[sqlite3.Row], threshold: float
) -> tuple[list[list[int]], int]:
    """Union-find groups of same-entity facts whose embeddings are
    >= ``threshold`` cosine similarity apart. Returns (groups, skipped) where
    each group is a list of fact ids (>= 2 members) and ``skipped`` counts
    facts with no usable embedding."""
    vectors: dict[int, list[float]] = {}
    skipped = 0
    for row in facts:
        vec = unpack(row["content_embedding"])
        if vec is None:
            skipped += 1
        else:
            vectors[row["id"]] = vec

    ids = list(vectors)
    parent = {i: i for i in ids}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    ent_of = {row["id"]: row["entity_id"] for row in facts}
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            if ent_of.get(a) != ent_of.get(b):
                continue  # never merge across entities
            if _cosine(vectors[a], vectors[b]) >= threshold:
                union(a, b)

    buckets: dict[int, list[int]] = {}
    for i in ids:
        buckets.setdefault(find(i), []).append(i)
    groups = [sorted(g) for g in buckets.values() if len(g) >= 2]
    return groups, skipped


def compact_facts(
    db_path: str | Path,
    *,
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    entity: str | None = None,
    apply: bool = False,
    keep: str = "newest",
    max_facts: int = MAX_PAIRWISE_FACTS,
    after_id: int | None = None,
) -> dict[str, Any]:
    """Find near-duplicate facts by embedding similarity; optionally merge them.

    Dry-run (default) LISTS the merge plan: each group of near-dupes and which
    member is kept. ``apply=True`` keeps one survivor per group (NEWEST by
    ``date_created`` unless ``keep='oldest'``) and drops the rest, behind a
    verified timestamped backup. Facts are only ever merged within one entity.

    WINDOWED SWEEP (1057-F4). ``max_facts`` (default ``MAX_PAIRWISE_FACTS`` =
    2000) bounds how many facts ONE run materialises and pairwise-scans —
    deliberately, no faiss dependency. It is a per-window bound, NOT a
    whole-store veto: when more facts match, the run takes the FIRST
    ``max_facts`` of them in id order (after ``after_id``, when given), does
    its work on that window, and reports ``has_more=True`` with
    ``next_cursor`` so the caller can page forward until a window reports
    ``has_more=False``. The old whole-store refusal was the 1057-F4 defect:
    the fleet's single real entity holds 47k+ facts, so a 2000-store veto
    made the documented compaction path permanently unrunnable.
    KNOWN LIMIT of windowing, pinned by
    ``tests/test_memori_curation.py::test_compact_window_boundary_pair_is_a_named_limit``:
    facts on opposite sides of a window boundary are never compared in the
    same pass — a full store-wide pass at one window is still correct for
    stores that fit one window, and id-ordered windows keep the usual
    same-session duplicate clusters together.
    """
    if keep not in ("newest", "oldest"):
        return {"error": "keep must be 'newest' or 'oldest'"}
    threshold = float(threshold)
    max_facts = max(1, int(max_facts))
    after_id = None if after_id is None else int(after_id)

    with _connect(db_path) as conn:
        conds: list[str] = []
        params: list[Any] = []
        if entity:
            conds.append("e.external_id = ?")
            params.append(entity)
        if after_id is not None:
            conds.append("f.id > ?")
            params.append(after_id)
        where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""
        # Fetch the window + ONE row: the extra row answers has_more without
        # ever materialising past the cap, let alone scanning it pairwise.
        rows = conn.execute(
            "SELECT f.id, f.entity_id, f.content, f.content_embedding, f.date_created "
            "FROM memori_entity_fact f "
            "LEFT JOIN memori_entity e ON e.id = f.entity_id" + where_sql +
            " ORDER BY f.id LIMIT ?",
            params + [max_facts + 1],
        ).fetchall()
        has_more = len(rows) > max_facts
        if has_more:
            rows = rows[:max_facts]

        date_of = {row["id"]: row["date_created"] for row in rows}
        groups, skipped = _group_near_dupes(rows, threshold)

        plan = []
        drop: list[int] = []
        for group in groups:
            # Newest (or oldest) wins; ties broken on id so the choice is stable.
            order = sorted(group, key=lambda i: (date_of.get(i) or "", i))
            survivor = order[-1] if keep == "newest" else order[0]
            dropped = [i for i in group if i != survivor]
            drop.extend(dropped)
            plan.append({"keep": survivor, "drop": dropped,
                         "members": group})

        report: dict[str, Any] = {
            "threshold": threshold,
            "scanned": len(rows),
            "has_more": has_more,
            "next_cursor": rows[-1]["id"] if has_more else None,
            "groups": len(plan),
            "droppable": len(drop),
            "skipped_no_embedding": skipped,
            "plan": plan,
            "apply": bool(apply),
        }
        if not apply or not drop:
            return report

        backup = _make_backup(db_path)  # verified copy before any write
        report["backup"] = str(backup)
        _delete_fact(conn, drop)
        conn.commit()
        report["dropped"] = len(drop)
        report["kept_groups"] = len(plan)
    return report
