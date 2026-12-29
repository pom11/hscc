"""HSCC API — live session WebSocket relay endpoint (t_47f51a71).

``GET /v1/projects/{name}/session/ws`` — RFC 6455 upgrade over which the iOS
app receives the project's live event stream: the SAME per-project seq space
as the history endpoint (routes_session.py), so reconnect is gap-free and
duplicate-free by appending to the shared store.

This is the relay half of the WebSocket-bridge card. It is server-side, pure
stdlib, and testable in isolation: it bridges an app client to the shared
in-memory ``SessionEventStore`` that the bridge relay appends to. Increment 3
(separate commit, this card) adds the "other half" — the driver that connects
out to ``hermes serve`` and translates its native event stream into store
frames. That driver is intentionally NOT coupled here: the WS endpoint only
talks to the store, so it can be driven hermetically in tests.

Wire contract (frames are session_event envelopes; all server→client text)::

    hello            {next_seq: N}   first frame; live frames begin at seq N
    message/tool_call/card/agent/system/error   the replayed + live events

Client→server (text JSON):
    {"kind": "send", "text": "..."}   a message to relay into the session.
    For increment 2 the operator's message is appended to the store as a
    ``message`` role="user" event (visible echo, same seq space); increment 3
    replaces the inline stub with the real ``hermes serve`` relay.

Auth: the upgrade carries the same ``Authorization: Bearer <token>`` header as
every other /v1 endpoint. ``ApiHandler._authorize`` runs BEFORE the upgrade in
_api_server._route, so an unauthenticated upgrade is rejected with a 401 JSON
response and is never upgraded (the handshake only happens after auth).

Framing: pure-stdlib RFC 6455 from ws_frame. The session loop is a single
writer thread that drains the live-event queue and polls the socket with
``select`` so inbound client frames and control frames (ping/pong) are serviced
even while the stream is busy.
"""

from __future__ import annotations

import json
import logging
import re
import select
import socket
import sys
import threading
import time
from pathlib import Path
from queue import Empty
from typing import Optional

from api_server import ApiError, register_ws_route  # noqa: E402
from session_event import (  # noqa: E402
    TYPE_ERROR,
    TYPE_HELLO,
    TYPE_MESSAGE,
    TYPE_SYSTEM,
    ErrorPayload,
    HelloPayload,
    MessagePayload,
    SystemPayload,
    get_store,
)
import ws_frame  # noqa: E402

log = logging.getLogger("hscc-api.ws")

# Make the relocated flightdeck importable, exactly like routes_session/routes_project.
_PROJECT_DIR = Path(__file__).resolve().parent.parent / "hscc-project"
if _PROJECT_DIR.is_dir() and str(_PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(_PROJECT_DIR))

from flightdeck.core import registry as _registry  # noqa: E402
from routes_project import _registry_path  # noqa: E402

# Sentinel pushed onto a live queue when a connection should stop streaming
# (e.g. the peer closed and the WS loop must exit its queue.get).
_SENTINEL = object()

# Seconds the live loop blocks on the event queue per wake; bounds how long
# inbound/ping frames wait while the stream is otherwise quiet.
_POLL_INTERVAL = 0.5


# --------------------------------------------------------------------------- #
# Turn worker threads (relay + handoff)
# --------------------------------------------------------------------------- #
# ``_default_relay`` and ``_handle_busy_send`` each spawn a daemon thread per
# turn, and that thread is what registers the turn's ``_ChatJob`` via
# ``routes_orchestrator._new_job`` — late, after resolving the backing and the
# session. Those stragglers are the root cause of the stop-no-op collection-order
# flake (t_163fa09f); see the block comment in routes_orchestrator for the full
# story. The registry of live workers, the generation each was born in and the
# drain all live with the store they protect (routes_orchestrator); these two
# thin wrappers only keep this module's call sites free of an import cycle
# (routes_orchestrator defers to routes_ws, so we must not import it at top).

def _spawn_worker(target, name: str) -> threading.Thread:
    """Start a tracked daemon worker thread for one relay/handoff turn."""
    import routes_orchestrator as _ro
    return _ro.spawn_tracked_worker(target, name)


# --------------------------------------------------------------------------- #
# Session framing over the raw socket
# --------------------------------------------------------------------------- #

def _send_text(sock: socket.socket, text: str) -> None:
    """Send one complete text frame (server→client, never masked)."""
    sock.sendall(ws_frame.encode_frame(ws_frame.OP_TEXT, text.encode("utf-8")))


def _send_hello(sock: socket.socket, boundary: int,
                oldest_seq: Optional[int] = None) -> None:
    """Send the opening hello envelope announcing where live frames begin.

    ``oldest_seq`` (F4 fix, t_dc2cb205) is the oldest seq still retained: a
    client reconnecting with a cursor BELOW it can now tell the replay starts
    mid-history (an eviction gap) instead of silently missing frames.
    """
    pay = HelloPayload(next_seq=boundary, oldest_seq=oldest_seq).to_json()
    frame = {
        "seq": boundary, "type": TYPE_HELLO, "ts": _now_iso(), "payload": pay,
    }
    _send_text(sock, json.dumps(frame))


def _send_event(sock: socket.socket, ev) -> None:
    """Send a stored :class:`session_event.Event` as its wire envelope."""
    _send_text(sock, json.dumps(ev.to_json()))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------- #
# Inbound client messages
# --------------------------------------------------------------------------- #

def _handle_client_send(sock: socket.socket, project: str, payload: dict) -> None:
    """Relay an operator message from the app into the session transcript.

    Increment 2: append the message to the store as a ``message``
    role="user" event. The store fan-out then broadcasts it back to every live
    subscriber (including the sender), so the operator sees their own line in
    the transcript with the same seq semantics as everything else. Increment 3
    additionally relays the message OUT to ``hermes serve`` via the
    :data:`relay_user_message` hook installed by :class:`GatewayDriver`; the
    ack/echo shape is unchanged.
    """
    text = payload.get("text")
    if text is None or not isinstance(text, str) or not text.strip():
        _send_text(sock, json.dumps({
            "seq": 0, "type": "error", "ts": _now_iso(),
            "payload": {"code": "bad_send", "message": "send requires non-empty text"},
        }))
        return
    text = text.strip()
    get_store(project).append(
        TYPE_MESSAGE, MessagePayload(role="user", delta=text, done=True))

    # tmux-first (REPL-injection 2026-10-13): when the project's orchestrator
    # REPL is a pane in tmux, THAT pane is the single source of truth — the
    # operator sees it, any /goal loop runs inside it, and it already owns
    # the session lease, so no handoff consent and no second driver are
    # needed. Pane discovery (fast: one list-panes + ps per pane) runs here;
    # the delivery itself (busy capture + paste + Enter settle) goes to a
    # worker so the WS socket keeps serving. Every event says which path
    # carried the message (details.via), so "did it reach my terminal?" is
    # answerable from the transcript alone.
    pane, ambiguous = _tmux_pane_for(project)
    if ambiguous is not None:
        # Panes EXIST but which one is the project's REPL is not provable —
        # and "fall back to serve only when no tmux REPL exists" means an
        # ambiguous pane must NOT silently drive serve (the operator would
        # watch two candidate panes while a hidden second REPL typed).
        # Refuse honestly, never guess (same rule as the CLI tool).
        get_store(project).append(TYPE_SYSTEM, SystemPayload(
            kind="tmux_ambiguous",
            details={"text": text,
                     "message": "Multiple tmux panes run this project's REPL — "
                                "I did not guess which to type into. Close the "
                                "extra pane(s) or use the terminal you want."}))
        return
    if pane is not None:
        _spawn_worker(lambda: _tmux_deliver(project, text, pane),
                      "ws-tmux-%s" % project)
        return

    # t_f109e7ea: honest state, not a silent ack. Before claiming the turn we
    # check whether the project's named session is owned by the operator's
    # interactive CLI REPL. Hermes refuses any other driver (SESSION_NOT_OWNED,
    # 4090) before a turn can run.
    #
    # t_7cc2e7d5: if a CLI owner holds the session, do NOT simply give up with
    # a "session busy" notice — drive the CONSENTED handoff seam so the app can
    # genuinely take the turn. The operator approves on their computer ("Allow
    # for one turn / Deny"), the lease transfers, we drive the reply, then hand
    # the session back. ``session_busy`` remains the fallback for "no seam on
    # this hermes / owner denied / no live owner to ask".
    import routes_orchestrator as _ro
    busy_owner = _ro.detect_active_cli_owner(project, _ro._registry_path(None))
    if busy_owner is not None:
        _handle_busy_send(project, text)
        return  # consumers already drove the handoff or surfaced a notice

    # t_f109e7ea: the "orchestrator is working" indicator — emitted immediately
    # so the app always sees the turn start, before the (possibly minutes-long)
    # reply streams in. The assistant reply (streamed deltas + done) follows via
    # the attached driver (serve) or the REST job fallback.
    # No tmux pane was found (no_panes / discovery failed), so this is the
    # serve-PTY/REST fallback — the working frame says so (details.via) AND
    # carries a human notice: an operator whose terminal REPL is simply not
    # in tmux must learn it HERE (the app renders details.notice), not
    # discover it by watching a pane that never lights up.
    get_store(project).append(
        TYPE_SYSTEM, SystemPayload(kind="working", details={
            "text": text, "via": "serve",
            "notice": "Your terminal REPL isn't in tmux, so this went to a "
                      "background session. Open the chat with "
                      "`hscc project chat <project>` (or attach the REPL in "
                      "tmux) and messages will land in your terminal instead."}))

    # Increment 3: forward to the attached hermes serve gateway (if any). The
    # dispatcher (below) falls back to _default_relay when no GatewayDriver is
    # registered for this project, so the WS endpoint stays decoupled and
    # hermetically testable (test_ws_route). t_dc2cb205 F1: a refused relay is
    # SURFACED, never discarded — a user action must never be accepted and
    # dropped without a word (the law _default_relay's docstring states).
    if not relay_user_message(project, text):
        get_store(project).append(TYPE_ERROR, ErrorPayload(
            code="relay_refused",
            message="The relay refused this message — no turn was started. "
                    "Retry, or check the project's gateway in `hscc status`."))


def _handle_busy_send(project: str, text: str) -> None:
    """Drive a consented session handoff when a CLI owner holds the session (t_7cc2e7d5).

    Called from :func:`_handle_client_send` when ``detect_active_cli_owner`` finds
    the operator's interactive CLI holds the project's named session — the state
    where a plain relay would be refused SESSION_NOT_OWNED. Instead of merely
    surfacing a "session busy" notice, we drive the upstream CONSENTED handoff:

      1. request the handoff (controller ``hscc-app``) on the project's
         named-session profile registry;
      2. if the seam is absent on this hermes (pre-deploy) → fall back to the
         existing ``session_busy`` notice (NO regression);
      3. if the request lands pending → emit a ``handoff_pending`` system frame
         ("waiting for approval on your computer") so the app shows the ask is
         outstanding, then run the rest on a background thread so the WS socket
         is never blocked by the consent poll;
      4. when the operator approves, complete the handoff (take the lease),
         drive the reply via ``relay_user_message`` (the existing serve/PTY
         path), and release the lease on turn end so the operator's CLI regains
         the session.

    ``session_busy`` remains the fallback it always was: seam absent, owner
    denied, or no live owner to ask. The message is always at least echoed
    (the user line above) — it is never silently dropped.

    Runs entirely on a background thread (like ``_default_relay``), so the WS
    socket keeps serving while the consent poll blocks. Thread-safety: the
    store append is thread-safe (``_default_relay._work`` already appends from
    a background thread), so emitting the pending/denied frames from here is
    fine.
    """
    import routes_orchestrator as _ro
    from active_sessions_handoff import HandoffError

    # Resolve the project's named session + owning profile (the CLI owner's
    # registry lives under that profile home). Fail-safe: any resolution
    # failure falls back to the same busy notice as before.
    try:
        profile, _title, session_id = _ro.resolve_named_session_id(
            project, registry_path=_ro._registry_path(None))
    except Exception:  # noqa: BLE001 — fail-safe
        profile = session_id = None
    if not session_id or not profile:
        _append_busy_notice(project)
        return

    def _on_pending():
        get_store(project).append(TYPE_SYSTEM, SystemPayload(
            kind="handoff_pending",
            details={"surface": "cli",
                     "message": ("Waiting for approval on your computer — "
                                 "the interactive CLI is open on this session. "
                                 "Approve the handoff there to continue here.")}))

    def _on_denied(message: str):
        get_store(project).append(TYPE_SYSTEM, SystemPayload(
            kind="session_busy",
            details={"surface": "cli", "message": message}))

    def _on_working():
        # The handoff's lease transferred and the turn is now driving: emit the
        # same "orchestrator is working" frame as the non-busy path so the app
        # flips away from the awaiting-approval banner while the reply streams.
        get_store(project).append(
            TYPE_SYSTEM, SystemPayload(kind="working", details={"text": text}))

    def _work():
        # Drive the turn through the same hook a non-busy send uses (the
        # attached serve driver, or the REST job fallback). Returns True once
        # the relay was started; the reply streams into the store and folds
        # back 1:1.
        started = relay_user_message(project, text)
        if not started:
            _append_busy_notice(project)

    coordinator = coordinator_factory(profile, session_id)

    def _run():
        # A retired turn must not orchestrate anything (t_163fa09f): the
        # handoff's drive() would reach the module-global relay hook, which by
        # now may be the DEFAULT relay (the test's fake was reverted with its
        # monkeypatch) — the exact path that spawned the flake's straggler.
        import routes_orchestrator as _ro_check
        try:
            _ro_check._check_turn_live()
        except _ro_check._TurnRetired:
            return
        try:
            coordinator.orchestrate(
                text, drive=_work,
                on_pending=_on_pending, on_denied=_on_denied,
                on_working=_on_working,
                session_id=session_id,
                registry_home=coordinator.registry_home())
        except HandoffError:
            # Only ``request`` raises (with SEAM_UNAVAILABLE when the running
            # hermes lacks the seam, or another refusal when there is no live
            # owner to ask). In every case we keep the pre-existing behavior:
            # the operator is told the session is busy, never left guessing.
            _append_busy_notice(project)

    _spawn_worker(_run, "ws-handoff-%s" % project)


def _tmux_pane_for(project: str):
    """Resolve the project's REPL pane in tmux, tri-state without guessing.

    Returns ``(pane, ambiguous)``:
      * ``(pane_dict, None)``  — exactly one pane runs this project's REPL;
      * ``(None, message)``    — panes for the profile exist but which is THE
        REPL is not provable (refuse; never pick, never serve-fallback);
      * ``(None, None)``       — no tmux REPL for this project at all (or the
        project->profile resolution / discovery itself failed), so the caller
        takes the serve fallback — matching "fall back ONLY when no tmux REPL
        exists".

    Project -> profile uses the SAME named-session seam the rest of the WS
    layer uses (``resolve_named_session_id``); the REPL pane is the
    ``hermes -p <profile> chat`` process. Discovery is cheap (list-panes +
    one ps per pane), which is why it runs on the socket thread to decide
    routing before any turn work starts.
    """
    import repl_inject
    try:
        import routes_orchestrator as _ro
        profile, _title, _sid = _ro.resolve_named_session_id(
            project, registry_path=_ro._registry_path(None))
        if not profile:
            return None, None
        pane = repl_inject.resolve_pane(profile)
        return pane, None
    except repl_inject.InjectError as exc:
        if exc.kind in ("ambiguous", "ambiguous_server"):
            return None, exc.message
        return None, None
    except Exception:  # noqa: BLE001 — routing decision, never fatal to the socket
        return None, None


def _tmux_deliver(project: str, text: str, pane: dict) -> None:
    """Worker: inject ``text`` into the project's REPL pane, then tell the store.

    Runs on a tracked worker thread (the paste does a busy capture, a 0.5s
    settle and Enter). The reply itself is NOT fetched here: the operator's
    REPL writes the session's rows in state.db and the existing store-tail
    (read direction) folds the reply into the same store 1:1 — that is the
    whole point of one-REPL-as-source-of-truth. The working frame carries
    ``via=tmux`` plus the receipt (pane/busy/mode) so the app — and the
    transcript — state exactly which path carried the message and whether it
    queued instead of interrupting.
    """
    import repl_inject
    try:
        receipt = repl_inject.deliver(pane, text)
    except repl_inject.InjectError as exc:
        # Honest failure: the operator's message echoed already, so say the
        # injection did not land rather than leaving a hanging turn.
        get_store(project).append(TYPE_SYSTEM, SystemPayload(
            kind="tmux_delivery_failed",
            details={"text": text, "via": "tmux", "message": exc.message}))
        return
    get_store(project).append(TYPE_SYSTEM, SystemPayload(
        kind="working",
        details={"text": text, "via": "tmux", "pane": receipt["target"],
                 "busy": receipt["busy"], "mode": receipt["mode"],
                 "queued": receipt["mode"] == "queue"}))


def _append_busy_notice(project: str) -> None:
    """Append the legacy "session busy" system frame to a project's store."""
    get_store(project).append(
        TYPE_SYSTEM, SystemPayload(
            kind="session_busy",
            details={"surface": "cli",
                     "message": ("Received. The interactive CLI is open on "
                                 "this session, so a reply is not being "
                                 "generated here. Resume in the CLI to "
                                 "continue the conversation 1:1.")}))


def _build_coordinator(profile: str, session_id: str):
    """Build a coordinator bound to a project's profile session.

    This is a small seam so tests can install a fake coordinator (via
    :data:`coordinator_factory`) without importing the real one / touching the
    real operator registry. Default builds the real coordinator, which lazily
    detects seam availability at call time.
    """
    from active_sessions_handoff import HandoffCoordinator
    return HandoffCoordinator(profile=profile, session_id=session_id)


# Installable by tests so the busy-send handoff path is hermetically exercisable
# without a real (or live) hermes seam. Default: :func:`_build_coordinator`.
coordinator_factory = _build_coordinator


def _default_relay(project: str, text: str) -> bool:
    """Relay the operator's message to the orchestrator over the REST path.

    This USED TO BE A NO-OP, and that silently broke chat for the operator: the
    app's Chat tab sends over this socket, the message was appended to the store
    (so it echoed back) and then dropped on the floor. The orchestrator never saw
    it, the cluster looked idle, and no reply ever arrived. It compiled, and every
    test passed, because the tests asserted the hook was *called* — not that
    anything happened.

    A user action must never be accepted and discarded. With no GatewayDriver
    attached we fall back to the path that demonstrably works: the same backing
    invoke `/v1/orchestrator/chat` uses. Runs on a background thread so the
    socket keeps serving, and folds the reply into the SAME store, so every
    subscriber sees it with correct seq ordering.

    Cancellation (t_68432c2d): the turn runs as a real :class:`_ro._ChatJob`, so
    it is registered in the job store, findable by project via
    ``_ro._in_flight_job``, and its transport is cancellable (\u2192 a ``stop`` frame
    can interrupt it). The reply (or a ``turn stopped`` notice) is still folded
    into the store on completion/interruption, so subscribers see the outcome.

    Returns True if the relay was started.
    """
    def _work():
        # Quiesce contract (t_163fa09f): if the drain retired this turn, or the
        # epoch was retired while we were resolving, write NOTHING — no job, no
        # transcript event. A straggler that appends "relay_failed" to the next
        # test's store would trade one cross-test leak for another.
        import routes_orchestrator as _ro_check
        try:
            _ro_check._check_turn_live()
        except _ro_check._TurnRetired:
            return
        try:
            import routes_orchestrator as _ro
            resolved = _ro._backing_resolve(project, _ro._registry_path(None))
            # Persist + resolve the project's permanent session id server-side
            # (idempotent, deterministic default = project name). This is what
            # makes a phone reinstall rejoin the SAME ongoing thread: the id is
            # in the registry, not on the device. Two concurrent first-messages
            # for the same project funnel through the registry's lock, so they
            # resolve one session, never two.
            session_id = _registry.ensure_session(
                project, _registry_path(None))
            # Ensure the project's Hermes session row exists BEFORE relaying,
            # exactly like the REST chat path. A brand-new project has NO chat
            # session yet; without this the job's
            # ``hermes chat -Q --continue <session>`` fails with
            # ``orchestrator_unavailable`` and the project can never be chatted
            # with over WS (the app's path). ``_ensure_session_exists`` is
            # idempotent — it CREATEs the row on first use and leaves an
            # existing session untouched — and fail-safe: on a genuine failure
            # it propagates here (surfaced below as ``relay_failed``, never a
            # silent no-op) or lets the downstream job fail honestly.
            # Second liveness checkpoint (t_163fa09f): everything ABOVE this
            # line is read-only, everything BELOW it has side effects — a
            # session row in a live profile's state.db and the job registration.
            # A retired turn must bail here, not two statements later.
            _ro._check_turn_live()
            _ro._ensure_session_exists(resolved["profile"], session_id)
            # Run as a cancellable job so a ``stop`` frame can find + interrupt
            # this turn by project (_in_flight_job), and so _backing_invoke gets
            # the cancel_evt/retained-Popen it needs to end the process.
            job = _ro._new_job(project, resolved["profile"], session_id, text,
                               timeout=_ro._chat_timeout(None))
            _ro._run_job(job)
            d = _ro._job_dict(job)
            if d.get("status") == "done" and d.get("reply"):
                payload = MessagePayload(role="assistant", delta=d["reply"],
                                         done=True)
                get_store(project).append(TYPE_MESSAGE, payload)
            elif d.get("status") == "stopped":
                # A live client already saw the ``turn stopped`` notice via
                # notify_turn_stopped; nothing more to fold in here. (If the
                # notice raced, the store still carries the user's message, so
                # the transcript reads coherently.)
                pass
            # timeout/unavailable/error: the job snapshot means the turn ended
            # unsuccessfully; surface it in the transcript so it is not silent.
            elif d.get("error"):
                get_store(project).append(TYPE_ERROR, ErrorPayload(
                    code=d["error"].get("code", "orchestrator_error"),
                    message=d["error"].get("speak", "The orchestrator call "
                                                      "failed.")))
        except _ro_check._StaleJobGeneration:
            # The isolation epoch was retired while we were resolving (the
            # race-guard backstop, t_163fa09f). Nothing was registered and
            # nothing will be read, so stay silent: appending relay_failed here
            # would leak an event into a store the NEXT test owns — trading one
            # cross-test leak for another.
            return
        except Exception as exc:  # noqa: BLE001 - surface, never swallow
            # Tell the operator in the transcript rather than failing silently:
            # a dropped message with no explanation is exactly the bug this
            # function exists to fix.
            get_store(project).append(TYPE_ERROR, ErrorPayload(
                code="relay_failed",
                message="Could not reach the orchestrator: %s" % exc))

    _spawn_worker(_work, "ws-relay-%s" % project)
    return True


def _interrupt_relay(project: str) -> bool:
    """Interrupt the in-flight relay turn for ``project`` (if any).

    The ``stop`` action lands here when NO GatewayDriver is attached (so there
    is no PTY to send Ctrl-C to). It finds the running :class:`_ro._ChatJob` for
    the project and cancels it — setting the cancel event, terminating the
    retained Popen, and landing the terminal ``stopped`` state. The job's own
    worker thread folds the outcome into the store (via ``_default_relay._work``
    or ``notify_turn_stopped``).

    Returns True if a live turn was found and cancelled; False if there was
    nothing in flight to stop (e.g. an idle project, or a stop arriving after
    the turn already completed).
    """
    try:
        import routes_orchestrator as _ro
        job = _ro._in_flight_job(project)
    except Exception:
        return False
    if job is None:
        return False
    try:
        _ro.cancel_job(job, "chat turn cancelled by operator")
        notify_turn_stopped(project)
        return True
    except Exception:
        return False


# Driver hook REGISTRIES (t_dc2cb205 F1 fix). These two hooks used to be ONE
# global slot each, overwritten by every GatewayDriver.start(): with two
# projects mounted, the last-mounted driver's closure served only its own
# project and returned False for every other — silently swallowing those
# projects' sends (echo + fake `working` frame, no reply, no error). The
# registry keys each closure to ITS OWN project: a send for a project with a
# live driver reaches that driver, and a project with no driver falls back to
# _default_relay — the path that demonstrably works. Never discarded.
_relay_hooks: dict = {}
_interrupt_hooks: dict = {}


def register_driver_hooks(project: str, relay, interrupt) -> None:
    """Install one driver's relay + interrupt closures for ITS project only."""
    _relay_hooks[project] = relay
    _interrupt_hooks[project] = interrupt


def unregister_driver_hooks(project: str, relay=None, interrupt=None) -> None:
    """Drop a project's driver hooks.

    Identity-checked: a stale teardown from a dead driver must never
    uninstall the live driver's replacement for the same project.
    """
    if relay is None or _relay_hooks.get(project) is relay:
        _relay_hooks.pop(project, None)
    if interrupt is None or _interrupt_hooks.get(project) is interrupt:
        _interrupt_hooks.pop(project, None)


def relay_user_message(project: str, text: str) -> bool:
    """Dispatch a send to the project's OWN driver hook, else _default_relay."""
    hook = _relay_hooks.get(project)
    if hook is None:
        return _default_relay(project, text)
    return hook(project, text)

# The interrupt counterpart of ``relay_user_message`` (t_68432c2d): a
# GatewayDriver registers ``_driver.interrupt`` for ITS project (see
# :func:`register_driver_hooks`) so a ``stop`` frame reaches that driver's
# live PTY; a project with no driver attached cancels the in-flight relay
# job instead (same never-swallow registry as the relay, t_dc2cb205 F1).
def interrupt_user_turn(project: str) -> bool:
    hook = _interrupt_hooks.get(project)
    if hook is None:
        return _interrupt_relay(project)
    return hook(project)


def notify_turn_stopped(project: str) -> None:
    """Append a ``turn stopped`` notice to a project's store (requirement E).

    Folds a role=\"system\" line into the project's transcript so a connected
    client sees the interruption instead of a hang. Best-effort: any failure
    (e.g. no store yet — though ``get_store`` creates one on first use) is
    swallowed so a stop acknowledgement is never broken by a notice. The WS
    stop path calls this directly; the REST job path routes through
    ``routes_orchestrator._notify_stopped`` which defers here lazily.
    """
    try:
        get_store(project).append(
            TYPE_MESSAGE, MessagePayload(
                role="system", delta="Turn stopped by operator.", done=True))
    except Exception:
        pass



def _process_inbound(sock: socket.socket, project: str, opcode, payload):
    """Handle one decoded client data frame (text only)."""
    if opcode == ws_frame.OP_TEXT:
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _send_text(sock, json.dumps({
                "seq": 0, "type": "error", "ts": _now_iso(),
                "payload": {"code": "bad_frame",
                            "message": "expected a JSON text frame"},
            }))
            return
        if isinstance(obj, dict) and obj.get("kind") == "send":
            _handle_client_send(sock, project, obj)
        elif isinstance(obj, dict) and obj.get("kind") == "stop":
            _handle_client_stop(sock, project, obj)
    # Binary frames are ignored (no application-defined binary protocol yet).


def _handle_client_stop(sock: socket.socket, project: str, payload: dict) -> None:
    """Stop the in-flight chat turn for ``project`` (t_68432c2d).

    Ack'd like any other live event, so the operator sees the interruption take
    effect in the transcript. Dispatches through :data:`interrupt_user_turn`:
      * GatewayDriver attached -> ``interrupt()`` sends Ctrl-C (0x03)+CR over the
        PTY, letting hermes itself abort the turn;
      * no driver -> ``_interrupt_relay`` cancels the in-flight relay job (sets
        the cancel event, terminates the retained Popen, lands ``stopped``).

    A ``stop`` for a project with nothing in flight is a benign no-op: we still
    ack it (idempotent) but the notice is not appended (there is no turn to
    stop). The return value of the interrupt hook tells us which happened, so
    the client gets an honest ``stopped`` vs ``nothing_in_flight`` ack.
    """
    stopped = False
    try:
        stopped = bool(interrupt_user_turn(project))
    except Exception:
        stopped = False
    _send_text(sock, json.dumps({
        "seq": 0, "type": "ack", "ts": _now_iso(),
        "payload": {
            "kind": "stop",
            "stopped": stopped,
            "message": ("Turn stopped." if stopped else
                        "No chat turn in flight to stop."),
        },
    }))


# --------------------------------------------------------------------------- #
# Endpoint
# --------------------------------------------------------------------------- #

def handle_session_ws(server, ctx, query, handler):
    """Upgrade and run the live session stream for a project.

    ``handler`` is the :class:`ApiHandler` that received the GET — it carries
    the request headers (Sec-WebSocket-Key for the handshake) and the raw
    socket we frame over. This blocks for the life of the connection; the WS
    route dispatch in api_server returns right after (no JSON response).
    """
    name = query.get("name")
    if name is None or not str(name).strip():
        raise ApiError(400, "bad_request", "missing project name")

    # Canonicalize the project (unknown -> 404) exactly like the history route.
    try:
        _registry.get_project(name, path=_registry_path(ctx))
    except _registry.ProjectNotFoundError:
        raise ApiError(
            404, "not_found", f"no project named {name!r}",
            f"Project {name} was not found.",
        )

    # t_29e033a4: opening a project's live stream is the MOUNT trigger — lazily
    # mount a GatewayDriver so this project's store gets backfilled from its
    # named session history (design §3.2) and live events flow in (§3.3). Gated
    # on the supervised serve sidecar being up; INERT in hermetic tests (no
    # serve), so the WS route behaves exactly as before. Fail-safe: a failed
    # mount never breaks the stream.
    from gateway_bridge import ensure_mounted
    ensure_mounted(name, _registry_path(ctx))

    # Resume cursor: the seq the client has already rendered. Optional; when
    # absent, replay everything still retained in the store.
    after = 0
    raw_after = query.get("after")
    if raw_after is not None:
        try:
            after = int(raw_after)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_request", "after must be an integer")
        if after < 0:
            raise ApiError(400, "bad_request", "after must be >= 0")

    sock = handler.connection
    sock.settimeout(5.0)  # guard: a silent hanging peer must not pin the thread

    try:
        _handshake(handler, sock)
    except (OSError, BrokenPipeError):
        return

    # Subscribe BEFORE reading the boundary so no event is dropped (gap-free).
    store = get_store(name)
    boundary, replay, live_q = store.snapshot_and_subscribe(after=after)

    try:
        # Ensure the connection is not keep-alive-reused after the protocol
        # switch; the framework must close after our session.
        handler.close_connection = True

        _send_hello(sock, boundary, store.oldest_seq)
        for ev in replay:
            _send_event(sock, ev)

        _live_loop(sock, name, boundary, live_q)
    except OSError:
        # FIX F7 (t_dc2cb205, same class): a dead or slow peer (sendall past
        # the 5 s socket guard raises socket.timeout, an OSError) ends THIS
        # session — it must never escape to the generic HTTP 500 handler on
        # a protocol-switched connection.
        return
    finally:
        store.unsubscribe(live_q.put)
        try:
            sock.close()
        except OSError:
            pass


def _handshake(handler, sock: socket.socket) -> None:
    """Perform the RFC 6455 server handshake (101) against the request."""
    key = handler.headers.get("Sec-WebSocket-Key", "")
    accept = ws_frame.handshake_accept(key)
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    sock.sendall(response.encode("ascii"))


def _live_loop(sock: socket.socket, project: str, boundary: int, live_q) -> None:
    """Stream live events; service inbound + control frames; until closed.

    Single writer: this thread is the only one sending on ``sock``. It drains
    the live-event queue (from the store fan-out) and wakes frequently enough
    to also read inbound client frames and answer pings via ``select``. Events
    with ``seq < boundary`` are skipped — the replay snapshot delivered up to
    ``boundary - 1``, so only events appended DURING the later replay go here
    to be deduped. Events with ``seq >= boundary`` are genuinely live and are
    streamed.
    """
    decoder = ws_frame.FrameDecoder()

    while True:
        # 1) Drain whatever is already queued (non-blocking) and send it.
        while True:
            try:
                ev = live_q.get_nowait()
            except Empty:
                break
            if ev is _SENTINEL:
                return
            if ev.seq < boundary:
                continue  # already in the replay snapshot (race dedupe)
            _send_event(sock, ev)

        # 2) Service inbound/control frames buffered on the socket.
        if not _drain_socket(sock, project, decoder):
            return  # peer closed / protocol error

        # 3) Block briefly for the next live event; on timeout, loop to poll.
        try:
            ev = live_q.get(timeout=_POLL_INTERVAL)
        except Empty:
            continue
        if ev is _SENTINEL:
            return
        if ev.seq < boundary:
            continue
        _send_event(sock, ev)


def _drain_socket(sock: socket.socket, project: str, decoder) -> bool:
    """Read any pending frames; return False when the peer hung up.

    Answers pings with pongs, forwards sends, and watches for close frames.
    Returns True to keep streaming, False when the connection is done.
    """
    try:
        r, _, _ = select.select([sock], [], [], 0.0)
    except (OSError, ValueError):
        return False
    if not r:
        return True  # nothing readable right now
    try:
        data = sock.recv(65536)
    except (OSError, socket.timeout):
        return False
    if not data:
        return False  # peer closed the TCP connection

    close_payload: list = []

    frames: list = []
    violation = None
    try:
        for item in ws_frame.iter_frames(decoder, data):
            frames.append(item)
    except ws_frame.WSProtocolError as exc:
        # Good frames that arrived before the bad one are still handled below:
        # a message the client sent correctly is never dropped silently.
        violation = exc

    for opcode, payload in frames:
        if opcode == ws_frame.OP_PING:
            try:
                sock.sendall(
                    ws_frame.encode_frame(ws_frame.OP_PONG, payload))
            except OSError:
                return False
        elif opcode == ws_frame.OP_CLOSE:
            close_payload.append(payload)
        elif opcode == ws_frame.OP_PONG:
            continue  # unsolicited pong: nothing to do (§5.5.3)
        else:
            _process_inbound(sock, project, opcode, payload)

    if violation is not None and not close_payload:
        # FIX F7 (t_dc2cb205): a client protocol violation is WS SESSION
        # state, not an HTTP-layer failure. Escaping to api_server's generic
        # handler wrote a 'HTTP/1.1 500' response INTO the upgraded frame
        # stream and logged a traceback per bad frame. Close with 1002
        # (Protocol Error), a code a sender MAY use (§7.4), instead.
        log.debug("ws: %s protocol error, closing 1002: %s", project, violation)
        try:
            sock.sendall(ws_frame.make_close_frame(1002))
        except OSError:
            pass
        return False

    if close_payload:
        # Peer asked to close: reply in kind so the close handshake completes
        # cleanly (echo the code), then drop the stream.
        try:
            code = ws_frame.parse_close_frame(close_payload[0])
            sock.sendall(ws_frame.make_close_frame(code))
        except (OSError, ws_frame.WSProtocolError):
            # AUDIT t_f19ac9c9 C: same law for parse_close_frame — a 1-byte
            # close payload is the client's violation, not a server fault.
            # Skip the close echo; the session still ends cleanly.
            pass
        return False
    return True


# Register the live stream route.
register_ws_route(
    r"^/v1/projects/(?P<name>[^/]+)/session/ws$",
    handle_session_ws,
)
