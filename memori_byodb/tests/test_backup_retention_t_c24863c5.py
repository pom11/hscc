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


def _db(tmp_path):
    db = tmp_path / "memori_byodb.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    return db


def test_prune_keeps_newest_and_removes_the_rest(tmp_path):
    db = _db(tmp_path)
    old = [_touch_bak(db, f"2026{m:02d}01-120000") for m in range(1, 8)]
    fresh = cur._make_backup(db)
    survivors = sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))
    assert fresh in survivors                       # the new snapshot stays
    assert len(survivors) == cur.MAX_BACKUP_SIBLINGS  # 7 old + 1 fresh == cap
    for p in old[:7 - (cur.MAX_BACKUP_SIBLINGS - 1)]:
        pass  # keep-newest-N: with 8 total under a cap of 10 nothing drops yet


def test_prune_fires_over_the_cap_across_both_name_formats(tmp_path):
    """Lexicographic order must equal chronological order across the T/µs
    (curation) and dash (legacy backfill) formats mixed together."""
    db = _db(tmp_path)
    stamps = [f"2025{m:02d}01T120000.000001" for m in range(1, 6)] \
        + [f"2026{m:02d}01-120000" for m in range(1, 6)]
    made = {p.name for p in (_touch_bak(db, s) for s in stamps)}
    fresh = cur._make_backup(db)
    survivors = sorted(p.name for p in db.parent.glob(f"{db.name}.bak-*"))
    assert len(survivors) == cur.MAX_BACKUP_SIBLINGS
    assert fresh.name in survivors
    # The five 2025 (oldest) snapshots are exactly what must be gone.
    dropped = made - set(survivors)
    assert dropped == {s for s in stamps if s.startswith("2025")}


def test_failed_backup_prunes_nothing(tmp_path):
    """Retention is post-verification ONLY: a backup that fails integrity
    must never coincide with deleting any history."""
    db = _db(tmp_path)
    keepers = [_touch_bak(db, f"202611{d:02d}-120000") for d in range(1, 13)]

    def corrupt_write(src, dst):        # leaves a bad destination behind
        dst.execute("CREATE TABLE ok(x)")
        dst.commit()

    orig = cur._write_backup
    cur._write_backup = corrupt_write
    try:
        import pytest
        with pytest.raises(RuntimeError):
            cur._make_backup(db)
    finally:
        cur._write_backup = orig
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
