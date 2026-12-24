"""Curation tools (list/forget/edit/compact) — t_774ede6e.

Hermetic like test_backfill_embeddings: a scratch SQLite DB carrying the
SDK's table names, seeded with synthetic facts and driven by a fake
embedder. The memori SDK and the operator's live DB are never touched —
every path here is a tmp_path file.

The safety contract is the point, so the tests check it three ways: the
dry-run paths write nothing, every mutating apply leaves a timestamped
sibling backup made through sqlite3's online backup() API (a full readable
snapshot of the pre-apply rows, integrity-checked), and a backup that
would NOT verify aborts the mutation with the DB untouched. The compact
pairwise scan is pure Python with a 2000-fact cap — guarded against
ever gaining a faiss dependency.
"""

from __future__ import annotations

import ast
import datetime as dtm
import inspect
import json
import shutil
import sqlite3
import struct
from pathlib import Path

import pytest

from memori_byodb import curation as cur

DIM = 4


def _pack(vec):
    return struct.pack(f"<{len(vec)}f", *vec)


def _e0():
    return [1.0, 0.0, 0.0, 0.0]


def _near(scale, sign=1.0):
    """Unit vector at cosine `scale` from e0 (in the e0/e1 plane)."""
    cross = (1.0 - scale * scale) ** 0.5
    return [scale, sign * cross, 0.0, 0.0]


def _db(tmp_path):
    """A temp DB with the SDK's table names (subset the tools touch)."""
    db = tmp_path / "memori_byodb.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE memori_entity(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uuid TEXT NOT NULL,
            external_id TEXT NOT NULL UNIQUE,
            date_created TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE memori_entity_fact(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uuid TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            content_embedding BLOB NOT NULL,
            num_times INTEGER NOT NULL DEFAULT 1,
            date_last_time TEXT NOT NULL,
            uniq TEXT NOT NULL,
            date_created TEXT NOT NULL DEFAULT (datetime('now')),
            date_updated TEXT DEFAULT NULL
        );
        CREATE TABLE memori_entity_fact_mention(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uuid TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            fact_id INTEGER NOT NULL,
            conversation_id INTEGER NOT NULL
        );
        """
    )
    conn.execute("INSERT INTO memori_entity(id, uuid, external_id) VALUES (1, 'u-e1', 'alice')")
    conn.execute("INSERT INTO memori_entity(id, uuid, external_id) VALUES (2, 'u-e2', 'bob')")
    conn.commit()
    conn.close()
    return db


def _add_fact(db, fact_id, entity_id, content, vec, date_created):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO memori_entity_fact(id, uuid, entity_id, content, content_embedding, "
        "num_times, date_last_time, uniq, date_created) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (fact_id, f"u-f{fact_id}", entity_id, content,
         _pack(vec) if vec is not None else b"", date_created, f"uniq{fact_id}", date_created),
    )
    conn.commit()
    conn.close()


def _add_mention(db, fact_id):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO memori_entity_fact_mention(uuid, entity_id, fact_id, conversation_id) "
        "VALUES (?, 1, ?, 9)",
        (f"u-m{fact_id}", fact_id),
    )
    conn.commit()
    conn.close()


def _rows(db, sql):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _seed(tmp_path):
    """Two entities, four dated facts. Returns (db, {id: date})."""
    db = _db(tmp_path)
    dates = {
        1: "2026-01-05 09:00:00",
        2: "2026-02-10 09:00:00",
        3: "2026-03-15 09:00:00",
        4: "2026-03-20 09:00:00",
    }
    _add_fact(db, 1, 1, "user likes paper towels", _e0(), dates[1])
    _add_fact(db, 2, 1, "user switched to cloth napkins", _near(0.98), dates[2])
    _add_fact(db, 3, 2, "bob deploys via merge queue", [0, 0, 1, 0.0], dates[3])
    _add_fact(db, 4, 2, "bob prefers terse reports", [0, 1, 0, 0.0], dates[4])
    return db, dates


def _backups(db):
    return sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))


def _fact_ids(db_path):
    return [r[0] for r in _rows(db_path, "SELECT id FROM memori_entity_fact ORDER BY id")]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ LIST ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def test_list_default_is_newest_first_with_compact_rows(tmp_path):
    db, dates = _seed(tmp_path)
    out = cur.list_facts(db)
    assert out["total"] == 4 and out["count"] == 4
    assert [i["id"] for i in out["items"]] == [4, 3, 2, 1]
    row = out["items"][0]
    assert row["entity"] == "bob" and row["date"] == dates[4]
    assert row["snippet"] == "bob prefers terse reports"


def test_list_filters_by_id_entity_contains_and_date_range(tmp_path):
    db, _ = _seed(tmp_path)
    assert [i["id"] for i in cur.list_facts(db, fact_id=2)["items"]] == [2]
    assert [i["id"] for i in cur.list_facts(db, entity="alice")["items"]] == [2, 1]
    assert [i["id"] for i in cur.list_facts(db, contains="paper")["items"]] == [1]
    # LIKE metacharacters in the needle are literals, not wildcards.
    assert cur.list_facts(db, contains="%")["total"] == 0
    mid = cur.list_facts(db, date_start="2026-01-15", date_end="2026-02-28")
    assert [i["id"] for i in mid["items"]] == [2]  # a plain date bounds the whole day
    assert [i["id"] for i in cur.list_facts(db, date_start="2026-03-01")["items"]] == [4, 3]


def test_list_pages_with_stable_order_and_reports_total(tmp_path):
    db, _ = _seed(tmp_path)
    page1 = cur.list_facts(db, limit=2, offset=0)
    page2 = cur.list_facts(db, limit=2, offset=2)
    page3 = cur.list_facts(db, limit=2, offset=4)
    assert [i["id"] for i in page1["items"]] == [4, 3]
    assert [i["id"] for i in page2["items"]] == [2, 1]
    assert page3["items"] == []
    # total is the filter-matched count, independent of the page window.
    assert (page1["total"], page2["total"]) == (4, 4)
    assert page2["offset"] == 2


def test_list_snippets_are_truncated(tmp_path):
    db = _db(tmp_path)
    _add_fact(db, 9, 1, "x" * 500, _e0(), "2026-01-01 00:00:00")
    assert len(cur.list_facts(db, fact_id=9)["items"][0]["snippet"]) == cur.SNIPPET_CHARS


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ FORGET ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def test_forget_requires_a_selector_and_writes_nothing(tmp_path):
    db, _ = _seed(tmp_path)
    pre = db.read_bytes()
    out = cur.forget_facts(db, apply=True)  # apply, but NO ids and no filter
    assert "error" in out
    assert db.read_bytes() == pre
    assert _backups(db) == []


def test_forget_dry_run_lists_and_deletes_nothing(tmp_path):
    db, _ = _seed(tmp_path)
    pre = db.read_bytes()
    out = cur.forget_facts(db, ids=[2, 3])
    assert out["apply"] is False and out["matched"] == 2
    assert out["ids"] == [3, 2]  # newest-first, matching list order
    assert "deleted" not in out and "backup" not in out
    assert db.read_bytes() == pre
    assert _backups(db) == []


def test_forget_apply_deletes_exactly_the_named_ids_after_backup(tmp_path):
    db, _ = _seed(tmp_path)
    _add_mention(db, 2)

    out = cur.forget_facts(db, ids=[2], apply=True)
    assert out["deleted"] == 1

    assert [r[0] for r in _rows(db, "SELECT id FROM memori_entity_fact ORDER BY id")] == [1, 3, 4]
    assert _rows(db, "SELECT * FROM memori_entity_fact_mention") == []

    backups = _backups(db)
    assert len(backups) == 1
    # The backup is a complete, readable snapshot of the PRE-delete state
    # (all four facts), not just a file that happens to exist.
    assert _fact_ids(db.parent / backups[0]) == [1, 2, 3, 4]
    assert out["backup"] == str(db.parent / backups[0])


def test_forget_older_than_filter(tmp_path):
    db, _ = _seed(tmp_path)
    dry = cur.forget_facts(db, older_than="2026-02-01")
    assert dry["ids"] == [1]  # strictly older; the 2026-02-10 fact stays
    assert [r[0] for r in _rows(db, "SELECT id FROM memori_entity_fact ORDER BY id")] == [1, 2, 3, 4]

    out = cur.forget_facts(db, older_than="2026-02-01", apply=True)
    assert out["deleted"] == 1
    assert [r[0] for r in _rows(db, "SELECT id FROM memori_entity_fact ORDER BY id")] == [2, 3, 4]


def test_forget_unknown_ids_delete_nothing_and_take_no_backup(tmp_path):
    db, _ = _seed(tmp_path)
    out = cur.forget_facts(db, ids=[999], apply=True)
    assert out["matched"] == 0 and "deleted" not in out and "backup" not in out
    assert _backups(db) == []


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ EDIT ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def test_edit_rewrites_text_and_re_embeds_behind_backup(tmp_path):
    db, dates = _seed(tmp_path)
    calls = []

    def fake_embed(texts, model):
        calls.append((texts, model))
        return [[9.0, 0.0, 0.0, 0.0] for _ in texts]

    out = cur.edit_fact(db, fact_id=2, content="user prefers cloth over paper",
                        embed=fake_embed, model="embed-model")

    # The write-side embed path was used exactly once, for the new text.
    assert calls == [(["user prefers cloth over paper"], "embed-model")]
    assert out["re_embedded"] is True

    row = _rows(db, "SELECT content, content_embedding, date_created, num_times "
                    "FROM memori_entity_fact WHERE id = 2")[0]
    assert row[0] == "user prefers cloth over paper"
    assert row[1] == _pack([9.0, 0.0, 0.0, 0.0])
    # Metadata the caller did not supply is kept.
    assert row[2] == dates[2] and row[3] == 1

    backups = _backups(db)
    assert len(backups) == 1
    # The backup holds the PRE-edit row: readable, with the old text.
    b_row = _rows(db.parent / backups[0],
                  "SELECT content FROM memori_entity_fact WHERE id = 2")[0]
    assert b_row[0] == "user switched to cloth napkins"


def test_edit_date_override_replaces_date_created(tmp_path):
    db, _ = _seed(tmp_path)

    def fake_embed(texts, model):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    cur.edit_fact(db, fact_id=1, content="new text", date="2025-12-01 00:00:00",
                  embed=fake_embed)
    row = _rows(db, "SELECT date_created FROM memori_entity_fact WHERE id = 1")[0]
    assert row[0] == "2025-12-01 00:00:00"


def test_edit_unknown_id_or_empty_content_write_nothing(tmp_path):
    db, _ = _seed(tmp_path)
    pre = db.read_bytes()

    def never_embed(texts, model):  # pragma: no cover
        raise AssertionError("embed must not run for a no-op edit")

    assert "error" in cur.edit_fact(db, fact_id=999, content="x", embed=never_embed)
    assert "error" in cur.edit_fact(db, fact_id=1, content="   ", embed=never_embed)
    assert db.read_bytes() == pre
    assert _backups(db) == []


def test_corrupt_backup_aborts_the_mutation_with_db_untouched(tmp_path, monkeypatch):
    """The safety contract is a precondition, not a best-effort: a backup
    whose PRAGMA integrity_check does not report 'ok' must abort BEFORE any
    content is written and leave no untrusted backup behind (fail-closed)."""
    db, _ = _seed(tmp_path)
    pre = db.read_bytes()

    def corrupt_write(src_conn, dst_conn):
        # Stands in for backup(): produces a destination FILE that is not a
        # database at all — exactly the damage the integrity gate must catch.
        path = Path(dst_conn.execute("PRAGMA database_list").fetchone()[2])
        dst_conn.close()
        path.write_bytes(b"definitely not a sqlite database" * 64)

    monkeypatch.setattr(cur, "_write_backup", corrupt_write)

    def never_embed(texts, model):  # pragma: no cover
        raise AssertionError("write-side embed must not run after a failed backup")

    with pytest.raises(RuntimeError,
                       match="backup verification failed.*integrity_check"):
        cur.edit_fact(db, fact_id=1, content="should never land",
                      embed=never_embed)

    assert db.read_bytes() == pre
    assert _backups(db) == []  # the untrusted backup was removed, not trusted


# ━━━━━━━━━━━━━━━━━ BACKUP MECHANICS + SCAN CAP (review of #934) ━━━━━━━━━━━━

def _top_level_imports(path):
    """Root package names imported by the module at `path` (AST, no exec)."""
    tree = ast.parse(path.read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            roots.add(node.module.split(".")[0])
    return roots


def _curation_file():
    # getsourcefile can return None for exotic loaders; a test module is a
    # plain file, so the `or` arm never runs — it just keeps Path() honest.
    return Path(inspect.getsourcefile(cur) or cur.__file__)


def test_backup_goes_through_the_sqlite_backup_api_not_a_file_copy(tmp_path, monkeypatch):
    """Review item 2: snapshots are made by Connection.backup(), never by a
    raw copy. Asserted three ways: the seam calls .backup() on the SOURCE
    connection (fake connections make that call the only observable); a real
    mutating apply runs with every shutil copy entry-point rigged to fail;
    and curation.py imports no shutil at all."""

    class _SpyConn:
        def __init__(self):
            self.backuped_to = None

        def backup(self, target, **kw):
            self.backuped_to = target

        def close(self):
            pass

    src, dst = _SpyConn(), _SpyConn()
    cur._write_backup(src, dst)
    assert src.backuped_to is dst  # the API call IS the mechanism

    def no_copy(*a, **k):
        raise AssertionError("raw file copy attempted; backups go via backup()")

    for name in ("copyfile", "copy", "copy2", "copytree", "move"):
        monkeypatch.setattr(shutil, name, no_copy)

    db, _ = _seed(tmp_path)
    out = cur.forget_facts(db, ids=[1], apply=True)  # trips the rig if it copies
    assert out["deleted"] == 1 and out["backup"]
    assert _fact_ids(Path(out["backup"])) == [1, 2, 3, 4]  # readable snapshot

    assert "shutil" not in _top_level_imports(_curation_file())


def test_compact_refuses_over_cap_and_never_imports_faiss(tmp_path):
    """Review item 1: the near-dupe grouping stays pure Python — NO faiss
    import or dependency line anywhere in the package — and compact refuses
    past the documented cap instead of scanning unbounded."""
    pkg = _curation_file().parent
    for py in sorted(pkg.glob("*.py")):
        assert "faiss" not in _top_level_imports(py), f"faiss import in {py.name}"
    assert "faiss" not in (pkg / "plugin.yaml").read_text()  # no dep line either
    assert "faiss" not in __import__("sys").modules

    assert cur.MAX_PAIRWISE_FACTS == 2000

    db = _seed_dupes(tmp_path)  # 5 facts
    pre = db.read_bytes()

    over = cur.compact_facts(db, threshold=0.92, max_facts=4)
    assert over["over_cap"] is True
    assert over["facts"] == 5 and over["max_facts"] == 4
    assert "error" in over and "over cap" in over["error"]
    assert "plan" not in over and "groups" not in over  # refused, not scanned
    assert db.read_bytes() == pre and _backups(db) == []

    # apply=True past the cap still refuses: no backup, nothing dropped.
    over_apply = cur.compact_facts(db, threshold=0.92, max_facts=4, apply=True)
    assert over_apply["over_cap"] is True and "backup" not in over_apply
    assert _fact_ids(db) == [1, 2, 3, 4, 5]
    assert _backups(db) == []

    # Exactly at the cap the scan runs normally.
    ok = cur.compact_facts(db, threshold=0.92, max_facts=5)
    assert ok["groups"] == 1 and "over_cap" not in ok

    # The knob reaches the tool surface (client glue forwards max_facts).
    client = _bare_client(db)
    assert client.curation_compact({"max_facts": 4})["over_cap"] is True


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ COMPACT ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _seed_dupes(tmp_path):
    """alice: f1 e0 (2026-01), f2 near-0.98 (2026-02), f3 near-0.90 (2026-03);
    bob: f4 at 0.98 of f2 but a DIFFERENT entity — never a merge partner.
    f5 has no usable embedding (skipped)."""
    db = _db(tmp_path)
    _add_fact(db, 1, 1, "likes paper towels", _e0(), "2026-01-01 00:00:00")
    _add_fact(db, 2, 1, "likes paper towels (reworded)", _near(0.98), "2026-02-01 00:00:00")
    _add_fact(db, 3, 1, "prefers paper towels", _near(0.90), "2026-03-01 00:00:00")
    _add_fact(db, 4, 2, "bob unrelated but similar vector", _near(0.98), "2026-04-01 00:00:00")
    _add_fact(db, 5, 1, "no embedding yet", None, "2026-05-01 00:00:00")
    return db


def test_compact_dry_run_lists_plan_read_only(tmp_path):
    db = _seed_dupes(tmp_path)
    pre = db.read_bytes()

    out = cur.compact_facts(db, threshold=0.92)
    # f1~f2 = 0.98, f2~f3 = 0.969 -> one transitive group; f4 is bob's, f5 unembedded.
    assert out["groups"] == 1 and out["apply"] is False
    assert out["skipped_no_embedding"] == 1
    (group,) = out["plan"]
    assert group["members"] == [1, 2, 3]
    assert group["keep"] == 3          # NEWEST survives
    assert group["drop"] == [1, 2]
    assert out["droppable"] == 2

    # dry-run is a pure read: same bytes, zero backups, all facts intact.
    assert db.read_bytes() == pre
    assert _backups(db) == []
    assert len(_rows(db, "SELECT id FROM memori_entity_fact")) == 5


def test_compact_threshold_knob_splits_the_group(tmp_path):
    db = _seed_dupes(tmp_path)
    # 0.97 keeps only the 0.98 pair together; f3's 0.90/0.969 links fall out.
    out = cur.compact_facts(db, threshold=0.97)
    assert [(g["members"], g["keep"], g["drop"]) for g in out["plan"]] == [([1, 2], 2, [1])]


def test_compact_apply_keeps_newest_drops_rest_behind_backup(tmp_path):
    db = _seed_dupes(tmp_path)

    out = cur.compact_facts(db, threshold=0.92, apply=True)
    assert out["dropped"] == 2 and out["backup"]
    left = [r[0] for r in _rows(db, "SELECT id FROM memori_entity_fact ORDER BY id")]
    assert left == [3, 4, 5]  # newest of the group survives; other entities intact

    backups = _backups(db)
    assert len(backups) == 1
    assert _fact_ids(db.parent / backups[0]) == [1, 2, 3, 4, 5]  # full pre-apply snapshot


def test_compact_keep_oldest_variant(tmp_path):
    db = _seed_dupes(tmp_path)
    out = cur.compact_facts(db, threshold=0.97, keep="oldest")
    (group,) = out["plan"]
    assert group["keep"] == 1 and group["drop"] == [2]
    bad = cur.compact_facts(db, keep="middle")
    assert "error" in bad


def test_compact_entity_filter(tmp_path):
    db = _seed_dupes(tmp_path)
    out = cur.compact_facts(db, threshold=0.92, entity="bob")
    assert out["groups"] == 0  # bob has no near-dupes; alice's group is filtered out


def test_compact_dry_run_is_read_only_even_with_zero_groups(tmp_path):
    db = _seed_dupes(tmp_path)
    pre = db.read_bytes()
    out = cur.compact_facts(db, threshold=0.9999)
    assert out["groups"] == 0 and out["droppable"] == 0
    assert db.read_bytes() == pre

    # apply=True with nothing to drop must NOT write (and take no backup).
    out = cur.compact_facts(db, threshold=0.9999, apply=True)
    assert "deleted" not in out and "backup" not in out
    assert db.read_bytes() == pre
    assert _backups(db) == []


# ━━━━━━━━━━━━━━━━━━ COMPACT: before= + per-entity counts (1057-F4) ━━━━━━━━━

def _ts(days_ago):
    """Naive LOCAL stamp `days_ago` days back — the fixture clock law: every
    seeded history date must TRAIL the suite clock, so no literal 2026 dates
    here (they silently stop being the past)."""
    return (dtm.datetime.now() - dtm.timedelta(days=days_ago)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _seed_many(tmp_path, per_entity):
    """Facts on DISTINCT AXIS vectors (any two are orthogonal — a guaranteed
    zero-group seed at any threshold < 1), dated so that ID ORDER == DATE
    ORDER (id 1 oldest, strictly increasing stamps). All trail now.
    Returns (db, entity_id -> fact_ids)."""
    db = _db(tmp_path)
    ids = {}
    next_id = 1
    total = sum(per_entity.values())
    for entity_id, n in per_entity.items():
        ids[entity_id] = []
        for i in range(n):
            # Globally unique axis pattern: axis cycles, offset breaks
            # any cross-entity axis repeat.
            axis = (next_id - 1) % 4
            off = 1 + ((next_id - 1) // 4) * 0.25
            vec = [off if j == axis else 0.0 for j in range(4)]
            # id 1 -> oldest: days_ago shrinks as next_id grows.
            _add_fact(db, next_id, entity_id, f"fact {next_id}", vec,
                      _ts(90 + total - next_id + 1))
            ids[entity_id].append(next_id)
            next_id += 1
    return db, ids


def test_compact_before_filter_bounds_the_count_and_the_rows(tmp_path):
    """(a) `before=` curtails BOTH the over-cap count and the scanned rows:
    a set that refuses whole, fits under the same cap once curtailed, and
    only the pre-curtail facts reach the scan."""
    db, ids = _seed_many(tmp_path, {1: 4, 2: 3})  # 7 facts; id order = OLDEST first
    # A curtain at fact 6's day (fact 6 itself excluded: strict `<`) selects ids 1..5.
    cutoff = _ts(90 + 7 - 2)  # 94 days back — between facts 5 and 6
    whole = cur.compact_facts(db, threshold=0.92, max_facts=6)
    assert whole["over_cap"] is True and whole["facts"] == 7
    fit = cur.compact_facts(db, threshold=0.92, max_facts=6, before=cutoff)
    assert "over_cap" not in fit and fit["groups"] == 0  # 5 facts <= cap 6

    # The rows, not just the count, honour the curtain: a drop-through under
    # the same threshold proves which rows reached the scan. Fresh tmp dir —
    # _db() names its file statically, so one DB per tmp dir.
    db2_dir = tmp_path / "curtained"
    db2_dir.mkdir()
    db2 = _db(db2_dir)
    _add_fact(db2, 1, 1, "likes paper towels", _e0(), _ts(120))
    _add_fact(db2, 2, 1, "likes paper towels (reworded)", _near(0.98), _ts(60))
    cut = _ts(90)  # keeps fact 1, curtains fact 2
    out = cur.compact_facts(db2, threshold=0.92, before=cut)
    assert out["groups"] == 0 and out["droppable"] == 0  # partner excluded
    out = cur.compact_facts(db2, threshold=0.92, before=_ts(30))
    assert out["groups"] == 1 and out["droppable"] == 1   # both in window

    # apply under a curtain never touches a post-curtain row.
    applied = cur.compact_facts(db2, threshold=0.92, before=_ts(30), apply=True)
    assert applied["dropped"] == 1
    assert _fact_ids(db2) == [2]  # survivor is the NEWEST of the group (fact 2)


def test_compact_over_cap_refusal_reports_per_entity_counts(tmp_path):
    """(b) the over-cap refusal carries per-entity counts of the SELECTED
    window, so a caller can SEE that entity= cannot help when one entity
    holds the bulk — the 47k-in-one-entity shape."""
    db, ids = _seed_many(tmp_path, {1: 5, 2: 2})  # alice 5 / bob 2
    # Curtain strictly after fact 6's stamp: keeps facts 1..6 exactly, with no
    # reliance on day arithmetic (the stamps are 1s apart; `+ "9"` just extends
    # the string past fact 6's own value and strictly below fact 7's day).
    ts6 = _rows(db, "SELECT date_created FROM memori_entity_fact WHERE id = 6")[0][0]
    pre = db.read_bytes()
    over = cur.compact_facts(db, threshold=0.92, max_facts=4)
    assert over["over_cap"] is True and over["facts"] == 7
    assert over["per_entity"] == {"alice": 5, "bob": 2}
    assert "per_entity" in over["error"] and "before=" in over["error"]
    assert db.read_bytes() == pre and _backups(db) == []

    # The counts are OF THE FILTERED WINDOW: with entity=bob the 2-fit is no
    # refusal at all; a curtain at fact 7's day (facts 1..6 remain) keeps the
    # refusal alive and shows alice holding 5 of the 6.
    assert "per_entity" not in cur.compact_facts(db, threshold=0.92,
                                                 entity="bob", max_facts=4)
    over2 = cur.compact_facts(db, threshold=0.92, max_facts=4,
                              before=ts6 + "9")  # strictly after fact 6
    assert over2["over_cap"] is True and over2["facts"] == 6
    assert over2["per_entity"] == {"alice": 5, "bob": 1}

    # apply=True past the cap still refuses — no backup, nothing dropped.
    over_apply = cur.compact_facts(db, threshold=0.92, max_facts=4, apply=True)
    assert over_apply["over_cap"] is True and "backup" not in over_apply


def test_compact_before_glue_and_tool_schema(tmp_path):
    """The knob reaches both surfaces: client glue forwards `before`, and the
    registered memori_byodb_compact schema documents it (a tool the caller
    cannot discover is a tool that never gets used to shrink a sweep)."""
    db, _ = _seed_many(tmp_path, {1: 4, 2: 3})
    client = _bare_client(db)
    cutoff = _ts(90 + 7 - 2)  # 94 days back: selects 5 of 7 — under cap 6
    assert client.curation_compact({"max_facts": 6})["over_cap"] is True
    assert "over_cap" not in client.curation_compact(
        {"max_facts": 6, "before": cutoff})

    from memori_byodb import TOOL_SCHEMAS

    schema = next(s for s in TOOL_SCHEMAS
                  if s["name"] == "memori_byodb_compact")
    assert "before" in schema["parameters"]["properties"]
    assert schema["parameters"]["properties"]["before"]["type"] == "string"
    # The description must teach the escape hatch, not just name it.
    assert "before=" in schema["description"]


# ━━━━━━━━━━━━━━━━━━━━━━ CLIENT GLUE + TOOL DISPATCH ━━━━━━━━━━━━━━━━━━━━━━━━

def _bare_client(db):
    # The curation glue reads only self.db_path; __new__ skips __init__, which
    # would build a live SDK session (and an augmentation worker) the test has
    # no reason to start — nothing here touches a Memori() object.
    from memori_byodb._client import MemoriBYODBClient

    client = MemoriBYODBClient.__new__(MemoriBYODBClient)
    client.db_path = str(db)
    return client


def test_client_glue_routes_to_curation(tmp_path):
    db, _ = _seed(tmp_path)
    client = _bare_client(db)
    out = client.curation_list({"entity": "alice", "limit": 1})
    assert out["total"] == 2 and out["count"] == 1
    assert client.curation_forget({"ids": [1]})["matched"] == 1
    assert client.curation_compact({"threshold": 0.99})["groups"] == 0
    # Missing id degrades to curation's typed error, not a raw TypeError.
    assert "error" in client.curation_edit({"id": None, "content": ""})


def test_handle_tool_call_dispatches_curation_tools(tmp_path):
    from memori_byodb import TOOL_SCHEMAS, MemoriBYODBMProvider

    names = {s["name"] for s in TOOL_SCHEMAS}
    assert {"memori_byodb_list", "memori_byodb_forget",
            "memori_byodb_edit", "memori_byodb_compact"} <= names

    db, _ = _seed(tmp_path)
    provider = MemoriBYODBMProvider()
    provider._client = _bare_client(db)

    listed = json.loads(provider.handle_tool_call("memori_byodb_list", {"fact_id": 3}))
    assert [i["id"] for i in listed["items"]] == [3]

    forgot = json.loads(provider.handle_tool_call(
        "memori_byodb_forget", {"ids": [1], "apply": True}))
    assert forgot["deleted"] == 1 and forgot["backup"]
    assert _rows(db, "SELECT id FROM memori_entity_fact WHERE id = 1") == []

    assert "error" in json.loads(provider.handle_tool_call("memori_byodb_nope", {}))
