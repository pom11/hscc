"""Memory-capture age row on `hscc status` (t_d1276904).

The 2026-12 outage class these tests pin: a fleet memory-dead for hours
while every stream reads green. Contract proven here:

* fresh fact -> the age renders ("memory capture: 3m"), no worker probe;
* aged-out fact WHILE WORKERS ARE RUNNING -> the line NAMES it STALE;
* aged-out with no / unknown workers -> age shown, never named STALE;
* no store / empty store -> silence (status output byte-unchanged);
* broken store -> named warn, never a fake age, never a crash.

The suite-wide autouse `_sealed_memori_db` fixture (conftest) points
HSCC_MEMORI_DB_PATH at a never-existing path, so no test here can read
the operator's real store; each test sets its own seeded db.
"""
import io
import sqlite3
from contextlib import redirect_stdout

import pytest

from hscc_daemon import memory_capture as mc


def seed_db(path, *, age_s):
    """Create a memori-shaped store whose newest fact is `age_s` old.

    Only the column this row reads is load-bearing (date_created, UTC
    'YYYY-MM-DD HH:MM:SS' exactly like the SDK's datetime('now')
    default); the table name mirrors the real schema because the SQL
    contract IS the table name.
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE memori_entity_fact ("
            "id INTEGER PRIMARY KEY, content TEXT, "
            "date_created TEXT DEFAULT (datetime('now')))")
        conn.execute(
            "INSERT INTO memori_entity_fact (content, date_created) "
            "VALUES ('seeded fact', datetime('now', ?))",
            (f"-{int(age_s)} seconds",))
        conn.commit()
    finally:
        conn.close()
    return path


def empty_db(path):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE memori_entity_fact "
                     "(id INTEGER PRIMARY KEY, date_created TEXT)")
        conn.commit()
    finally:
        conn.close()
    return path


def render(db_path, workers=(0, None), *, stale_after_s=mc.STALE_AFTER_S,
           age_reader=None):
    """Run render_status against an explicit console, return printed text."""
    from rich.console import Console
    buf = io.StringIO()
    console = Console(file=buf, width=200, force_terminal=False)
    mc.render_status(console, db_path=db_path, stale_after_s=stale_after_s,
                     age_reader=age_reader,
                     workers_probe=lambda: workers)
    return buf.getvalue()


class TestFreshFact:
    def test_age_shown(self, tmp_path):
        db = seed_db(tmp_path / "memori.db", age_s=180)
        out = render(db)
        assert "memory capture: 3m" in out
        assert "STALE" not in out

    def test_no_worker_probe_when_fresh(self, tmp_path):
        """The cheap-query promise: a healthy store never sweeps boards."""
        db = seed_db(tmp_path / "memori.db", age_s=180)
        calls = []

        def probe():
            calls.append(1)
            return (0, None)

        from rich.console import Console
        buf = io.StringIO()
        mc.render_status(Console(file=buf, width=200), db_path=db,
                         workers_probe=probe)
        assert calls == []


class TestAgedOutWhileWorkersActive:
    def test_stale_named(self, tmp_path):
        db = seed_db(tmp_path / "memori.db", age_s=5 * 3600)
        out = render(db, workers=(2, None))
        assert "memory capture: 5h" in out
        assert "STALE" in out
        assert "2 workers are running" in out

    def test_single_worker_singular(self, tmp_path):
        db = seed_db(tmp_path / "memori.db", age_s=3 * 3600)
        out = render(db, workers=(1, None))
        assert "STALE" in out
        # grammar pin: exactly one worker -> "is running", never "1 workers"
        assert "1 worker is running" in out


class TestAgedOutIdleOrUnknown:
    def test_no_workers_no_naming(self, tmp_path):
        """Capture idling with nothing running is EXPECTED — never named."""
        db = seed_db(tmp_path / "memori.db", age_s=8 * 3600)
        out = render(db, workers=(0, None))
        assert "memory capture: 8h" in out
        assert "STALE" not in out
        assert "expected" in out

    def test_unknown_workers_no_naming(self, tmp_path):
        """An unreadable board cannot prove 'workers are running' — no STALE."""
        db = seed_db(tmp_path / "memori.db", age_s=8 * 3600)
        out = render(db, workers=(None, "worker check failed (boom)"))
        assert "memory capture: 8h" in out
        assert "STALE" not in out
        assert "boom" in out

    def test_partial_board_error_with_running_still_names(self, tmp_path):
        """A PROVEN running card is enough to name, even if another board
        was unreadable — the error only blocks the no-workers excuse."""
        db = seed_db(tmp_path / "memori.db", age_s=8 * 3600)
        out = render(db, workers=(1, "1 board(s) unreadable"))
        assert "STALE" in out


class TestSilenceAndFailure:
    def test_absent_store_is_silent(self, tmp_path):
        out = render(tmp_path / "nope.db")
        assert out.strip() == ""

    def test_empty_store_is_silent(self, tmp_path):
        db = empty_db(tmp_path / "memori.db")
        out = render(db)
        assert out.strip() == ""

    def test_garbage_store_named_not_faked(self, tmp_path):
        """A store that exists but can't be read is a NAMED failure —
        exactly the blindness this row exists to surface, so no silence."""
        db = tmp_path / "memori.db"
        db.write_bytes(b"this is not a sqlite file")
        out = render(db)
        assert "memory capture: store unreadable" in out

    def test_age_reader_raise_named_not_faked(self, tmp_path):
        db = seed_db(tmp_path / "memori.db", age_s=60)

        def boom(path):
            raise sqlite3.OperationalError("no such table: memori_entity_fact")

        out = render(db, age_reader=boom)
        assert "memory capture: store unreadable" in out
        assert "no such table" in out


class TestResolver:
    def test_env_overrides_everything(self, tmp_path, monkeypatch):
        db = tmp_path / "explicit.db"
        monkeypatch.setenv("HSCC_MEMORI_DB_PATH", str(db))
        assert mc.resolve_db() == db

    def test_config_db_path_used(self, tmp_path, monkeypatch):
        import json
        home = tmp_path / "home"
        home.mkdir()
        target = tmp_path / "shared" / "memori.db"
        (home / "memori_byodb.json").write_text(
            json.dumps({"dbPath": str(target)}), encoding="utf-8")
        monkeypatch.delenv("HSCC_MEMORI_DB_PATH", raising=False)
        monkeypatch.setenv("HERMES_HOME", str(home))
        assert mc.resolve_db() == target

    def test_profile_home_falls_back_to_default(self, tmp_path, monkeypatch):
        """A profile-scoped HERMES_HOME with no config of its own follows
        the fleet-shared store under the default home (the 2026-06-13
        capture-cutoff class: a resolver that misses this reads NOTHING
        for every profile and the row would render forever-silent)."""
        import json
        # Path.home() is patched to tmp_path, so the DEFAULT home resolves
        # to <tmp_path>/.hermes — the shared store lives there.
        default = tmp_path / ".hermes"
        default.mkdir()
        (default / "memori_byodb.json").write_text(
            json.dumps({"dbPath": str(default / "memori.db")}),
            encoding="utf-8")
        profile = default / "profiles" / "worker-a"
        profile.mkdir(parents=True)
        monkeypatch.delenv("HSCC_MEMORI_DB_PATH", raising=False)
        monkeypatch.setenv("HERMES_HOME", str(profile))
        monkeypatch.setattr(mc.Path, "home", lambda: tmp_path)
        assert mc.resolve_db() == default / "memori.db"


class TestFormatAge:
    @pytest.mark.parametrize("secs,expected", [
        (0, "0s"), (59, "59s"), (60, "1m"), (179, "2m"),
        (3600, "1h"), (7 * 3600 + 1, "7h"),
        (86400, "1d"), (3 * 86400, "3d"),
    ])
    def test_units(self, secs, expected):
        assert mc.format_age(secs) == expected


class TestCmdStatusWiring:
    """The row lives on the real cmd_status surface, before the stream
    table and on BOTH the state and no-state paths."""

    def _cmd_status(self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import cli
        from hscc_daemon import daemon_ops
        from hscc_daemon import state as state_mod
        (tmp_hfcc_dir / "state").mkdir(exist_ok=True)
        monkeypatch.setattr(state_mod, "STATE_DIR",
                            str(tmp_hfcc_dir / "state"))
        monkeypatch.setattr(daemon_ops, "PID_FILE",
                            str(tmp_hfcc_dir / "pid"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.cmd_status()
        return buf.getvalue()

    def test_fresh_age_on_status(self, tmp_hfcc_dir, monkeypatch):
        db = seed_db(tmp_hfcc_dir / "memori.db", age_s=240)
        monkeypatch.setenv("HSCC_MEMORI_DB_PATH", str(db))
        out = self._cmd_status(tmp_hfcc_dir, monkeypatch)
        assert "memory capture: 4m" in out

    def test_no_store_line_absent(self, tmp_hfcc_dir, monkeypatch):
        """Unsealed nothing: the conftest seal keeps this machine's REAL
        store out, so a plain status renders WITHOUT any memory line —
        every pre-existing status byte-pin stays byte-identical."""
        out = self._cmd_status(tmp_hfcc_dir, monkeypatch)
        assert "memory capture" not in out

    def test_stale_named_on_status(self, tmp_hfcc_dir, monkeypatch):
        db = seed_db(tmp_hfcc_dir / "memori.db", age_s=6 * 3600)
        monkeypatch.setenv("HSCC_MEMORI_DB_PATH", str(db))
        monkeypatch.setattr(mc, "probe_workers", lambda: (3, None))
        out = self._cmd_status(tmp_hfcc_dir, monkeypatch)
        assert "STALE" in out
        assert "memory capture: 6h" in out
