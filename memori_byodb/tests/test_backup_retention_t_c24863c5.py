"""F3 (AUDIT-memori-plugin, 1057): .bak-* siblings are unbounded — nothing pruned them.

Measured: 6 siblings ≈146 MB beside a 125 MB live DB, one full copy per
mutating call, no retention anywhere; and two naming formats, the backfill
CLI's lacking curation's collision guard (a second --apply within one wall
second silently OVERWROTE the first snapshot). These tests pin the fix:
keep-newest-N pruning at the creation site (only after a VERIFIED new
snapshot), and one single-source backup path for both producers.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memori_byodb import curation as cur


def _touch_bak(db: Path, stamp: str, *, corrupt: bool = False):
    p = db.with_name(f"{db.name}.bak-{stamp}")
    if corrupt:
        p.write_bytes(b"not a database")
    else:
        con = sqlite3.connect(str(p))
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
    return p


def _touch_bak_range(db: Path, n: int):
    return [_touch_bak(db, f"2026{m:02d}01-120000") for m in range(1, n + 1)]


def _db(tmp_path):
    db = tmp_path / "memori_byodb.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    return db


def test_prune_keeps_newest_and_removes_the_rest(tmp_path):
    db = _db(tmp_path)
    _touch_bak_range(db, 7)
    fresh = cur._make_backup(db)
    survivors = sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))
    assert fresh.name in survivors                  # the new snapshot stays
    assert len(survivors) == 8                      # 7 old + 1 fresh, under a cap of 10


def test_prune_bounds_a_legacy_mixed_format_pile(tmp_path):
    """Both names our code ever wrote (curation's T format, the old backfill
    CLI's ``YYYYmmdd-HHMMSS``) count against one hard cap."""
    db = _db(tmp_path)
    stamps = [f"2024{m:02d}01T120000.000001" for m in range(1, 6)] \
        + [f"202611{m:02d}-120000" for m in range(1, 6)]
    for s in stamps:
        _touch_bak(db, s)
    cur._make_backup(db)
    survivors = sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))
    assert len(survivors) == cur.MAX_BACKUP_SIBLINGS


def test_prune_drops_the_oldest_of_a_single_format_pile(tmp_path):
    """One format, real monthly history trailing the suite clock —
    lexicographic order is exactly chronological, and the excess dropped is
    the OLDEST end (12 history + 1 fresh = 13 -> cap 10 keeps the 10 newest).
    """
    from datetime import datetime, timedelta
    db = _db(tmp_path)
    # Naive LOCAL time — _make_backup stamps with datetime.now() (local),
    # a UTC-shifted fixture clock sits hours from the fresh stamp.
    now = datetime.now()
    stamps = []
    for m in range(12, 0, -1):                      # 12 monthly siblings
        stamps.append((now - timedelta(days=30 * m)).strftime("%Y%m%dT%H%M%S"))
    made = {p.name for p in (_touch_bak(db, s) for s in stamps)}
    fresh = cur._make_backup(db)
    assert fresh.name == max([f"{db.name}.bak-{s}" for s in stamps] + [fresh.name])
    survivors = sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))
    assert len(survivors) == cur.MAX_BACKUP_SIBLINGS
    assert fresh.name in survivors
    # 13 siblings existed (12 history + the fresh one) -> the 3 oldest drop.
    assert made - set(survivors) == set(sorted(made)[:3])


def test_failed_backup_prunes_nothing(tmp_path):
    """Retention is post-verification ONLY: a backup that fails integrity
    must never coincide with deleting any history."""
    db = _db(tmp_path)
    keepers = _touch_bak_range(db, 12)

    def corrupt_write(src_conn, dst_conn):
        # Same idiom as test_memori_curation: a destination FILE that is
        # not a database at all — exactly what the integrity gate catches.
        path = Path(dst_conn.execute("PRAGMA database_list").fetchone()[2])
        dst_conn.close()
        path.write_bytes(b"definitely not a sqlite database" * 64)

    monkeypatched = cur.__dict__.get("_write_backup")
    cur._write_backup = corrupt_write
    try:
        with pytest.raises(RuntimeError,
                           match="backup verification failed"):
            cur._make_backup(db)
    finally:
        cur._write_backup = monkeypatched
    for p in keepers:
        assert p.exists()


def test_backfill_cli_backs_up_through_the_single_source(tmp_path, monkeypatch):
    """F3's collision face: the CLI used to inline its own second-granularity
    name with no collision guard. It must go through curation._make_backup
    (collision-safe name + integrity gate + retention)."""
    import memori_byodb.backfill_embeddings as be

    calls = []
    monkeypatch.setattr(
        cur, "_make_backup",
        lambda db_path: calls.append(str(db_path)) or Path("made"))
    # The CLI seam the unification must route through, exercised directly:
    be._apply_backup(tmp_path / "memori_byodb.db")
    assert calls == [str(tmp_path / "memori_byodb.db")]


def test_prune_never_touches_a_snapshot_named_by_hand(tmp_path):
    db = tmp_path / "m.db"
    db.write_bytes(b"x")
    by_hand = ["20260101-000000-prejunk", "pre-upgrade-20260101-000000", "20260101-0000"]
    auto = [f"202602{d:02d}T000000.000000" for d in range(1, 15)]
    for stamp in by_hand + auto:
        db.with_name(f"{db.name}.bak-{stamp}").write_bytes(b"b")
    cur._prune_backups(db, keep=3)
    left = {p.name.split(".bak-", 1)[1] for p in tmp_path.glob("m.db.bak-*")}
    assert left == set(by_hand) | set(auto[-3:])
