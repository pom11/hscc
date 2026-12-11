"""Sessions routes against a REAL 1.0.2 session store (card t_dd8f3988).

The hermetic sibling (``test_routes_sessions.py``) proves route logic; it
cannot prove that the storage-interface calls ``routes_sessions`` now makes
exist, resolve, and write on the runtime the 500 was measured on. These
cases therefore construct genuine 1.0.2 objects:

  * a real ``hermes_state.SessionDB`` over a temp ``state.db`` seeds the
    rows (the supported constructor form — the same one
    ``test_gateway_store_tail`` uses);
  * the compaction latch is armed through real store verbs
    (``messages.record_compression_cooldown``,
    ``lineage.set_compression_fallback_streak`` /
    ``set_compression_ineffective_count``) — never raw SQL;
  * the route's own seams are pinned to real ``persistence_assembly``
    handles over the SAME temp home, so GET /v1/sessions, retire and
    compact run the shipped code against the real engine.

The regression's own tripwire is asserted first: on 1.0.2 a SessionDB
carries no ``_conn`` — the exact AttributeError that took
``GET /v1/sessions`` down — so a future re-introduction of a private-attr
reach has a named, failing test to fall back on.

The live install is never touched: every path here lives under pytest's
``tmp_path`` (no real profile dir, no production ``state.db``).
"""
import json
import threading
import types

import pytest

import api_server
import routes_sessions
from hermes_gap import require_hermes_state


pytestmark = pytest.mark.usefixtures("_real_hermes")


@pytest.fixture
def _real_hermes():
    require_hermes_state()


@pytest.fixture
def running(tmp_path):
    srv = types.SimpleNamespace()
    srv.server = api_server.create_server(hscc_dir=str(tmp_path / "hscc"),
                                          addr=("127.0.0.1", 0))
    srv.host, srv.port = srv.server.server_address[:2]
    thread = threading.Thread(target=srv.server.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.server.shutdown()
    srv.server.server_close()


@pytest.fixture
def token(running):
    return api_server.load_token(running.server.ctx.hscc_dir)


def _request(running, token, method, path, body=None, timeout=15):
    import http.client
    conn = http.client.HTTPConnection(running.host, running.port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    conn.request(method, path, body=raw, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    try:
        payload: dict = json.loads(data) if data else {}
    except ValueError:
        payload = {"raw": data}
    return resp.status, payload


# --------------------------------------------------------------------------- #
# Real-store fixture: temp home, real SessionDB seeding, real route seams
# --------------------------------------------------------------------------- #

@pytest.fixture
def real_profile(tmp_path, monkeypatch):
    """A temp profile home with real 1.0.2 rows; routes open it for real."""
    home = tmp_path / "profile-home"
    home.mkdir()
    db_path = home / "state.db"

    from hermes_state import SessionDB
    with SessionDB(db_path=db_path) as db:
        db.create_session("sess-parent", source="cli", model="m-real")
        db.set_session_title("sess-parent", "parent")
        db.create_session("sess-child", source="cli",
                          parent_session_id="sess-parent")
        db.create_session("sess-arch", source="cli")
        db.set_session_title("sess-arch", "archived-one")
    # Archive it through the real store verb (seed-time only).
    _write_through_store(home, lambda store:
                         store.sessions.set_archived("sess-arch", True))

    # Arm the compaction latch on sess-parent through the public verbs the
    # compact route is meant to CLEAR.
    _write_through_store(home, lambda store: (
        store.messages.record_compression_cooldown(
            "sess-parent", 1.0, error="model context exceeded"),
        store.lineage.set_compression_fallback_streak("sess-parent", 3),
        store.lineage.set_compression_ineffective_count("sess-parent", 2)))

    # Run the production READ seam for real: stub only the resolver, leave
    # _backing_open_profile_store untouched (its ExitStack + reader code is
    # exactly what the GET path must get right on 1.0.2). The rw seam is a
    # pure assembly call, so pinning it to the same expression loses nothing.
    from persistence_assembly import open_persistence, profile_scope

    monkeypatch.setattr(routes_sessions, "_resolve_state_db",
                        lambda profile: db_path)
    monkeypatch.setattr(
        routes_sessions, "_backing_open_rw_store",
        lambda profile: open_persistence(profile_scope(home=home),
                                         eager=True))
    monkeypatch.setattr(routes_sessions, "_backing_ensure_threshold",
                        lambda profile: {})
    return home


def _open_rw(home):
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=home), eager=True)


def _write_through_store(home, fn):
    store = _open_rw(home)
    try:
        return fn(store)
    finally:
        store.close()


def _read_state_row(home, session_id):
    """Direct read of the latch cells — a TEST-side check of the physical
    columns, outside the route's surface."""
    import sqlite3
    conn = sqlite3.connect(home / "state.db")
    try:
        return conn.execute(
            "SELECT compression_failure_error, compression_fallback_streak, "
            "compression_ineffective_count FROM sessions WHERE id = ?",
            (session_id,)).fetchone()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# The regression's own tripwire
# --------------------------------------------------------------------------- #

def test_real_sessiondb_refuses_private_conn(tmp_path):
    """The exact AttributeError the 500 was: ``_conn`` is gone on 1.0.2."""
    require_hermes_state()
    from hermes_state import SessionDB
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        with pytest.raises(AttributeError) as excinfo:
            db._conn  # noqa: B018 — the assertion IS the attribute access
        assert "storage interface" in str(excinfo.value)
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# GET /v1/sessions over the real engine
# --------------------------------------------------------------------------- #

def test_real_store_list_routes_rows_newest_first(running, token, real_profile):
    status, payload = _request(running, token, "GET",
                               "/v1/sessions?profile=real")
    assert status == 200, payload
    ids = [s["id"] for s in payload["sessions"]]
    assert "sess-parent" in ids
    assert "sess-child" not in ids       # children stay hidden
    assert "sess-arch" not in ids        # archived stays hidden
    s = payload["sessions"][0]
    assert s["title"] == "parent"
    # the latch is ARMED here — compact's job is the next test
    assert s["bloated"] is True
    assert s["compression_failure_error"] == "model context exceeded"
    assert s["compression_fallback_streak"] == 3
    assert payload["bloated_count"] == 1
    # payload contract preserved (same keys as the hermetic leg asserts)
    for key in ("total_tokens", "compaction_headroom", "context_window",
                "threshold_tokens", "message_count", "started_at"):
        assert key in s, key


def test_real_store_compact_clears_latch_and_keeps_session(
        running, token, real_profile):
    status, payload = _request(running, token, "POST",
                               "/v1/sessions/sess-parent/compact",
                               body={"profile": "real", "confirm": True})
    assert status == 200, payload
    assert payload["session_id"] == "sess-parent"
    assert payload["title"] == "parent"
    # physical columns cleared — the route's three public verbs did the write
    err, streak, ineffective = _read_state_row(real_profile, "sess-parent")
    assert err is None
    assert streak == 0
    assert ineffective == 0
    # session still live and listable, no longer flagged
    status, listed = _request(running, token, "GET",
                              "/v1/sessions?profile=real")
    assert status == 200
    s = [x for x in listed["sessions"] if x["id"] == "sess-parent"][0]
    assert s["bloated"] is False


def test_real_store_retire_retitles_by_id(running, token, real_profile):
    status, payload = _request(running, token, "POST",
                               "/v1/sessions/sess-parent/retire",
                               body={"profile": "real", "confirm": True})
    assert status == 200, payload
    assert payload["previous_title"] == "parent"
    assert payload["retired_title"].startswith("parent-retired-")
    store = _open_rw(real_profile)
    try:
        rec = store.sessions.get("sess-parent")
        assert rec.as_session_row()["title"] == payload["retired_title"]
    finally:
        store.close()


def test_real_store_compact_unknown_session_404(running, token, real_profile):
    status, payload = _request(running, token, "POST",
                               "/v1/sessions/nope/compact",
                               body={"profile": "real", "confirm": True})
    assert status == 404
    assert payload["error"]["code"] == "not_found"
