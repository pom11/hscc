"""Unit tests for hscc-api sessions manager (routes_sessions.py).

Card t_c2631579: "List a profile's sessions with message count, token totals
and compaction headroom; retire or compact a bloated one."

The suite is hermetic: the profile's session store is faked with an
in-memory stand-in for the 1.0.2 STORAGE INTERFACE (``routes_sessions`` was
ported off ``SessionDB._conn`` — every private attribute raises
AttributeError on 1.0.2 — so the fake implements exactly the repository
surface the routes use: ``sessions.list_sessions`` / ``sessions.get`` /
``sessions.set_title``, ``messages.clear_compression_cooldown``,
``lineage.set_compression_fallback_streak`` /
``set_compression_ineffective_count``, ``close`` — and refuses anything
wider, the way the 1.0.2 stand-in's ``__getattr__`` does).
``_backing_open_profile_store`` / ``_backing_open_rw_store`` and the bloat
verdict seam are monkeypatched so no test touches a real ``~/.hscc`` or real
Hermes state. The genuine 1.0.2 store over a temp ``state.db`` — the part a
fake cannot prove — is covered by
``test_routes_sessions_real_storage.py``. Handlers are driven over real
loopback HTTP (port 0) like the neighbouring suites, so auth + the route
dispatcher are exercised end-to-end.

Coverage required by the card:
  * GET /v1/sessions?profile=X lists sessions with message count, token
    totals (incl. total_tokens sum) and compaction headroom;
  * list only surfaces LISTABLE (non-child), non-archived sessions, newest
    first;
  * a session is NOT flagged bloated for size alone — only positive
    compaction-failure evidence triggers it (parity with the orchestrator);
  * POST retire requires confirm (409 otherwise); retires by id (retitles,
    history kept) with the right profile;
  * POST compact requires confirm (409 otherwise); keeps the session, clears
    the compaction-failure latch, re-arms native compaction;
  * unknown session id -> 404; missing profile -> 400; missing confirm -> 409;
  * auth enforced (401) on all three endpoints.
"""
import json
import sys
import threading
import types

import pytest

import api_server
import routes_sessions

# --------------------------------------------------------------------------- #
# Fake storage — the 1.0.2 repository surface the routes use, no wider
# --------------------------------------------------------------------------- #

class _StrictQuery:
    """Validates a SessionQuery against the real 1.0.2 frozen-dataclass set.

    The route builds the query by keyword; a keyword the 1.0.2 dataclass
    lacks would be silently invented here unless the fake refused it, so any
    name outside the real field set is a hard error, and a non-SessionOrder
    ``order`` is refused too.
    """

    _FIELDS = frozenset({
        "sources", "exclude_sources", "cwd_prefix", "include_children",
        "min_message_count", "project_compression_tips", "order",
        "include_archived", "archived_only", "id_query", "search_text",
        "include_pinned", "session_key", "include_hidden",
        "include_subagents", "local_created_sources", "workspace_key",
    })

    def __init__(self, **kwargs):
        unknown = set(kwargs) - self._FIELDS
        if unknown:
            raise AssertionError(
                f"route passed SessionQuery flags the 1.0.2 dataclass lacks: "
                f"{sorted(unknown)}")
        # The real dataclass's defaults — the listing's own posture, so a
        # reader touching a field the route never passes still reads the
        # documented default (and a leaked instance behaves like the real
        # contract instead of raising).
        defaults = {"sources": None, "exclude_sources": (),
                    "cwd_prefix": None, "include_children": False,
                    "min_message_count": 0, "project_compression_tips": True,
                    "order": "SessionOrder.STARTED_AT",
                    "include_archived": False, "archived_only": False,
                    "id_query": None, "search_text": None,
                    "include_pinned": False, "session_key": None,
                    "include_hidden": False, "include_subagents": False,
                    "local_created_sources": None, "workspace_key": None}
        defaults.update(kwargs)
        for name, value in defaults.items():
            setattr(self, name, value)
        order = getattr(self, "order", None)
        if order is not None and not str(order).startswith("SessionOrder."):
            raise AssertionError(
                f"SessionQuery.order must be a SessionOrder member, got "
                f"{order!r}")


class _StrictWindow:
    """Validates a SessionWindow like 1.0.2 does — measured on the real
    class: ``limit`` None or >= 0 (a NEGATIVE limit raises, -1 included),
    ``offset`` >= 0."""

    def __init__(self, limit, offset=0):
        if limit is not None and limit < 0:
            raise AssertionError(
                f"real 1.0.2 SessionWindow rejects a negative limit "
                f"({limit!r}); every-row is limit=None")
        if offset < 0:
            raise AssertionError(f"bad window offset {offset!r}")
        self.limit = limit
        self.offset = offset


class _Entry:
    """SessionListEntry stand-in: emits the listing row cells, extras and all."""

    def __init__(self, row):
        self._row = row

    def as_list_row(self):
        out = dict(self._row)
        out["last_active"] = (out.get("ended_at") or out.get("started_at")
                              or 0.0)
        out["preview"] = ""
        out["unread"] = False
        return out


class _Record:
    """SessionRecord stand-in for ``store.sessions.get``."""

    def __init__(self, row):
        self._row = row

    def as_session_row(self):
        return dict(self._row)


def _last_active(row):
    return row.get("ended_at") or row.get("started_at") or 0.0


class _FakeStore:
    """In-memory stand-in for a 1.0.2 persistence handle.

    Implements ONLY the repository surface routes_sessions uses — a route
    that reaches for anything else fails here, exactly as the 1.0.2
    stand-in's ``__getattr__`` refuses anything the guide does not list.
    ``closed`` is set so tests can assert the module never leaks handles;
    ``get_session`` is a TEST-VISIBLE raw-row read the assertions use to
    check what a write did — it is not part of the route surface.
    """

    def __init__(self):
        self.closed = False
        self._rows = {}
        self.sessions = _Sessions(self)
        self.messages = _Messages(self)
        self.lineage = _Lineage(self)

    def seed(self, **cols):
        row = {
            "id": None, "source": "cli", "model": None, "title": None,
            "parent_session_id": None, "started_at": 1000.0, "ended_at": None,
            "message_count": 0, "tool_call_count": 0, "input_tokens": 0,
            "output_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "reasoning_tokens": 0,
            "compression_failure_error": None,
            "compression_fallback_streak": 0,
            "compression_ineffective_count": 0,
            "archived": 0, "pinned": 0, "hidden": 0,
        }
        row.update(cols)
        assert row["id"] is not None, "seed needs an id"
        self._rows[row["id"]] = row
        return row["id"]

    def get_session(self, sid):
        row = self._rows.get(sid)
        return dict(row) if row is not None else None

    def close(self):
        self.closed = True


class _Sessions:
    def __init__(self, store):
        self._store = store

    def list_sessions(self, query, window, **kwargs):
        assert isinstance(query, _StrictQuery), \
            "route must hand the store a SessionQuery-shaped contract"
        assert isinstance(window, _StrictWindow), \
            "route must hand the store a SessionWindow-shaped contract"
        rows = []
        for row in self._store._rows.values():
            if not query.include_archived and row["archived"]:
                continue
            if not query.include_children and row["parent_session_id"]:
                continue
            if not getattr(query, "include_hidden", False) and row["hidden"]:
                continue
            rows.append(dict(row))
        # 1.0.2 LAST_ACTIVE order; the retired SQL's tie-breaks kept
        rows.sort(key=lambda r: (_last_active(r), r["started_at"], r["id"]),
                  reverse=True)
        if window.limit is not None and window.limit >= 0:
            rows = rows[window.offset: window.offset + window.limit]
        elif window.offset:
            rows = rows[window.offset:]
        return tuple(_Entry(r) for r in rows)

    def get(self, session_id):
        row = self._store._rows.get(session_id)
        return _Record(row) if row is not None else None

    def set_title(self, session_id, title):
        row = self._store._rows.get(session_id)
        if row is None:
            return False
        row["title"] = title
        return True


class _Messages:
    def __init__(self, store):
        self._store = store

    def clear_compression_cooldown(self, session_id):
        row = self._store._rows.get(session_id)
        if row is not None:
            row["compression_failure_error"] = None
            row["compression_failure_cooldown_until"] = None


class _Lineage:
    def __init__(self, store):
        self._store = store

    def set_compression_fallback_streak(self, session_id, value):
        row = self._store._rows.get(session_id)
        if row is not None:
            row["compression_fallback_streak"] = max(0, int(value))

    def set_compression_ineffective_count(self, session_id, value):
        row = self._store._rows.get(session_id)
        if row is not None:
            row["compression_ineffective_count"] = max(0, int(value))


# --------------------------------------------------------------------------- #
# Server fixture
# --------------------------------------------------------------------------- #

@pytest.fixture
def running(tmp_path):
    srv = types.SimpleNamespace()
    srv.server = api_server.create_server(hscc_dir=str(tmp_path),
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


@pytest.fixture
def fake_profile(monkeypatch):
    """Install a fresh in-memory store behind BOTH route seams.

    The route now asks a read seam (list) and a read-write seam
    (retire/compact); both are pinned to ONE store so a mutation is visible
    to the next list, exactly as it is on a real profile.

    The route builds its query with the 1.0.2 names ``SessionQuery`` /
    ``SessionWindow`` / ``SessionOrder`` imported from
    ``persistence.conversation.sessions``; this hermetic leg stands them in
    with the contract-validating classes above (importing the real ones is
    what ``hermes_gap`` gates other tests for). The injection only fills a
    gap — a real ``persistence`` already importable in this process is left
    untouched because the route resolves through the module object — and the
    gap is closed again at teardown so no sibling test sees it.
    """
    store = _FakeStore()
    ensured = []
    monkeypatch.setattr(routes_sessions, "_backing_open_profile_store",
                        lambda profile: store)
    monkeypatch.setattr(routes_sessions, "_backing_open_rw_store",
                        lambda profile: store)
    monkeypatch.setattr(routes_sessions, "_backing_ensure_threshold",
                        lambda profile: ensured.append(profile) or {})

    class _SessionOrder:
        LAST_ACTIVE = "SessionOrder.LAST_ACTIVE"
        STARTED_AT = "SessionOrder.STARTED_AT"

    injected = []
    for name in ("persistence", "persistence.conversation",
                 "persistence.conversation.sessions"):
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)
            injected.append(name)
    sys.modules["persistence.conversation.sessions"].SessionQuery = \
        _StrictQuery
    sys.modules["persistence.conversation.sessions"].SessionWindow = \
        _StrictWindow
    sys.modules["persistence.conversation.sessions"].SessionOrder = \
        _SessionOrder
    store.ensured = ensured
    try:
        yield store
    finally:
        for name in injected:
            del sys.modules[name]


def _request(running, token, method, path, body=None, timeout=5):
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
# GET /v1/sessions — list
# --------------------------------------------------------------------------- #

def test_list_sessions_reports_counts_tokens_headroom(running, token, fake_profile):
    fake_profile.seed(id="s1", title="hscc", message_count=12,
                      input_tokens=5000, output_tokens=2000,
                      cache_read_tokens=300, cache_write_tokens=100,
                      reasoning_tokens=900, model="m1")
    status, payload = _request(running, token, "GET", "/v1/sessions?profile=hscc-orch")
    assert status == 200
    assert payload["profile"] == "hscc-orch"
    assert payload["count"] == 1
    s = payload["sessions"][0]
    assert s["id"] == "s1"
    assert s["title"] == "hscc"
    assert s["message_count"] == 12
    assert s["input_tokens"] == 5000
    assert s["output_tokens"] == 2000
    # total_tokens = input+output+cache_read+cache_write+reasoning
    assert s["total_tokens"] == 5000 + 2000 + 300 + 100 + 900
    # compaction headroom = context_window - threshold_tokens (stable guarantee)
    assert s["context_window"] > s["threshold_tokens"]
    assert s["compaction_headroom"] == s["context_window"] - s["threshold_tokens"]


def test_list_hides_children_and_archived_orders_newest(running, token, fake_profile):
    fake_profile.seed(id="root", title="hscc", started_at=100.0)
    fake_profile.seed(id="child", title=None, parent_session_id="root",
                      started_at=200.0)  # sub-agent run -> hidden
    fake_profile.seed(id="old", title="hscc", started_at=50.0)
    fake_profile.seed(id="arch", title="hscc", started_at=300.0, archived=1)
    status, payload = _request(running, token, "GET",
                               "/v1/sessions?profile=hscc-orch")
    assert status == 200
    ids = [s["id"] for s in payload["sessions"]]
    assert "child" not in ids       # sub-agent runs are not surfaced
    assert "arch" not in ids        # archived is not surfaced
    assert ids == ["root", "old"]   # newest first


def test_list_never_flags_bloat_on_size_alone(running, token, fake_profile):
    """A LARGE session is not bloated — size is not a positive signal."""
    fake_profile.seed(id="big", title="hscc", message_count=5000,
                      input_tokens=900_000_000, output_tokens=1_000_000)
    status, payload = _request(running, token, "GET",
                               "/v1/sessions?profile=hscc-orch")
    assert status == 200
    s = payload["sessions"][0]
    assert s["id"] == "big"
    assert s["bloated"] is False
    assert s["reason"] == ""


def test_list_flags_bloat_on_failure_evidence(running, token, fake_profile):
    fake_profile.seed(id="failing", title="hscc", message_count=80,
                      input_tokens=70_000,
                      compression_failure_error="model context exceeded")
    status, payload = _request(running, token, "GET",
                               "/v1/sessions?profile=hscc-orch")
    assert payload["sessions"][0]["bloated"] is True
    assert payload["sessions"][0]["reason"]


def test_list_missing_profile_400(running, token):
    status, payload = _request(running, token, "GET", "/v1/sessions")
    assert status == 400
    assert payload["error"]["code"] == "bad_request"
    assert "profile" in payload["error"]["message"]


def test_list_unreachable_profile_200_empty(running, token, monkeypatch):
    monkeypatch.setattr(routes_sessions, "_backing_open_profile_store",
                        lambda profile: None)
    status, payload = _request(running, token, "GET",
                               "/v1/sessions?profile=nope")
    assert status == 200
    assert payload["sessions"] == []


def test_list_auth_401(running):
    status, _ = _request(running, None, "GET",
                         "/v1/sessions?profile=hscc-orch")
    assert status == 401


# --------------------------------------------------------------------------- #
# POST retire / compact — confirm gate
# --------------------------------------------------------------------------- #

def test_retire_requires_confirm(running, token, fake_profile):
    sid = fake_profile.seed(id="s1", title="hscc", message_count=99,
                            input_tokens=50_000,
                            compression_failure_error="context exceeded")
    status, payload = _request(running, token, "POST",
                               f"/v1/sessions/{sid}/retire",
                               body={"profile": "hscc-orch"})
    assert status == 409
    assert payload["error"]["code"] == "confirm_required"
    # nothing changed
    assert fake_profile.get_session(sid)["title"] == "hscc"


def test_compact_requires_confirm(running, token, fake_profile):
    sid = fake_profile.seed(id="s1", title="hscc", message_count=99,
                            compression_failure_error="context exceeded",
                            compression_fallback_streak=3,
                            compression_ineffective_count=2)
    status, payload = _request(running, token, "POST",
                               f"/v1/sessions/{sid}/compact",
                               body={"profile": "hscc-orch"})
    assert status == 409
    assert payload["error"]["code"] == "confirm_required"
    row = fake_profile.get_session(sid)
    assert row["compression_failure_error"] == "context exceeded"  # intact


def test_retire_requires_profile_in_body(running, token, fake_profile):
    sid = fake_profile.seed(id="s1", title="hscc")
    status, payload = _request(running, token, "POST",
                               f"/v1/sessions/{sid}/retire",
                               body={"confirm": True})
    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_retire_unknown_session_404(running, token, fake_profile):
    status, payload = _request(running, token, "POST",
                               "/v1/sessions/nope/retire",
                               body={"profile": "hscc-orch", "confirm": True})
    assert status == 404
    assert payload["error"]["code"] == "not_found"


def test_retire_non_destructive_by_id(running, token, fake_profile):
    sid = fake_profile.seed(id="s1", title="hscc", message_count=250,
                            input_tokens=40_000,
                            compression_failure_error="context exceeded")
    status, payload = _request(running, token, "POST",
                               f"/v1/sessions/{sid}/retire",
                               body={"profile": "hscc-orch", "confirm": True})
    assert status == 200
    assert payload["session_id"] == sid
    assert payload["previous_title"] == "hscc"
    # history kept: same id, same rows, retitled
    row = fake_profile.get_session(sid)
    assert row["id"] == sid
    assert row["message_count"] == 250              # intact
    assert row["title"].startswith("hscc-retired-") # retired out of the live set
    assert payload["retired_title"] == row["title"]


def test_compact_keeps_session_and_clears_failure_latch(running, token, fake_profile):
    sid = fake_profile.seed(id="s1", title="hscc", message_count=250,
                            input_tokens=40_000,
                            compression_failure_error="context exceeded",
                            compression_fallback_streak=3,
                            compression_ineffective_count=2)
    status, payload = _request(running, token, "POST",
                               f"/v1/sessions/{sid}/compact",
                               body={"profile": "hscc-orch", "confirm": True})
    assert status == 200
    assert payload["session_id"] == sid
    assert payload["title"] == "hscc"
    # continuity preserved: same session, still live
    row = fake_profile.get_session(sid)
    assert row["id"] == sid
    assert row["title"] == "hscc"
    assert row["message_count"] == 250
    # failure latch cleared -> native compaction re-armed
    assert row["compression_failure_error"] is None
    assert row["compression_fallback_streak"] == 0
    assert row["compression_ineffective_count"] == 0
    # threshold was re-ensured
    assert fake_profile.ensured == ["hscc-orch"]


def test_retire_auth_401(running):
    status, _ = _request(running, None, "POST",
                         "/v1/sessions/s1/retire",
                         body={"profile": "hscc-orch", "confirm": True})
    assert status == 401
