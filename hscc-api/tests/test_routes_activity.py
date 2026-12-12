"""Unit tests for hscc-api live agent activity feed (routes_activity.py).

Card t_308fce41: "iOS + api: live agent activity feed". A flight recorder
across the fleet — who is running, which tool they just called, on which
card; tap a line to trace.

The suite is hermetic: the running-card source and each profile's store are
faked, and ``_backing_running_tasks`` / ``_backing_open_profile_db`` are
monkeypatched so no test reads the live kanban board or a live Hermes
state.db. The store fake exposes EXACTLY the public surface the module
reads (``sessions.list_recent_sessions`` + ``messages.read_transcript``,
rows carrying ``as_wire_row()``) — the same shape the 1.0.2 assembly handle
serves — so a private-attribute reintroduction cannot pass by faking it.
Handlers are driven over real loopback HTTP (port 0) so auth + the route
dispatcher are exercised end-to-end.

One test stands up a REAL 1.0.2 store in a temp dir (capability-skip via
``hermes_gap`` when this interpreter lacks the runtime) and runs the
UNPATCHED ``_backing_open_profile_db`` + ``_recent_tool_calls`` against it —
the acceptance read for the 1.0.2 port (t_a7188485): a seeded session yields
a populated tool-call feed through the public door only.

Coverage required by the card (plus the port's regression pair):
  * GET /v1/activity/feed returns running-card entries ("running" kind) for
    every running card, even a profile with no tool calls in the window;
  * a running profile's recent tool calls appear as "tool_call" entries tied
    to its card (tool name parsed from tool_calls JSON function.name and the
    tool_name column), newest first, limit-respecting;
  * profiles with no state.db degrade gracefully (no crash, still listed as
    running);
  * limit validation (bad / negative -> 400; cap at 200);
  * speak present + no agents running -> honest empty feed;
  * auth enforced (401) on the endpoint;
  * t_a7188485: an opener that RAISES degrades that profile's rows, never a
    500 — the running rows survive;
  * t_a7188485: the real-store read returns the seeded tool calls (the old
    ``_conn`` path AttributeError'd and degraded to an empty feed).

The two fake-reader feed-CONTENT cases (tool_call tied to card, tool-name
shortening) are gated by ``require_hermes_persistence_doors`` (t_b66740cd):
the fake stands in for the store only — production builds its scan requests
from the real 1.0.2 request types, so those cases RUN on the hermes venv and
SKIP, with the import error itself, on the thin sibling.
"""
import json
import threading
import types

import pytest

import api_server
import routes_activity
from hermes_gap import require_hermes_persistence_doors, require_hermes_state


# --------------------------------------------------------------------------- #
# Store fake — exactly the public surface routes_activity reads
# --------------------------------------------------------------------------- #

class _FakeRow:
    """A stored transcript row: the fake's ``read_transcript`` yields these."""

    def __init__(self, **wire):
        self._wire = wire

    def as_wire_row(self):
        return dict(self._wire)


class _FakeStoreReader:
    """A profile's store, exposing ONLY what the feed reads.

    Mirrors the 1.0.2 assembly reader handle for this module's needs:
    ``sessions.list_recent_sessions(RecentBrowseQuery)`` -> entries with a
    ``session_id``, and ``messages.read_transcript(sid, TranscriptRead)`` ->
    rows with ``as_wire_row()``. Honours the request's ``latest``/``limit``
    so a broken paging call would bite. ``closed`` lets tests assert the
    adapter's close() actually ran (no leaked reader).
    """

    def __init__(self):
        self.closed = False
        self.read_calls = []
        self._sessions = {}   # session_id -> list of _FakeRow, oldest first
        self._order = []      # session ids, newest session first
        self._next_id = 1

    def add_session(self, session_id):
        self._sessions[session_id] = []
        self._order.append(session_id)
        return session_id

    def seed(self, session_id, *, role="assistant", tool_name=None,
             tool_calls=None, timestamp=1000.0):
        row_id = self._next_id
        self._next_id += 1
        self._sessions[session_id].append(_FakeRow(
            id=row_id, session_id=session_id, role=role, content="x",
            tool_name=tool_name, tool_calls=tool_calls,
            timestamp=float(timestamp)))

    @property
    def sessions(self):
        return types.SimpleNamespace(
            list_recent_sessions=lambda _query: [
                types.SimpleNamespace(session_id=sid) for sid in self._order])

    @property
    def messages(self):
        return types.SimpleNamespace(read_transcript=self._read)

    def _read(self, session_id, request):
        self.read_calls.append((session_id, request))
        rows = list(self._sessions.get(session_id, []))
        if getattr(request, "latest", False):
            limit = getattr(request, "limit", None)
            if limit is not None:
                rows = rows[-limit:]
        return rows

    def close(self):
        self.closed = True


def _fake_store_with_tools(*rows, session_id="sid1"):
    """A _FakeStoreReader pre-seeded with the given assistant messages."""
    reader = _FakeStoreReader()
    reader.add_session(session_id)
    for kw in rows:
        reader.seed(session_id, **kw)
    return reader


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
def fake_backing(monkeypatch):
    """Install fake running-cards + per-profile state.db seams.

    ``tasks`` is the running-card list the endpoint should see; ``dbs`` maps
    profile name -> _FakeStoreReader (or None to simulate an unresolvable
    profile's state.db).
    """
    state = types.SimpleNamespace(tasks=[], dbs={})

    monkeypatch.setattr(routes_activity, "_backing_running_tasks",
                        lambda: {"boards": ["hscc"], "tasks": state.tasks,
                                 "errors": [], "count": len(state.tasks)})
    monkeypatch.setattr(routes_activity, "_backing_open_profile_db",
                        lambda profile, read_only=True: state.dbs.get(profile))

    state.set_tasks = lambda tasks_: setattr(state, "tasks", tasks_)
    state.set_db = lambda profile, db: state.dbs.__setitem__(profile, db)
    return state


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


_A_CARD = {
    "board": "hscc",
    "id": "t_abc",
    "title": "build the widget",
    "assignee": "ios-engineer",
    "status": "running",
    "pid": 1234,
    "host_local": True,
    "started_at": "2026-08-29T10:00:00+00:00",
}

# Two more running cards (distinct assignees) for feed-saturation tests.
_B_CARD = {
    "board": "hscc",
    "id": "t_def",
    "title": "fix the API",
    "assignee": "backend-engineer",
    "status": "running",
    "pid": 2345,
    "host_local": True,
    "started_at": "2026-08-29T11:00:00+00:00",
}

_C_CARD = {
    "board": "hscc",
    "id": "t_ghi",
    "title": "tune the cluster",
    "assignee": "orchestrator",
    "status": "running",
    "pid": 3456,
    "host_local": False,
    "started_at": "2026-08-29T12:00:00+00:00",
}


# --------------------------------------------------------------------------- #
# GET /v1/activity/feed
# --------------------------------------------------------------------------- #

def test_feed_shows_running_card_with_no_tool_calls(running, token, fake_backing):
    fake_backing.set_tasks([_A_CARD])
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    assert status == 200
    assert payload["running_count"] == 1
    assert payload["count"] == 1
    assert payload["profiles"] == ["ios-engineer"]
    e = payload["entries"][0]
    assert e["kind"] == "running"
    assert e["profile"] == "ios-engineer"
    assert e["card_id"] == "t_abc"
    assert e["card_title"] == "build the widget"
    assert e["tool"] is None
    assert "speak" in payload


def test_feed_tool_call_tied_to_card(running, token, fake_backing):
    # The fake store stands in for the reader, but production
    # ``_recent_tool_calls`` still builds its requests from the REAL 1.0.2
    # types (``TranscriptRead`` / ``RecentBrowseQuery``); on a thin
    # interpreter that import raises inside the call and the feed degrades
    # to zero tool rows, so this content assertion is unrunnable there
    # (t_b66740cd — the two CI reds were exactly this).
    require_hermes_persistence_doors()
    fake_backing.set_tasks([_A_CARD])
    reader = _fake_store_with_tools(
        dict(tool_name="terminal", timestamp=2000.0),
        dict(tool_name=None,
             tool_calls=[{"function": {"name": "kanban_show"}}],
             timestamp=1900.0),
    )
    fake_backing.set_db("ios-engineer", reader)
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    assert status == 200
    kinds = [e["kind"] for e in payload["entries"]]
    assert "tool_call" in kinds
    # The tool_call entries are tied to the running card.
    tc = [e for e in payload["entries"] if e["kind"] == "tool_call"]
    assert tc[0]["card_id"] == "t_abc"
    assert tc[0]["card_title"] == "build the widget"
    assert tc[0]["session_id"] == "sid1"
    # Newest first: the timestamp-2000 tool call leads the tool_call group.
    tool_names = [e["tool"] for e in tc]
    assert tool_names[0] == "terminal"       # tool_name column wins
    assert tool_names[1] == "kanban_show"    # parsed from tool_calls JSON
    # speak is present and meaningful.
    assert payload["speak"]


def test_feed_tool_name_from_tool_calls_json_shortens_namespace(running, token,
                                                                fake_backing):
    # Same posture as test_feed_tool_call_tied_to_card (t_b66740cd).
    require_hermes_persistence_doors()
    fake_backing.set_tasks([_A_CARD])
    reader = _fake_store_with_tools(
        dict(tool_calls=[{"function": {"name": "and_this_is_a_very.long.namespace"}}],
             timestamp=2000.0),
    )
    fake_backing.set_db("ios-engineer", reader)
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    tc = [e for e in payload["entries"] if e["kind"] == "tool_call"]
    assert tc[0]["tool"] == "and_this_is_a_very"  # dotted names reduced to head


def test_feed_profile_without_state_db_still_shows_running(running, token,
                                                           fake_backing):
    """An unresolvable profile's state.db must not drop its running row."""
    fake_backing.set_tasks([_A_CARD])
    fake_backing.set_db("ios-engineer", None)  # no state.db
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    assert status == 200
    assert payload["running_count"] == 1
    assert payload["count"] == 1
    assert payload["entries"][0]["kind"] == "running"


def test_feed_opener_failure_degrades_not_500(running, token, fake_backing,
                                              monkeypatch):
    """t_a7188485: an opener that RAISES drops that profile's rows only.

    The route's contract is degrade-to-honest-200; a store that cannot open
    must neither crash the feed nor drop the running row it is attached to.
    """
    fake_backing.set_tasks([_A_CARD])

    def _boom(profile, read_only=True):
        raise RuntimeError("store gone")

    monkeypatch.setattr(routes_activity, "_backing_open_profile_db", _boom)
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    assert status == 200
    assert payload["running_count"] == 1
    assert payload["entries"][0]["kind"] == "running"


def test_feed_empty_when_no_one_running(running, token, fake_backing):
    fake_backing.set_tasks([])
    status, payload = _request(running, token, "GET", "/v1/activity/feed")
    assert status == 200
    assert payload["running_count"] == 0
    assert payload["count"] == 0
    assert payload["entries"] == []
    assert payload["speak"] == "No agents currently running."


def test_feed_limit_caps_entries(running, token, fake_backing):
    fake_backing.set_tasks([_A_CARD])
    reader = _fake_store_with_tools(
        *[dict(tool_name=f"tool_{i}", timestamp=float(1000 + i))
          for i in range(10)],
    )
    fake_backing.set_db("ios-engineer", reader)
    status, payload = _request(running, token, "GET",
                               "/v1/activity/feed?limit=3")
    assert status == 200
    # `limit` caps TOOL-CALL entries only; the single running row is always
    # present, so count = 1 running + <=3 tool = <= 4.
    assert payload["count"] <= 4
    assert len(payload["entries"]) <= 4
    assert len([e for e in payload["entries"] if e["kind"] == "running"]) == 1


def test_feed_running_rows_survive_limit_cap(running, token, fake_backing):
    """A saturated timeline must not truncate running rows.

    Regression for the on-screen count disagreement: ``speak``/``running_count``
    count all running tasks, so if ``limit`` could drop the "running" rows the
    operator would see a header claiming "N running tasks" next to a list with
    fewer (or zero) Running badges. Every running row must always be present.
    """
    # 3 running cards; each profile floods the timeline with tool calls so the
    # cap would previously have pushed all running rows off the page.
    cards = [_A_CARD, _B_CARD, _C_CARD]
    fake_backing.set_tasks(cards)
    for card in cards:
        reader = _fake_store_with_tools(
            *[dict(tool_name=f"tool_{i}", timestamp=float(1000 + i))
              for i in range(20)],
            session_id=f"sid_{card['assignee']}",
        )
        fake_backing.set_db(card["assignee"], reader)
    status, payload = _request(running, token, "GET",
                               "/v1/activity/feed?limit=10")
    assert status == 200
    visible_running = [e for e in payload["entries"] if e["kind"] == "running"]
    # Every running card's row is present, so running_count never over-states
    # what the operator actually sees.
    assert len(visible_running) == payload["running_count"] == 3


def test_feed_limit_bad_400(running, token, fake_backing):
    status, payload = _request(running, token, "GET",
                               "/v1/activity/feed?limit=abc")
    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_feed_limit_negative_400(running, token, fake_backing):
    status, payload = _request(running, token, "GET",
                               "/v1/activity/feed?limit=-5")
    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_feed_auth_401(running):
    status, _ = _request(running, None, "GET", "/v1/activity/feed")
    assert status == 401


def test_feed_closes_profile_dbs(running, token, fake_backing):
    """The feed must not leak a reader: every opened profile store is closed."""
    fake_backing.set_tasks([_A_CARD])
    reader = _fake_store_with_tools(dict(tool_name="terminal",
                                         timestamp=1000.0))
    fake_backing.set_db("ios-engineer", reader)
    _request(running, token, "GET", "/v1/activity/feed")
    assert reader.closed is True


# --------------------------------------------------------------------------- #
# Real 1.0.2 store — the port's acceptance read (temp state only)
# --------------------------------------------------------------------------- #

def test_feed_real_store_populates_tool_calls(tmp_path, monkeypatch):
    """The seeded session surfaces through the PUBLIC door, end to end.

    The old path executed private SQL on the session connection — on 1.0.2
    the ``__getattr__`` fence raised AttributeError and the route silently
    degraded to an empty tool-call feed. Here NOTHING is patched except the
    profile resolver (to a temp ``state.db``):
    ``_backing_open_profile_db`` really enters ``open_persistence_reader``
    under its ExitStack and ``_recent_tool_calls`` really reads
    ``sessions.list_recent_sessions`` + ``messages.read_transcript``.
    """
    require_hermes_state()
    state_db = tmp_path / "state.db"
    session_id = "20261212_activity_aaa"

    # Seed the session row through the compat context (same posture as the
    # gateway suite), then the rows through the public write door.
    from hermes_state import SessionDB
    with SessionDB(db_path=state_db) as db:
        db.create_session(session_id, source="cli",
                          model="worker-model", profile_name="tmp-profile")
        db.set_session_title(session_id, "activity-seed")

    from persistence.conversation.messages import NewMessage
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.messages.append_batch(session_id, [
            NewMessage.from_live({"role": "assistant", "content": "calling",
                                  "tool_name": "terminal",
                                  "timestamp": 1700000000.0}),
            NewMessage.from_live({"role": "assistant", "content": "next",
                                  "tool_calls": [
                                      {"function": {"name": "kanban_show"}}],
                                  "timestamp": 1700000001.0}),
            NewMessage.from_live({"role": "user", "content": "no tool here",
                                  "timestamp": 1700000002.0}),
        ])

    monkeypatch.setattr(routes_activity, "_backing_resolve_state_db",
                        lambda profile: state_db)
    reader = routes_activity._backing_open_profile_db("tmp-profile",
                                                      read_only=True)
    assert reader is not None
    try:
        rows = routes_activity._recent_tool_calls(reader, "tmp-profile", 50)
    finally:
        reader.close()

    tools = [routes_activity._tool_name_from_row(r) for r in rows]
    assert "terminal" in tools
    assert "kanban_show" in tools
    # The user row carried no tool and never enters the feed.
    assert all(r["role"] == "assistant" for r in rows)
    # Newest-first raw feed: the higher row id leads.
    assert rows == sorted(rows, key=lambda r: r["id"], reverse=True)
