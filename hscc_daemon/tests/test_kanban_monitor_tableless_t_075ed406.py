"""A table-less state.db must be skipped, named once (t_075ed406 defect 5).

``hscc kanban monitor --live`` re-reads every profile's ``state.db`` each
5 s tick. One profile carried a 0-byte ``state.db`` — sqlite opens that as
a legal EMPTY database, so the public door raised its table-not-found on
every tick and the panel drowned in a fresh traceback per cycle.
"""

import sqlite3

import pytest

from hscc_daemon import kanban_live as kl


@pytest.fixture(autouse=True)
def _fresh_notes(monkeypatch):
    monkeypatch.setattr(kl, "_STORE_SKIPPED", set())


def test_zero_byte_store_is_skipped_and_named(tmp_path, monkeypatch):
    p = tmp_path / "state.db"
    p.write_bytes(b"")
    warns = []
    monkeypatch.setattr(kl, "log", lambda msg, lvl="INFO": warns.append(lvl))

    with pytest.raises(kl.StoreSkipped):
        with kl._open_store_ro(str(p)):
            pass
    assert warns == ["WARN"]


def test_named_once_not_every_tick(tmp_path, monkeypatch):
    p = tmp_path / "state.db"
    p.write_bytes(b"")
    msgs = []
    monkeypatch.setattr(kl, "log", lambda msg, lvl="INFO": msgs.append(msg))
    for _tick in range(3):
        with pytest.raises(kl.StoreSkipped):
            with kl._open_store_ro(str(p)):
                pass
    assert len(msgs) == 1, "the skip must be named once, not per 5 s tick"
    assert str(p) in msgs[0]


def test_sqlite_file_without_tables_is_skipped(tmp_path):
    p = tmp_path / "state.db"
    sqlite3.connect(p).close()          # a real 0-table database file
    with pytest.raises(kl.StoreSkipped):
        with kl._open_store_ro(str(p)):
            pass


def test_a_real_store_with_a_table_is_not_skipped(tmp_path):
    p = tmp_path / "state.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE sessions (id TEXT)")
    conn.commit()
    conn.close()
    try:
        with kl._open_store_ro(str(p)):
            pass
    except kl.StoreSkipped:
        pytest.fail("a store that HAS tables must reach the door unchanged")
    except Exception:
        pass  # the real door needs the hermes tree — not this test's job


def test_missing_file_is_not_a_skip(tmp_path):
    # callers gate on os.path.exists first; a missing file is NOT 'tableless'
    # — it must not get the skip + WARN treatment (getsize raising is not a
    # verdict; the door judges that file itself, as before)
    try:
        with kl._open_store_ro(str(tmp_path / "absent.db")):
            pass
    except kl.StoreSkipped:
        pytest.fail("a MISSING file is not a table-less store — no skip-note")
    except Exception:
        pass  # whatever the door says about it is the pre-existing behaviour
