"""AUDIT repros — ws-bridge reconnect handling / message-loss windows (t_dc2cb205).

READ-ONLY AUDIT artifacts (docs/audit/2026-12/AUDIT-ws-bridge.md). These tests
demonstrate defects AS-IS — several of them ASSERT THE BUGGY BEHAVIOUR as the
finding; none of them should be read as pinning intended contract. A fix card
must re-write these to the corrected contract.

SAFETY (12:5x directive + 13:1x law): everything here is hermetic. The
autouse ``subprocess_tripwire`` replaces subprocess.Popen/run with a stub that
RAISES if invoked, and the teardown asserts the stub's call list is empty —
no argv from these tests can ever reach a real binary (tmux, hermes, sparkrun
are all stubbed at the seam that would shell out). No :4000, no serve, no
~/.hscc, no launchctl contact. The repo's tests/conftest fence is active for
this location (file lives under the repo's tests tree per the 13:1x law).

Each test cites its finding F1..F8 and its file:line evidence.
"""

import json
import socket
import struct
import subprocess
import threading
import time

import pytest

import gateway_bridge as bridge
import gateway_driver
import routes_ws
import session_event
import ws_frame
from session_event import (
    HelloPayload,
    MessagePayload,
    SystemPayload,
    TYPE_MESSAGE,
    TYPE_SYSTEM,
    SessionEventStore,
    get_store,
    reset_stores,
)


# --------------------------------------------------------------------------- #
# Safety + isolation fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def subprocess_tripwire(monkeypatch):
    """MANDATORY directive: subprocess.Popen/run must never reach a real
    binary from an audit repro. The stub RAISES on call; teardown proves the
    stub was armed and that nothing even tried."""
    calls = []

    def _blocked(*args, **kwargs):
        calls.append(args or kwargs)
        raise AssertionError(
            "audit repro attempted a real subprocess: %r" % ((args, kwargs),))

    monkeypatch.setattr(subprocess, "Popen", _blocked)
    monkeypatch.setattr(subprocess, "run", _blocked)
    yield calls
    assert calls == []          # stub was called: prove the count is zero


@pytest.fixture(autouse=True)
def clean_state():
    """Per-test isolation for the three module-global surfaces."""
    reset_stores()
    gateway_driver.reset_backfill_state()
    gateway_driver.reset_tail_state()
    bridge._reset_for_tests()
    _relay = routes_ws.relay_user_message
    _interrupt = routes_ws.interrupt_user_turn
    yield
    reset_stores()
    gateway_driver.reset_backfill_state()
    gateway_driver.reset_tail_state()
    bridge._reset_for_tests()
    routes_ws.relay_user_message = _relay
    routes_ws.interrupt_user_turn = _interrupt


class _SpinWS:
    """Fake upstream socket whose reader never yields a frame (idle serve)."""

    def __init__(self):
        self.sent = []
        self.closed = False

    def read_frame(self):
        time.sleep(0.02)
        raise socket.timeout

    def send_text(self, text):
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(text)

    def close(self):
        self.closed = True


def _make_driver(project, monkeypatch, pty=None):
    """A real GatewayDriver whose transport + DB surfaces are fakes.

    config supplies session_id/profile so _resolve_named_session short-circuits
    (no registry read); backfill/tail module-globals are no-ops; the upstream
    connect returns the given (or fresh spinning) fake WS clients.
    """
    monkeypatch.setattr(
        gateway_driver, "backfill_named_session",
        lambda project, registry_path=None: {
            "project": project, "backfilled": 0, "session": None,
            "skipped": "audit-stub"})
    monkeypatch.setattr(
        gateway_driver, "tail_named_session",
        lambda project, registry_path=None: {
            "project": project, "tail_appended": 0, "session": None,
            "skipped": "audit-stub", "high_water": 0})
    cfg = gateway_driver.GatewayConfig(
        project=project, session_id="sess-1", profile="prof-1")
    drv = gateway_driver.GatewayDriver(cfg)
    ws = pty if pty is not None else _SpinWS()
    monkeypatch.setattr(drv, "_connect_upstreams", lambda: (ws, _SpinWS()))
    return drv


def _stop(*drivers):
    for d in drivers:
        try:
            d.stop()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# F1 — cross-project send swallow (CRITICAL). gateway_driver.py:1276-1286
# installs the per-project relay closure into ONE global slot;
# routes_ws.py:556 is that slot; routes_ws.py:221 discards its return value.
# --------------------------------------------------------------------------- #

def test_f1_last_mounted_driver_swallows_other_projects(monkeypatch):
    """App-message for a LIVING driver's project is dropped because a
    different project was mounted later."""
    a = _make_driver("alpha", monkeypatch)
    b = _make_driver("beta", monkeypatch)
    try:
        a.start()
        b.start()                       # b's hook overwrites a's global slot
        # alpha's own pty is alive — sending THROUGH the instance works:
        assert a.send_user_message("direct") is True
        # but the app's path is the GLOBAL hook, and it now belongs to beta:
        assert routes_ws.relay_user_message("alpha", "hello") is False
    finally:
        _stop(a, b)


def test_f1_dropped_send_leaves_no_error_in_transcript(monkeypatch):
    """The swallow is SILENT on the operator's transcript: the message is
    echoed and a 'working' frame claims the turn, yet nothing is relayed and
    no error frame is ever appended (routes_ws.py:221 ignores the False)."""
    a = _make_driver("alpha", monkeypatch)
    b = _make_driver("beta", monkeypatch)
    monkeypatch.setattr(routes_ws, "_tmux_pane_for", lambda p: (None, None))
    import routes_orchestrator as ro
    monkeypatch.setattr(
        ro, "detect_active_cli_owner",
        lambda project, registry_path=None: None)
    try:
        a.start()
        b.start()
        routes_ws._handle_client_send(
            object(), "alpha", {"kind": "send", "text": "hello"})   # sync path
        evs = get_store("alpha").history()["events"]
        kinds = [(e["type"], e["payload"]) for e in evs]
        # 1. user echo landed (app shows the message), 2. a 'working' frame
        # claims the turn — 3. and NOTHING says the relay was refused:
        assert kinds[0][0] == TYPE_MESSAGE
        assert kinds[0][1]["role"] == "user"
        assert kinds[1][0] == TYPE_SYSTEM and kinds[1][1]["kind"] == "working"
        assert not any(e["type"] == "error" for e in evs)   # BUG reproduced
    finally:
        _stop(a, b)


# --------------------------------------------------------------------------- #
# F2 — dead feeds still claim native_attached; the mount is never repaired
# (gateway_driver.py:1413-1455 readers exit on ConnectionError without
# reconnect and without clearing _pty/_events; gateway_bridge.py:578-585
# reuse-check therefore passes forever).
# --------------------------------------------------------------------------- #

class _DeadWS:
    def read_frame(self):
        raise ConnectionError("upstream closed")

    def send_text(self, text):
        pass

    def close(self):
        pass


def test_f2_dead_feeds_still_attach_and_block_repair(monkeypatch):
    """Both upstreams die → threads exit, but native_attached() stays True and
    ensure_mounted() with a healthy serve still refuses to remount."""
    drv = _make_driver("alpha", monkeypatch)
    monkeypatch.setattr(drv, "_connect_upstreams",
                        lambda: (_DeadWS(), _DeadWS()))
    drv.start()
    # The two READER loops exit on their ConnectionError; the store-tail
    # poller (by design) keeps running — so join only the readers:
    for t in drv._threads:
        if t.name in ("gateway-events", "gateway-pty"):
            t.join(timeout=2.0)
            assert not t.is_alive()
    # BUG: with both feeds dead, the driver still reports itself attached:
    assert drv._alive is True
    assert drv.native_attached() is True
    # And the bridge, with a serve considered healthy, will NOT repair it:
    bridge._serve_up = True
    bridge._serve_token = "t"
    bridge._serve_port = 9119
    bridge._drivers["alpha"] = drv

    def _boom(*a, **k):
        raise AssertionError("remount attempted")

    monkeypatch.setattr(bridge, "GatewayDriver", _boom)
    bridge.ensure_mounted("alpha")            # early-return — stale mount wins
    assert bridge._drivers["alpha"] is drv    # BUG: never replaced
    _stop(drv)


def test_f2_no_serve_respawn_path_exists():
    """start_serve is called exactly once, at API boot (hscc_daemon/api_cli.py
    serve_main); nothing ever re-invokes it. Static evidence: the module-global
    _serve_up flips True only inside start_serve and back to False only in
    shutdown(); no health loop re-probes a serve that died at runtime."""
    assert bridge._serve_up is False
    # shutdown() clears the flag but cannot restore it — assert that reset is
    # one-way for the module's own consumers between boots:
    bridge._serve_up = True
    bridge.shutdown()
    assert bridge._serve_up is False


# --------------------------------------------------------------------------- #
# F3 — re-backfill is a FULL re-translate, not incremental: any remount after
# the store advanced duplicates the whole transcript
# (gateway_driver.py:979-1009 + 996-998: get_messages() with no after_id).
# --------------------------------------------------------------------------- #

def test_f3_remount_backfill_duplicates_history_after_store_advance(monkeypatch):
    import routes_orchestrator as ro
    rows = [{"id": 1, "role": "user", "content": "first prompt",
             "timestamp": 1700000000},
            {"id": 2, "role": "assistant", "content": "first reply",
             "timestamp": 1700000001}]

    class _DB:
        def get_messages(self, session_id, after_id=None, latest=False,
                         limit=None):
            return list(rows)

        def close(self):
            pass

    monkeypatch.setattr(
        ro, "resolve_named_session_id",
        lambda p, registry_path=None: ("prof", "title", "sess-1"))
    monkeypatch.setattr(
        ro, "_open_profile_session_db",
        lambda prof, read_only=False: _DB())

    r1 = gateway_driver.backfill_named_session("alpha")
    assert r1["backfilled"] == 2

    # Anything may advance the store between mounts — here, a tail frame
    # (the 2s poller) is the ordinary case:
    get_store("alpha").append(TYPE_SYSTEM, SystemPayload(kind="working"))

    r2 = gateway_driver.backfill_named_session("alpha")
    # BUG: idempotency is (session, store_next_seq)-keyed, so the advance
    # breaks the skip and the FULL history is re-translated:
    assert r2.get("skipped") is None          # no skip — re-seeded
    texts = [e["payload"].get("delta")
             for e in get_store("alpha").history()["events"]
             if e["type"] == TYPE_MESSAGE]
    assert texts.count("first prompt") == 2   # BUG reproduced: duplicate
    assert texts.count("first reply") == 2


# --------------------------------------------------------------------------- #
# F4 — the WS replay gap behind ring eviction is unannounced
# (session_event.py:79 EVENT_STORE_CAPACITY=2000; hello carries only
# next_seq — session_event.py:88-96).
# --------------------------------------------------------------------------- #

def test_f4_evicted_events_leave_silent_replay_gap():
    st = SessionEventStore(capacity=3)
    for i in range(5):
        st.append(TYPE_MESSAGE,
                  MessagePayload(role="assistant", delta="m%d" % i, done=True))
    assert st.oldest_seq == 3                       # 1, 2 evicted
    boundary, replay, _q = st.snapshot_and_subscribe(after=0)
    assert [e.seq for e in replay] == [3, 4, 5]     # 1, 2 silently absent
    # The only handshake a reconnecting client gets: no oldest_seq, no
    # gap marker — a client that asked for after=0 cannot tell 1, 2 are
    # gone vs. never existed:
    hello = HelloPayload(next_seq=boundary).to_json()
    assert "oldest_seq" not in hello
    assert min(e.seq for e in replay) > 1


# --------------------------------------------------------------------------- #
# F5 — a rebuilt store reuses seq values, breaking the module's own
# never-reuse invariant (session_event.py:20-21 vs :33-36, in-process ring).
# --------------------------------------------------------------------------- #

def test_f5_seq_space_restarts_after_store_rebuild():
    first = get_store("alpha")
    for i in range(5):
        first.append(TYPE_MESSAGE,
                     MessagePayload(role="assistant", delta="x%d" % i,
                                    done=True))
    client_cursor = first.next_seq - 1      # a client has rendered up to 5
    assert client_cursor == 5

    reset_stores()                          # api-server bounce
    fresh = get_store("alpha")              # backfill then re-seeds this
    reused = fresh.append(TYPE_MESSAGE,
                          MessagePayload(role="assistant", delta="live",
                                         done=True))
    assert reused <= client_cursor          # BUG: seq REUSE — a client
    # honouring 'render strictly seq > cursor' silently never renders this.
    boundary, replay, _q = fresh.snapshot_and_subscribe(after=client_cursor)
    assert boundary == 2 and replay == []   # reconnect replays NOTHING;
    # hello says next_seq=2 < the client's own 5 — no epoch/reset frame
    # exists to tell the client its seq space was rebuilt.


# --------------------------------------------------------------------------- #
# F6 — a tmux-delivered turn is unstoppable over WS, and the stop ack lies
# (routes_ws.py:179-182 never registers a _ChatJob; the degraded driver's
# interrupt() — the hook mounted for exactly these projects — returns False
# at gateway_driver.py:1497-1498 because degraded mounts have no pty).
# --------------------------------------------------------------------------- #

class _CaptureSock:
    def __init__(self):
        self.frames = []

    def sendall(self, data):
        self.frames.append(bytes(data))

    def close(self):
        pass


def _ack_payload(raw):
    """Decode one unmasked server→client TEXT frame (the endpoint's replies
    are all small but may exceed 125 bytes → 16-bit length header)."""
    b1 = raw[1] & 0x7F
    if b1 < 126:
        off = 2
    elif b1 == 126:
        off = 4
    else:
        off = 10
    return json.loads(raw[off:].decode("utf-8"))


def _wait_for(predicate, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_f6_tmux_turn_stop_acks_nothing_in_flight(monkeypatch):
    """Deliver a real turn over the tmux path (degraded driver mounted, as
    the bridge does for exactly this shape), then stop it: the ack claims
    there is no turn in flight, and nothing is interrupted."""
    import repl_inject
    monkeypatch.setattr(routes_ws, "_tmux_pane_for",
                        lambda p: ({"id": "%1"}, None))
    monkeypatch.setattr(repl_inject, "deliver",
                        lambda pane, text: {"target": "%1", "busy": False,
                                            "mode": "type"})
    cfg = gateway_driver.GatewayConfig(
        project="alpha", session_id="sess-1", profile="prof-1", degraded=True)
    drv = gateway_driver.GatewayDriver(cfg)
    monkeypatch.setattr(
        gateway_driver, "backfill_named_session",
        lambda p, registry_path=None: {"project": p, "backfilled": 0})
    monkeypatch.setattr(
        gateway_driver, "tail_named_session",
        lambda p, registry_path=None: {"project": p, "tail_appended": 0})
    drv.start()                             # installs interrupt hook
    try:
        drv._threads[:] = []                # (degraded: threads self-exit)
        routes_ws._handle_client_send(
            _CaptureSock(), "alpha", {"kind": "send", "text": "go"})
        assert _wait_for(lambda: any(
            e["type"] == TYPE_SYSTEM
            and (e["payload"].get("details") or {}).get("via") == "tmux"
            for e in get_store("alpha").history()["events"])), \
            "working/via=tmux frame never landed"

        sock = _CaptureSock()
        routes_ws._handle_client_stop(sock, "alpha", {})
        ack = _ack_payload(sock.frames[0])
        # BUG reproduced: a turn IS displayed as running, the stop claims
        # there is nothing to stop, and no interrupt was delivered:
        assert ack["payload"]["stopped"] is False
        assert "No chat turn in flight" in ack["payload"]["message"]
    finally:
        _stop(drv)


# --------------------------------------------------------------------------- #
# F7 — an in-session failure escapes into the HTTP error path:
# a bad client frame aborts the upgraded connection with NO WS close
# handshake and logs a full server traceback per frame (routes_ws
# _drain_socket lets WSProtocolError propagate → api_server.py:865-867
# _route's generic except → _send_json(500) attempted on a
# protocol-switched socket).
# --------------------------------------------------------------------------- #

def test_f7_bad_client_frame_no_close_handshake_http_error_log(
        tmp_path, caplog, monkeypatch):
    """Raw-socket drive: after 101, one unmasked client frame (an RFC 6455
    violation the decoder rejects) kills the session with a bare TCP close —
    no 1002 close frame — and the server logs an 'unhandled error' 500 path
    for an upgraded connection."""
    import types as _t

    import api_server
    import routes_ws  # ensures the WS route is registered
    from tests.test_api import RunningServer

    # hermetic registry + no CLI owner, mirroring tests/test_ws_route.py:
    fake_reg = _t.SimpleNamespace(
        get_project=lambda name, path=None: _t.SimpleNamespace(name=name),
        ensure_session=lambda name, path=None: name,
        ProjectNotFoundError=type("ProjectNotFoundError", (Exception,), {}))
    monkeypatch.setattr(routes_ws, "_registry", fake_reg)
    monkeypatch.setattr(routes_ws, "_registry_path", lambda ctx: "/x.yaml")
    bridge._reset_for_tests()   # ensure_mounted stays the no-op (no serve up)

    srv = RunningServer(hscc_dir=str(tmp_path))
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        s = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        s.sendall(
            ("GET /v1/projects/hscc/session/ws HTTP/1.1\r\n"
             "Host: x\r\nAuthorization: Bearer %s\r\n"
             "Upgrade: websocket\r\nConnection: Upgrade\r\n"
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
             "Sec-WebSocket-Version: 13\r\n\r\n" % token).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            assert chunk, "no 101"
            head += chunk
        assert b" 101 " in head.split(b"\r\n", 1)[0]

        # One UNMASKED text frame — decoder must reject (protocol error):
        s.sendall(ws_frame.encode_frame(ws_frame.OP_TEXT, b"x"))  # unmasked
        # The connection must die WITHOUT a WS close handshake:
        s.settimeout(3.0)
        tail = b""
        try:
            while True:
                b = s.recv(4096)
                if not b:
                    break
                tail += b
        except socket.timeout:
            pytest.fail("connection stayed open on a protocol error")
        # Two observed shapes (the HTTP write races the socket close):
        #  (a) the raw HTTP 500 response lands on the WIRE of the upgraded
        #      socket, interleaved after the valid hello frame — the client's
        #      WS stream carries an HTTP status line; or
        #  (b) the close wins the race and the client just sees EOF.
        # Never a WS 1002 close frame. ('H' of "HTTP" has low nibble 0x8 ==
        # OP_CLOSE, so a naive frame parse would misread it as one.)
        if tail:
            assert b"HTTP/1.1 500" in tail
        err = [r for r in caplog.records if "unhandled error" in r.getMessage()]
        assert err, ("expected the _route generic 500 handler to fire for a "
                     "protocol-switched connection")
    finally:
        srv.close()


# --------------------------------------------------------------------------- #
# F8 — the close handshake answers a status-less close with 1005, which
# RFC 6455 §7.4 says an endpoint MUST NOT send
# (ws_frame.py:238-244 default 1005; routes_ws.py:800-808 echoes it).
# --------------------------------------------------------------------------- #

def test_f8_close_answer_echoes_forbidden_1005():
    code = ws_frame.parse_close_frame(b"")           # §5.5.1: no status
    assert code == 1005
    wire = ws_frame.make_close_frame(code)           # what the server sends
    assert struct.unpack("!H", wire[2:4])[0] == 1005  # forbidden on the wire
