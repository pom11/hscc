"""AUDIT REPROS — ws-bridge reconnect handling / message-loss windows (t_dc2cb205).

Audit doc: docs/audit/2026-12/AUDIT-ws-bridge.md (findings are the reviewer's;
this file only holds the repros).

CONVENTION (reviewer 18:53): each repro asserts the CORRECT behaviour (the
law) and — while unfixed — carries @pytest.mark.xfail(strict=True,
reason="AUDIT t_dc2cb205 F<n>: ..."). They are red-by-design against the
buggy code — the fix pass deletes the marker. Premises and controls that
are already correct law (the direct instance send, the store's own
eviction/replay semantics, the 101 handshake, 1005 as a PARSED value)
stay asserted; each test is ordered so --runxfail stops at the inverted
bug assertion.

FIX PASS (t_5d79d74d, 2026-12-24): F1, F2, F3, F4, F7, F8 fixed and their
markers deleted (green). LEFT unfixed, markers stay: F5 (never-reuse seq
across process bounces needs a durable epoch watermark or a wire
epoch/reset field — design judgment) and F6 (stopping a tmux-delivered
turn needs a new tracking + interrupt subsystem — design judgment).

FIX PASS 2 (t_faad6df3, 2026-12-24): the LEFT serve-respawn half of F2
is fixed — a dead supervised chain is detected on the next mount touch,
re-spawned deliberately, and the mounts are torn down and re-established
natively (_respawn_serve, gateway_bridge.py); the two serve-respawn law
tests below pin it, markers deleted (green).

FIX PASS 3 (t_b1792c33, 2026-12-24): F5 is fixed by the DURABLE WATERMARK
design (chosen over a wire epoch/reset field — rationale in the
session_event.py "Durable seq watermark" section): consumed seq values
checkpoint to ~/.hscc/api_seq/<project>.seq and a rebuilt store resumes
above it, so the never-reuse contract holds across an api-server bounce
with no client change. The F5 marker was deleted with both law tests
green, plus a new pin that the checkpoint is a file, not a cache.

F9 (blocking work on the socket thread) is UNVERIFIED by design — the
audit ships no timing repro for it, so none exists here either.

SAFETY (12:5x directive + 13:1x law): everything here is hermetic. The
autouse ``subprocess_tripwire`` replaces subprocess.Popen/run with a stub that
RAISES if invoked, and the teardown asserts the stub's call list is empty —
no argv from these tests can ever reach a real binary (tmux, hermes, sparkrun
are all stubbed at the seam that would shell out). No :4000, no serve, no
~/.hscc, no launchctl contact. The repo's tests/conftest fence is active for
this location (file lives under the repo's tests tree per the 13:1x law).

Each test cites its finding F1..F8 and its file:line evidence.
"""

import dataclasses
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
# F1 — a send for ANY living project must reach its own driver, and a refused
# send must never be accepted-and-discarded (gateway_driver.py:1276-1286
# installs the per-project relay closure into ONE global slot;
# routes_ws.py:556 is that slot; routes_ws.py:221 discards its return value).
# --------------------------------------------------------------------------- #

def test_f1_relay_must_reach_a_living_non_last_mounted_driver(monkeypatch):
    """LAW: an app-message for a LIVING driver's project is relayed even when
    a different project was mounted later."""
    a = _make_driver("alpha", monkeypatch)
    b = _make_driver("beta", monkeypatch)
    try:
        a.start()
        b.start()                       # b's hook overwrites a's global slot
        # Premise (correct law, asserted first): alpha's own pty is alive —
        # sending THROUGH the instance works:
        assert a.send_user_message("direct") is True
        # LAW: the app's path is the global hook — and it must reach EVERY
        # living driver, not just the last-mounted one:
        assert routes_ws.relay_user_message("alpha", "hello") is True
    finally:
        _stop(a, b)


def test_f1_dropped_send_must_surface_an_error_in_transcript(monkeypatch):
    """LAW: a user action must never be accepted and discarded without a
    word — a REFUSED send appends an error frame to the transcript (the law
    _default_relay's own docstring, routes_ws.py:421-435, states).

    FIX-NOTE (t_dc2cb205 fix pass): the original repro drove the
    two-LIVING-drivers scenario — but the registry fix means a send for a
    living project now REACHES its driver, so that scenario can never
    exercise "refused" again. The refused case is driven honestly here
    instead, with its real production shape: a DEGRADED (tail-only, no PTY)
    mount refuses the native send, and the caller must say so.
    """
    monkeypatch.setattr(routes_ws, "_tmux_pane_for", lambda p: (None, None))
    import routes_orchestrator as ro
    monkeypatch.setattr(
        ro, "detect_active_cli_owner",
        lambda project, registry_path=None: None)
    a = gateway_driver.GatewayDriver(gateway_driver.GatewayConfig(
        project="alpha", session_id="sess-1", profile="prof-1",
        degraded=True))
    monkeypatch.setattr(
        gateway_driver, "backfill_named_session",
        lambda p, registry_path=None: {"project": p, "backfilled": 0})
    monkeypatch.setattr(
        gateway_driver, "tail_named_session",
        lambda p, registry_path=None: {"project": p, "tail_appended": 0})
    try:
        a.start()                           # registers the (refusing) hook
        a._threads[:] = []                  # (degraded: threads self-exit)
        routes_ws._handle_client_send(
            object(), "alpha", {"kind": "send", "text": "hello"})   # sync path
        evs = get_store("alpha").history()["events"]
        # LAW: a refused send must append an error frame:
        assert any(e["type"] == "error" for e in evs), \
            "refused send left the transcript silent"
        # Premise (correct law, asserted after): the user echo lands — the
        # app shows the message the operator typed:
        assert any(e["type"] == TYPE_MESSAGE
                   and e["payload"].get("role") == "user" for e in evs)
    finally:
        _stop(a)


# --------------------------------------------------------------------------- #
# F2 — dead feeds must release the mount: readers that lose both upstreams
# clear the attach state so a healthy-serve ensure_mounted() can repair it
# (gateway_driver.py:1413-1455 readers exit on ConnectionError without
# reconnect and without clearing _pty/_events/_alive; gateway_bridge.py:578-585
# reuse-check therefore passes forever).
# --------------------------------------------------------------------------- #

class _DeadWS:
    def read_frame(self):
        raise ConnectionError("upstream closed")

    def send_text(self, text):
        pass

    def close(self):
        pass


def test_f2_dead_feeds_must_release_the_mount_for_repair(monkeypatch):
    """LAW: when both upstreams die, the driver must stop claiming
    native_attached() so ensure_mounted() remounts a healthy driver."""
    drv = _make_driver("alpha", monkeypatch)
    monkeypatch.setattr(drv, "_connect_upstreams",
                        lambda: (_DeadWS(), _DeadWS()))
    drv.start()
    # Drain: let the two READER loops observe their ConnectionError (the
    # store-tail poller keeps running by design). Whether a fixed reader
    # exits or reconnects is the fix card's call — no assertion here:
    for t in drv._threads:
        if t.name in ("gateway-events", "gateway-pty"):
            t.join(timeout=2.0)
    # LAW (ordered first — --runxfail stops here): with both feeds dead the
    # driver must not claim attached (today native_attached() stays True:
    # '_alive and _pty/_events is not None', and the sockets/flag are never
    # cleared on reader exit):
    assert drv.native_attached() is False
    # And a healthy-serve ensure_mounted() must REPAIR the stale mount —
    # _boom proves the repair path actually attempts a remount:
    bridge._serve_up = True
    bridge._serve_token = "t"
    bridge._serve_port = 9119
    bridge._drivers["alpha"] = drv

    def _boom(*a, **k):
        raise AssertionError("remount attempted")

    monkeypatch.setattr(bridge, "GatewayDriver", _boom)
    with pytest.raises(AssertionError, match="remount attempted"):
        bridge.ensure_mounted("alpha")
    _stop(drv)


def test_f2_no_serve_respawn_path_exists():
    """Static evidence for the audit's grep-pinned half of F2: the serve
    lifecycle flag is one-way between boots. These assertions are correct
    behaviour as-is (start leaves it False; shutdown() clears it) — the
    finding is the ABSENCE of any re-invocation of start_serve, which no
    assertion can pin. Stays green, unmarked, by design.

    FIX-NOTE (t_faad6df3): the ABSENCE has since been fixed —
    _respawn_serve() re-invokes start_serve deliberately when the
    supervised chain dies; the two law tests above pin that behaviour.
    This test still holds, unchanged: start leaves the claim False and
    shutdown() takes it down one-way."""
    assert bridge._serve_up is False
    # shutdown() clears the flag but cannot restore it — assert that reset is
    # one-way for the module's own consumers between boots:
    bridge._serve_up = True
    bridge.shutdown()
    assert bridge._serve_up is False


class _FakeServeProc:
    """Stand-in for the supervised watchdog Popen (what _serve_proc holds —
    _spawn_serve supervises the watchdog, the serve is one level down).
    ``rc`` is the operator-flippable poll() answer: None = alive."""

    def __init__(self):
        self.rc = None
        self.pid = 424242             # real Popen has one (start_serve logs it)

    def poll(self):
        return self.rc

    def terminate(self):
        self.rc = 0 if self.rc is None else self.rc

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        self.rc = -9


def _fake_driver_factory_1064b():
    """Fake GatewayDriver for the bridge-mount path, with stop-observation
    (mirrors tests/test_gateway_bridge.py's factory + the native_attached
    law: alive and not degraded)."""
    created = []

    class _FD:
        def __init__(self, cfg=None, *args, **kwargs):
            self.config = cfg if cfg is not None else kwargs.get("config")
            self._alive = False
            self.stops = 0

        def start(self):
            self._alive = True

        def native_attached(self):
            return self._alive and not getattr(self.config, "degraded", False)

        def stop(self):
            self.stops += 1

    def factory(cfg=None, *args, **kwargs):
        d = _FD(cfg, *args, **kwargs)
        created.append(d)
        return d

    return factory, created


def _booted_supervised_serve(monkeypatch):
    """Put the bridge in the exact post-start_serve shape: serve verified
    up, token minted, supervised (watchdog) process alive. Returns the
    fake supervised proc. All module state, no spawn."""
    proc = _FakeServeProc()
    bridge._serve_up = True
    bridge._serve_token = "tok"
    bridge._serve_port = 9119
    bridge._serve_bin = "/bin/echo"        # exists; never executed here
    bridge._serve_proc = proc
    return proc


def _arm_hermetic_start(monkeypatch):
    """Patch every seam a real start_serve() would touch beyond module
    state: port-occupancy probe, TCP readiness probe, and the spawn itself
    (the subprocess_tripwire autouse fixture guarantees nothing else may
    shell out). Returns (spawn_argv_list, fresh_alive_procs_list)."""
    spawns, spawned = [], []

    def _spawn(cmd):
        spawns.append(list(cmd))
        p = _FakeServeProc()
        spawned.append(p)
        return p

    monkeypatch.setattr(bridge, "_probe_tcp_occupied", lambda port: False)
    monkeypatch.setattr(
        bridge, "_probe_tcp",
        lambda host, port, timeout=1.0: True)
    monkeypatch.setattr(bridge, "_spawn_serve", _spawn)
    return spawns, spawned


def test_f2_dead_supervised_serve_must_respawn_and_remount_natively(monkeypatch):
    """LAW (F2 second half): when the supervised serve chain dies, the next
    mount touch must re-spawn it and DELIBERATELY re-establish the mounts
    natively against the fresh serve — not sit until the dead-feed repair
    path (F2 first half) notices the readers are gone."""
    factory, created = _fake_driver_factory_1064b()
    monkeypatch.setattr(bridge, "GatewayDriver", factory)
    _booted_supervised_serve(monkeypatch)

    # Premise (correct law, asserted first): a native mount over this serve.
    bridge.ensure_mounted("alpha")
    assert len(created) == 1
    drv = created[0]
    assert drv._alive is True and drv.native_attached() is True
    assert drv.config.token == "tok" and drv.config.port == 9119

    # The supervised chain dies mid-life (crash, OOM, stray kill — the
    # watchdog is the supervised proc, so its death IS the detectable face):
    drv_chain = bridge._serve_proc
    drv_chain.rc = 1
    spawns, spawned = _arm_hermetic_start(monkeypatch)

    # The operator opens the project's session — the ordinary next touch:
    bridge.ensure_mounted("alpha")

    # LAW 1 (ordered first — --runxfail stops here): the stale mount over a
    # dead process must be torn down DELIBERATELY at respawn time, not
    # await its reader loops' ConnectionError. Today ensure_mounted reuses
    # it (alive + native_attached both True over the dead serve):
    assert drv.stops == 1
    # LAW 2: the serve was re-spawned, and _serve_up is now honestly True
    # with the fresh supervised proc behind it:
    assert len(spawns) == 1 and spawned[0].rc is None
    assert bridge.is_serve_up() is True
    assert bridge._serve_proc is spawned[0]
    # LAW 3: the touched project's mount is re-established NATIVELY against
    # the fresh serve — native_attached, same minted token (driver config
    # stays stable across a respawn), same port:
    assert len(created) == 2
    fresh = created[1]
    assert fresh.native_attached() is True
    assert bridge._drivers["alpha"] is fresh
    assert fresh.config.token == "tok" and fresh.config.port == 9119
    # LAW 4: the fresh serve now has a native mount — a further touch
    # reuses it (no third driver, no further spawn):
    bridge.ensure_mounted("alpha")
    assert len(created) == 2 and len(spawns) == 1


def test_f2_failed_serve_respawn_must_fall_back_to_honest_serve_down_state(
        monkeypatch):
    """LAW: a supervised serve found dead that then FAILS to re-spawn must
    leave the bridge in the honest serve-DOWN state (the degraded-tail /
    REST-fallback regime the module already owns), stale mounts stopped —
    never a live-looking mount over a dead chain."""
    factory, created = _fake_driver_factory_1064b()
    monkeypatch.setattr(bridge, "GatewayDriver", factory)
    _booted_supervised_serve(monkeypatch)
    bridge.ensure_mounted("alpha")
    drv = created[0]

    bridge._serve_proc.rc = 1

    def _blocked_spawn(cmd):
        raise OSError("no more processes")

    monkeypatch.setattr(bridge, "_probe_tcp_occupied", lambda port: False)
    monkeypatch.setattr(bridge, "_spawn_serve", _blocked_spawn)
    monkeypatch.setattr(bridge, "_tmux_repl_present", lambda project: False)

    bridge.ensure_mounted("alpha")

    # LAW 1 (ordered first — --runxfail stops here): a dead serve that
    # refused to respawn must never leave the module claiming it up:
    assert bridge.is_serve_up() is False
    # LAW 2: the stale mount over the dead chain does not survive it:
    assert drv.stops == 1
    assert bridge.mounted("alpha") is False
    # LAW 3: a further touch is the ordinary serve-down no-op (no tmux
    # REPL pinned absent) — no new driver, no re-claim, never raises:
    bridge.ensure_mounted("alpha")
    assert len(created) == 1
    assert bridge.is_serve_up() is False


# --------------------------------------------------------------------------- #
# F3 — a remount backfill must be incremental (or skip): it may never
# re-translate rows the store already holds (gateway_driver.py:979-1009 +
# 996-998: get_messages() with no after_id).
# --------------------------------------------------------------------------- #

def test_f3_remount_backfill_must_not_duplicate_history_after_store_advance(
        monkeypatch):
    """LAW: a second backfill after ANY store movement re-seeds nothing the
    store already holds."""
    import routes_orchestrator as ro
    rows = [{"id": 1, "role": "user", "content": "first prompt",
             "timestamp": 1700000000},
            {"id": 2, "role": "assistant", "content": "first reply",
             "timestamp": 1700000001}]

    class _DB:
        def get_messages(self, session_id, after_id=None, latest=False,
                         limit=None):
            # Adversarial-on-purpose: ignores after_id — the fixed backfill
            # may not trust the cursor, it must hold the store invariant too.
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
    # Premise (correct law, asserted first): the first backfill seeds both:
    assert r1["backfilled"] == 2

    # Anything may advance the store between mounts — here, a tail frame
    # (the 2s poller) is the ordinary case:
    get_store("alpha").append(TYPE_SYSTEM, SystemPayload(kind="working"))

    gateway_driver.backfill_named_session("alpha")
    # LAW (ordered first of the bug face — --runxfail stops here): whatever
    # the fixed backfill reports (skip, or an incremental 0-row seed), the
    # store must hold each row EXACTLY once. Today the idempotency key is
    # (session, store_next_seq): the advance breaks the skip and the FULL
    # history is re-translated — both rows land a second time:
    texts = [e["payload"].get("delta")
             for e in get_store("alpha").history()["events"]
             if e["type"] == TYPE_MESSAGE]
    assert texts.count("first prompt") == 1
    assert texts.count("first reply") == 1


# --------------------------------------------------------------------------- #
# F4 — the replay gap behind ring eviction must be ANNOUNCED: the hello
# handshake carries the eviction boundary (session_event.py:79
# EVENT_STORE_CAPACITY=2000; HelloPayload 88-96 carries only next_seq).
# --------------------------------------------------------------------------- #

def test_f4_hello_must_be_able_to_announce_the_eviction_gap():
    """LAW: the handshake payload can carry the gap boundary — the audit's
    fix direction is one extra oldest_seq field on the existing hello."""
    st = SessionEventStore(capacity=3)
    for i in range(5):
        st.append(TYPE_MESSAGE,
                  MessagePayload(role="assistant", delta="m%d" % i, done=True))
    # Premises (correct store law, asserted first): eviction happened and
    # replay holds exactly what survived:
    assert st.oldest_seq == 3                       # 1, 2 evicted
    boundary, replay, _q = st.snapshot_and_subscribe(after=0)
    assert [e.seq for e in replay] == [3, 4, 5]     # 1, 2 absent
    # LAW: HelloPayload must OWN a gap field so the connect path can put the
    # eviction boundary on the wire:
    hello_fields = {f.name for f in dataclasses.fields(HelloPayload)}
    assert "oldest_seq" in hello_fields


# --------------------------------------------------------------------------- #
# F5 — the seq space may never reuse a consumed value, across store rebuilds
# too (session_event.py:20-21 "never reuses a value"). FIX PASS 3
# (t_b1792c33): the design that landed is the DURABLE WATERMARK — consumed
# seq values checkpoint to a file under ~/.hscc/api_seq/ and a rebuilt store
# resumes above it (session_event.py, "Durable seq watermark"). The marker
# was deleted with the test green.
# --------------------------------------------------------------------------- #

def test_f5_fresh_store_must_not_reuse_consumed_seq():
    """LAW: after an api-server bounce the new store's seq never reuses a
    value a client has already consumed, and a reconnect replays the new
    frames to that client."""
    first = get_store("alpha")
    for i in range(5):
        first.append(TYPE_MESSAGE,
                     MessagePayload(role="assistant", delta="x%d" % i,
                                    done=True))
    client_cursor = first.next_seq - 1      # a client has rendered up to 5
    assert client_cursor == 5               # premise (arithmetic, correct)

    reset_stores()                          # api-server bounce
    fresh = get_store("alpha")              # backfill then re-seeds this
    reused = fresh.append(TYPE_MESSAGE,
                          MessagePayload(role="assistant", delta="live",
                                         done=True))
    # LAW 1: the never-reuse invariant (session_event.py:20-21) holds across
    # rebuilds — the rebuilt store resumed above the durable watermark, so
    # a client honouring 'render strictly seq > cursor' renders this frame:
    assert reused > client_cursor
    # LAW 2: a client honouring that contract and reconnecting with its
    # stale cursor GETS the new live frame (no epoch/reset frame is needed
    # once the seq space itself never restarts):
    boundary, replay, _q = fresh.snapshot_and_subscribe(after=client_cursor)
    assert [e.seq for e in replay] == [reused]


def test_f5_watermark_checkpoint_is_a_durable_file(tmp_path):
    """LAW: the checkpoint is the FILESYSTEM, not a process dict — a fresh
    reader (get_store after the bounce simulated by reset_stores) resumes
    from what DISK says. Pins the durability face of FIX F5: without the
    file write the two law assertions above could ride an in-memory cache
    and a real process death would silently lose the watermark."""
    st = get_store("alpha")
    seq = st.append(TYPE_MESSAGE, MessagePayload(role="assistant",
                                                 delta="x", done=True))
    assert seq == 1                                  # fresh seq space
    path = session_event._watermark_path("alpha")
    assert str(tmp_path) in path                     # hermetic premise
    with open(path) as f:
        assert int(f.read().strip()) == 1            # on DISK
    reset_stores()                                   # process death
    fresh = get_store("alpha")
    assert fresh.next_seq == 3                       # resumed from the file
    # One value is skipped, so a client that rendered seq 1 can tell the store
    # was rebuilt (oldest_seq > cursor + 1) and reloads instead of appending
    # the re-seeded history to what it already shows:
    assert fresh.oldest_seq > seq + 1


def test_f2_two_sessions_opened_together_respawn_once(monkeypatch):
    """LAW: two callers that both saw the dead chain start ONE new serve, and
    the second does not tear down the mounts made over it."""
    factory, created = _fake_driver_factory_1064b()
    monkeypatch.setattr(bridge, "GatewayDriver", factory)
    _booted_supervised_serve(monkeypatch).rc = 1
    spawns, spawned = _arm_hermetic_start(monkeypatch)

    assert bridge._respawn_serve() is True           # first caller
    bridge.ensure_mounted("alpha")
    assert bridge._respawn_serve() is True           # second, arriving late
    assert len(spawns) == 1
    assert created[0].stops == 0 and bridge.mounted("alpha")
    assert bridge._serve_proc is spawned[0]


def test_f2_failed_respawn_forgets_the_dead_process(monkeypatch):
    """LAW: after a failed respawn the bridge holds no dead process."""
    _booted_supervised_serve(monkeypatch).rc = 1
    monkeypatch.setattr(bridge, "_probe_tcp_occupied", lambda port: False)

    def _blocked(cmd):
        raise OSError("no more processes")

    monkeypatch.setattr(bridge, "_spawn_serve", _blocked)
    assert bridge._respawn_serve() is False
    assert bridge._serve_proc is None


def test_f7_good_frame_before_a_bad_one_is_still_handled(monkeypatch):
    """LAW: a correct message in the same read as a malformed frame is
    processed, then the session closes with 1002."""
    seen = []
    monkeypatch.setattr(routes_ws, "_process_inbound",
                        lambda s, p, op, payload: seen.append(payload))

    def _frames(decoder, data):
        yield routes_ws.ws_frame.OP_TEXT, b"hello"
        raise routes_ws.ws_frame.WSProtocolError("unmasked")

    monkeypatch.setattr(routes_ws.ws_frame, "iter_frames", _frames)
    monkeypatch.setattr(routes_ws.select, "select",
                        lambda r, w, x, t=None: (r, [], []))

    class _Sock(_CaptureSock):
        def recv(self, n):
            return b"x"

    sock = _Sock()
    assert routes_ws._drain_socket(sock, "alpha", None) is False
    assert seen == [b"hello"]
    assert sock.frames == [routes_ws.ws_frame.make_close_frame(1002)]


# --------------------------------------------------------------------------- #
# F6 — a stop frame must stop a tmux-delivered turn (routes_ws.py:179-182
# never registers a _ChatJob; the degraded driver's interrupt() — the hook
# mounted for exactly these projects — returns False at
# gateway_driver.py:1497-1498 because degraded mounts have no pty).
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


@pytest.mark.xfail(strict=True, reason="AUDIT t_dc2cb205 F6: a tmux-delivered "
                   "turn can never be stopped over WS and the stop ack lies "
                   "'No chat turn in flight' — no _ChatJob on the tmux path "
                   "(routes_ws.py:179-182), degraded interrupt() is False "
                   "(gateway_driver.py:1497-1498)")
def test_f6_stop_must_interrupt_a_tmux_delivered_turn(monkeypatch):
    """LAW: a turn displayed as running must be interruptible via the stop
    frame, and the ack must report what actually happened (the
    honest-signals law the audit cites for this finding)."""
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
        # Premise (correct law, asserted first): the turn IS delivered and
        # shown as running (working/via=tmux lands in the store):
        assert _wait_for(lambda: any(
            e["type"] == TYPE_SYSTEM
            and (e["payload"].get("details") or {}).get("via") == "tmux"
            for e in get_store("alpha").history()["events"])), \
            "working/via=tmux frame never landed"

        # LAW (fails here under --runxfail): a turn IS in flight — the stop
        # must interrupt it and the ack must say so. Today there is no job
        # to cancel and no pty to Ctrl-C, so the ack renders
        # stopped=False "No chat turn in flight to stop."
        # (routes_ws.py:612-630) — a false statement to the operator:
        sock = _CaptureSock()
        routes_ws._handle_client_stop(sock, "alpha", {})
        ack = _ack_payload(sock.frames[0])
        assert ack["payload"]["stopped"] is True
    finally:
        _stop(drv)


# --------------------------------------------------------------------------- #
# F7 — an in-session failure must stay INSIDE the WS protocol: a bad frame
# ends the session with a 1002 close handshake — never an HTTP error on the
# upgraded stream, never the generic 500 handler (routes_ws _drain_socket
# lets WSProtocolError propagate → api_server.py:865-867 _route's generic
# except → _send_json(500) attempted on a protocol-switched socket).
# --------------------------------------------------------------------------- #

def test_f7_bad_client_frame_must_close_with_1002_not_an_http_error(
        tmp_path, caplog, monkeypatch):
    """Raw-socket drive: after 101, one unmasked client frame (an RFC 6455
    violation the decoder rejects) must end the session with a WS 1002
    close handshake — the client's stream must never carry an HTTP status
    line, and the generic HTTP error path must never fire."""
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
        # Premise (correct law, asserted first): the upgrade completes:
        assert b" 101 " in head.split(b"\r\n", 1)[0]

        # One UNMASKED text frame — decoder must reject (protocol error):
        s.sendall(ws_frame.encode_frame(ws_frame.OP_TEXT, b"x"))  # unmasked
        # Drain whatever the server sends after the bad frame, until EOF:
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
        # LAW 1 (fails here under --runxfail): the session must end with a
        # proper WS close handshake carrying 1002 (protocol error) —
        # constructed with the module's own encoder, a code a sender MAY
        # use (§7.4). Today the connection dies by bare EOF / HTTP 500
        # (shapes (a) raw b'HTTP/1.1 500…' interleaved after the valid
        # hello frame, (b) the close wins the race and the client just sees
        # EOF) — never a 1002 frame. ('H' of "HTTP" has low nibble 0x8 ==
        # OP_CLOSE, so a naive frame parse would misread an HTTP line as a
        # close frame — a strict search for a well-formed 1002 frame
        # cannot.)
        assert ws_frame.make_close_frame(1002) in tail, \
            "no WS 1002 close frame on the stream"
        # LAW 2 (after it): an HTTP status line never belongs on an
        # upgraded stream — the 500 response must not reach the client's
        # frame byte-stream at all:
        assert b"HTTP/1.1 500" not in tail
        # LAW 3: an in-session protocol error is WS session state, not an
        # HTTP-layer failure — the generic 500 handler must never fire for
        # a protocol-switched connection (no traceback per bad frame):
        err = [r for r in caplog.records if "unhandled error" in r.getMessage()]
        assert not err
    finally:
        srv.close()


# --------------------------------------------------------------------------- #
# F8 — the close handshake may never SEND 1005 (RFC 6455 §7.4):
# parse_close_frame's 1005 is correct as a PARSED sentinel, but
# ws_frame.py:238-244's value flows through routes_ws.py:800-808's
# make_close_frame echo onto the wire.
# --------------------------------------------------------------------------- #

def test_f8_status_less_close_must_not_put_1005_on_the_wire():
    """LAW: 1005 is a valid PARSED value for 'no status received', but the
    answer this server PUTS ON THE WIRE for such a close must carry a
    sendable code (§7.4; the audit's fix direction: 1005 → 1000 /
    never-on-wire mapping in the echo path)."""
    code = ws_frame.parse_close_frame(b"")           # §5.5.1: no status
    # Premise (correct law, asserted first): the parsed sentinel is 1005:
    assert code == 1005
    # LAW:
    wire = ws_frame.make_close_frame(code)
    assert struct.unpack("!H", wire[2:4])[0] != 1005
