# AUDIT — ws-bridge + chat: reconnect handling, message-loss windows

Card t_dc2cb205 (HSCC-AUDIT-2026-12 child, lineage parent t_b87673cb). Was a
READ-ONLY audit; as of the 2026-12-24 fix pass (card t_5d79d74d) this branch
carries the FIXES for the CONFIRMED findings — see 'Fix-pass status' below
the summary table.
Base: main @ 59fc351808. Repros live at
`hscc-api/tests/test_ws_bridge_reconnect_audit_t_dc2cb205.py` (this branch only), per the
13:1x AUDIT LAW: under the repo tests/ tree, run from the card worktree with
`HSCC_STATE_DIR` set to a throwaway tmp dir, an autouse `subprocess_tripwire`
replaces `subprocess.Popen`/`run` with a stub that RAISES on call and whose
teardown asserts the stub's call list is empty (argv can never reach a real
binary; no :4000 / serve / `~/.hscc` / launchctl contact).

**Repro idiom note (deviation, deliberate):** sibling audit PRs pin findings as
`xfail(strict=True)` tests asserting the CORRECT contract. These 10 tests
instead assert the BUGGY behaviour as-is — a green leg means "defect still
present", and any fix card must INVERT the corresponding assertions (each
carries a `BUG reproduced` marker where a mutation probe confirmed the
inversion bites: flipping the marker assert to the correct expectation fails,
i.e. the tests do track the defect, not tautologies).

## Method

Full read of the WS surface: `hscc-api/routes_ws.py` (816 l),
`hscc-api/session_event.py` (475 l), `hscc-api/gateway_bridge.py` (676 l),
`hscc-api/gateway_driver.py` (1550 l), `hscc-api/ws_frame.py` (250 l), plus
the dispatch/auth seam in `api_server.py` (`_route` 845–869, `_is_ws_upgrade`
871–876, `_dispatch_ws` 878–900) and the history sibling `routes_session.py`
(ensure_mounted call-site 164–165). Call-graph greps for `start_serve` /
`relay_user_message` / `interrupt_user_turn` / `ensure_mounted` established
install and lifecycle sites.

Suite run (hermetic, this worktree):
`test_ws_bridge_reconnect_audit_t_dc2cb205.py + test_ws_route.py +
test_gateway_bridge.py + test_gateway_driver.py + test_ws_frame.py +
test_session_event.py` → **107 passed, 1 skipped, 0 failed**; the audit repro
file alone 3× back-to-back → 10 passed each (no flakes).

Client-side scope limit (method statement): the iOS client chat surface named
in `ios-app/README.md:116` (`StreamingChatView`, `URLSessionWebSocketTask`)
has **no source on disk** in this tree (`grep -rln 'WebSocket'
ios-app/Sources macos-app/Sources` → 0 files). How a client treats its
reconnect cursor end-to-end therefore could not be verified here; every
finding below is server-side and each states its blast radius honestly.

**What is sound** (verified, no finding): the reconnect primitive itself —
`SessionEventStore.snapshot_and_subscribe` (session_event.py:318-346)
registers the live listener BEFORE reading the boundary under the lock, and
`_live_loop` (routes_ws.py:723-762) dedupes by `seq < boundary`. Append assigns
seq + snapshots listeners under one lock and fans out after release
(session_event.py:351-375). Every interleaving analysed (listener-before-lock,
append-between-subscribe-and-boundary, eviction shifting `_first_seq`) yields
exactly-once, in-order delivery for events still retained. The auth gate runs
before the upgrade (`_route` → `_authorize()` at 847, dispatch only at 857-859,
401 never upgrades). Server-side masking discipline and frame reassembly in
`ws_frame.py` are RFC-conformant.

## Findings

### F1 — CRITICAL, CONFIRMED (REPRODUCED): cross-project send swallow via the single global relay hook

- **file:line** — gateway_driver.py:1276-1286 (per-driver `_relay` closure
  installed into the module-global slot) · routes_ws.py:556
  (`relay_user_message = _default_relay` — ONE global) · routes_ws.py:221
  (non-busy send path calls the hook and **discards the return value**).
- **Business logic** — the app's Chat-tab `send` reaches the session through
  the single global `routes_ws.relay_user_message`. Every mounted driver
  overwrites that global with a closure that serves ONLY its own project and
  returns False for every other. With two (or more) projects mounted, every
  project other than the **last-mounted** has its app messages: accepted,
  echoed to the store, stamped with a `working` system frame claiming the
  turn, then **silently discarded** — no reply, no error frame, nothing in
  the transcript. This is exactly the bug class `_default_relay`'s own
  docstring (routes_ws.py:421-435, "A user action must never be accepted and
  discarded") exists to prevent — reintroduced by the hook indirection.
- **Repro** — `test_f1_last_mounted_driver_swallows_other_projects`: driver A
  alive (its own `send_user_message` True), driver B mounted second →
  `relay_user_message("alpha", "hello")` returns False.
  `test_f1_dropped_send_leaves_no_error_in_transcript`: the real
  `_handle_client_send` path for alpha appends user echo + `working(via
  serve)` and NO error frame. Both green = defect present.
- **Severity** — CRITICAL: silent loss of a user message on a normal,
  supported configuration (two projects with mounted drivers; mounting is
  lazy and per-project by design, gateway_bridge.py:525-571 / 578-638). Not
  a stress case: any operator switching chats between two projects lands
  here. Reproduced hermetically at both layers (hook + caller silence).
- **Smallest fix direction (for the fix card, not applied here)** —
  per-project hook registry (`{project: hook}` dict + lookup), and/or
  surface `started is False` at routes_ws.py:221 exactly as the busy path
  already does at 295-297.

### F2 — HIGH, CONFIRMED (reproduced): dead upstream feeds never reconnect, still claim `native_attached()`, and the mount is never repaired; no serve-respawn path exists

- **file:line** — gateway_driver.py:1413-1437 (`_run_events_loop`) and
  1439-1455 (`_run_pty_loop`): on `ConnectionError` each logs and EXITS —
  no reconnect loop, no `_pty`/`_events` clearing, no `_alive` clearing.
  gateway_driver.py:1152-1157 `native_attached()` returns
  `_alive and _pty is not None and _events is not None` — sockets are never
  nulled, so it keeps returning True with both readers dead.
  gateway_bridge.py:578-585: the reuse gate (`existing._alive and
  existing.native_attached()`) therefore passes forever — the
  `# reconnect-safe: the thread loops keep it alive; a dead one falls
  through to recreate` comment at 581-583 describes a mechanism that does
  not exist.
- **Business logic** — one serve-side disconnect (serve restart, idle
  close, network break — anything producing EOF or a close frame)
  permanently kills the native feed for that project until a full API
  restart: no tool-call frames, no streaming deltas, no
  status/gateway/error notifications from serve-driven turns. Writes of
  persisted rows still flow via the store-tail poller (which survives), and
  the tmux delivery path is unaffected, so the app degrades SILENTLY rather
  than empty — which is precisely why this hides.
- **Also CONFIRMED (grep-evidenced, no runtime test)** — the `hermes serve`
  sidecar has exactly one startup call site
  (`hscc_daemon/api_cli.py:1571` `gateway_bridge.start_serve()` in
  serve_main) and nothing ever re-invokes it: a serve process that dies at
  runtime is never respawned for the life of the API
  (`_serve_up` flips True only inside `start_serve`, False only in
  `shutdown()`, gateway_bridge.py:107/428/473/676).
- **Repro** — `test_f2_dead_feeds_still_attach_block_repair`-shape:
  `_make_driver` + `_DeadWS` readers exit; `native_attached()` still True;
  `bridge.ensure_mounted` with a "healthy" serve does NOT replace the dead
  driver. `test_f2_no_serve_respawn_path_exists` pins the one-way flag.
- **Severity** — HIGH: unbounded (until API restart) silent loss window of
  a whole event class + a recovery path documented in a comment that is not
  implemented.

### F3 — MEDIUM, CONFIRMED (reproduced): remount backfill re-translates the FULL history whenever the store advanced — duplicate transcript, and duplicates consume the 2000-frame ring

- **file:line** — gateway_driver.py:979-986 idempotency key is
  `(session_id, store_next_seq)`; 996-998 on a key miss it calls
  `db.get_messages(session_id)` — NO `after_id` — and re-appends every
  translated row. `_recent_user_echo` (775-812) suppresses only a ≤120 s
  window of identical user echoes.
- **Business logic** — "IDEMPOTENT (design §3.2)" is a skip-when-untouched
  guard, not incremental seeding. Any driver remount after ANY store
  movement — the 2 s tail poller advancing the store is the ordinary case,
  an app-message echo is another — duplicates the ENTIRE session transcript
  into the store. The ring (F4) then evicts genuine older frames behind the
  flood. Reachable in production via the mount-failure retry: a driver
  alive-but-not-native-attached (403/stale-token shape, gateway_bridge.py:
  626-633) is remounted after the 60 s backoff (592-593), each retry
  re-seeding everything.
- **Repro** — `test_f3_remount_backfill_duplicates_history_after_store_advance`:
  2-row session backfilled (2 frames), one tail frame advances the store,
  second `backfill_named_session` re-translates both rows →
  `texts.count("first prompt") == 2` green = defect present.
- **Severity** — MEDIUM: transcript corruption (2× everything), amplifies
  into history loss via ring eviction; no message is wrongly dropped, but
  the operator's window fills with duplicates.

### F4 — MEDIUM, CONFIRMED (reproduced): the WS replay gap behind ring eviction is unannounced to the client

- **file:line** — session_event.py:79 (`EVENT_STORE_CAPACITY = 2000`,
  comment 76-78 admits "pages back past this silently hits the oldest
  retained frame"); 88-96 `HelloPayload` carries ONLY `next_seq`.
- **Business logic** — a client disconnected long enough for >2000 events
  to land reconnects with its cursor; replay silently starts at
  `oldest_seq`, the missed window is never announced, and the `hello`
  handshake carries nothing (`oldest_seq` is computed and exposed by the
  store at 383-387 but NOT put on the wire) so the client cannot detect the
  gap or offer a re-sync.
- **Repro** — `test_f4_evicted_events_leave_silent_replay_gap`:
  capacity-3 store, 5 appends, `after=0` → replay `[3,4,5]`, seq 1-2
  silently absent, hello payload has no `oldest_seq`.
- **Severity** — MEDIUM: silent permanent loss window for long
  disconnects; the fix is one extra field on the existing handshake.

### F5 — MEDIUM, server-half CONFIRMED (reproduced), end-to-end UNVERIFIED: an api-server bounce resets the seq space to 1 and reuses seq values — breaking the module's own never-reuse invariant — with no epoch/reset frame

- **file:line** — session_event.py:20-21 (`seq` … "never reuses a value")
  vs 33-36 ("On restart the buffer is empty") + 451-468 (`_STORES` is
  in-process, `reset_stores`/restart rebuilds from `_first_seq = 1`).
- **Business logic** — after an api-server bounce the per-project store
  rebuilds and assigns seq 1..N AGAIN (backfill included). A client holding
  a pre-bounce cursor reconnects with `after=<big>`: replay is empty
  (nothing has `after < seq`), `hello.next_seq` is small, and the first new
  live frame carries a seq the client has already consumed — a client
  honouring the documented contract ("render strictly seq > cursor",
  16-21/30-31) silently renders NOTHING until seq climbs past its stale
  cursor (thousands of frames on an active project). No reset/epoch frame
  exists at either layer for the client to notice. Client behaviour is
  UNVERIFIED (no client source on disk, Method) — but the server has no
  mechanism to help whichever way a client resolves it, and the
  never-reuse promise the wire contract is built on is false across
  restarts.
- **Repro** — `test_f5_seq_space_restarts_after_store_rebuild`: 5 appends,
  cursor 5, `reset_stores()`, next append returns 1
  (`1 <= 5` green = reuse reproduced); subscribe(after=5) →
  `boundary == 2, replay == []`.
- **Severity** — MEDIUM: window spans a restart to seq-catchup; blast
  radius end-to-end depends on the absent client.

### F6 — MEDIUM, CONFIRMED (reproduced): a tmux-delivered turn can never be stopped over WS, and the `stop` ack claims "No chat turn in flight"

- **file:line** — routes_ws.py:179-182 (pane delivery: `_tmux_deliver`
  worker, no `_ChatJob` is ever registered for this path);
  gateway_driver.py:1497-1498 (`interrupt()` returns False when
  `self._pty is None` — and degraded/tail-only mounts, which is exactly
  what serve-less tmux projects get per gateway_bridge.py:552-571, have NO
  pty); routes_ws.py:612-630 (the stop ack renders
  `stopped: false, "No chat turn in flight to stop."`).
- **Business logic** — the operator's message lands in the terminal REPL
  (`working via=tmux` is appended to the store, the app shows the turn
  running, the terminal is genuinely generating a reply). The app's stop
  button: no job to cancel (tmux never registers one), no PTY to Ctrl-C,
  and the ack the operator receives is the false statement that nothing is
  in flight. Honest-signals violation; there is no path at all from a
  WS `stop` frame to a tmux-driven turn.
- **Repro** — `test_f6_tmux_turn_stop_acks_nothing_in_flight`: degraded
  driver + stubbed pane delivery (real `_handle_client_send` →
  `working/via=tmux` frame lands), then real `_handle_client_stop` →
  ack `stopped=False`, "No chat turn in flight".
- **Severity** — MEDIUM: control-surface lie on the primary production
  delivery path (tmux-first is THE mainline per routes_ws.py:156-183).
- **Design** — the tracking/signal/confirmation mechanism and the tests that
  pin it: `docs/DESIGN-tmux-turn-stop.md` (design only — no subsystem code
  on the fix branch).

### F7 — LOW, CONFIRMED (reproduced): in-session failures fall through to the HTTP 500 handler — an HTTP error response is written ONTO the upgraded WebSocket stream

- **file:line** — routes_ws.py:786 (`_drain_socket` iterates
  `ws_frame.iter_frames` with no `WSProtocolError` guard) and 680
  (`sock.settimeout(5.0)` — a slow-client `sendall` timeout raises the same
  way); neither is caught inside the session, so the exception escapes
  `handle_session_ws` → api_server.py:865-867 `_route`'s generic
  `except Exception:` → `_send_json(500, error_internal())`.
- **Business logic** — one malformed client frame (an UNMASKED frame — a
  browser extension or a half-implemented client is enough) produces: a
  full traceback per bad frame through the generic handler, a 500 JSON
  response attempted against the protocol-switched connection — AND,
  reproduced on the wire, the raw `HTTP/1.1 500 Internal Server Error`
  response arriving INSIDE the client's WebSocket frame stream (after the
  valid hello frame). No WS 1002 close is ever sent. A client parsing its
  stream naively sees bytes whose first nibble `0x48 & 0x0F == 0x8` — an
  OP_CLOSE-shaped opcode that is actually the ASCII 'H'.
- **Repro** — `test_f7_bad_client_frame_no_close_handshake_http_error_log`
  (raw-socket against the real running server: 101, one unmasked frame,
  client tail observed `b'\x81U{hello…}' + b'HTTP/1.1 500 Internal Server
  Error …'` + ERROR log record from api_server.py:866).
- **Severity** — LOW per connection (protocol noise + traceback log spam,
  amplifiable by a hostile client), but it is the only finding here that
  corrupts the client's BYTE STREAM, not just the event semantics.

### F8 — LOW, CONFIRMED (reproduced): the close handshake answers a status-less close with 1005, which RFC 6455 §7.4 forbids an endpoint from sending

- **file:line** — ws_frame.py:238-244 (`parse_close_frame` defaults to
  1005 when the close payload is empty — correct as a parsed value) →
  routes_ws.py:803-805 echoes it through `make_close_frame(code)` onto the
  wire.
- **Business logic** — a close the server SENDS must never carry 1005/1006
  (§7.4); strict clients reject the handshake on it. Echo-verbatim is the
  smallest fix (1005 → 1000/1005 never-on-wire mapping).
- **Repro** — `test_f8_close_answer_echoes_forbidden_1005`.
- **Severity** — LOW (interoperability nit; socket closes immediately after).

### F9 — LOW, UNVERIFIED (no timing repro — deliberately, to avoid load-sensitive tests): blocking work on the WS socket thread

`handle_session_ws` runs `ensure_mounted` (665) — including
`_connect_upstreams` at up to 8 s per socket and a state.db backfill —
before the handshake; `_handle_client_send` runs tmux pane discovery
(`_tmux_pane_for` 165/342: subprocess per send) and CLI-owner detection
(196) on the socket thread. Every one of these delays event streaming and
inbound servicing for THAT connection only; the store replay covers the
delay for a disconnect/reconnect. Latency, not loss — no repro pinned,
severity UNVERIFIED by design.

## Summary table

| # | Severity | Grade | One-line | Repro test |
|---|----------|-------|----------|-----------|
| F1 | CRITICAL | CONFIRMED (REPRODUCED) | Cross-project send swallow: one global relay slot; last-mounted driver silently drops every other project's app messages — echo + fake `working` frame, no error | 2 tests |
| F2 | HIGH | CONFIRMED | Dead serve readers never reconnect and still claim `native_attached()` so the mount is never repaired; comment claims a repair that doesn't exist; no serve respawn path exists at all | 2 tests |
| F3 | MEDIUM | CONFIRMED | Remount backfill re-translates the FULL history (not incremental) once the store advanced → duplicate transcript, ring evicts real history behind it | 1 test |
| F4 | MEDIUM | CONFIRMED | Ring-eviction replay gap is unannounced: `hello` carries only `next_seq`, never `oldest_seq` — client cannot detect the gap | 1 test |
| F5 | MEDIUM | server-half CONFIRMED | api bounce reuses seq values (breaks the module's own never-reuse invariant); stale cursors silently render nothing; no epoch/reset frame | 1 test |
| F6 | MEDIUM | CONFIRMED | A tmux-delivered turn is unstoppable over WS; the stop ack falsely claims nothing is in flight | 1 test |
| F7 | LOW | CONFIRMED | Bad client frame → HTTP 500 written onto the upgraded socket's frame stream + traceback per frame; no 1002 close | 1 test |
| F8 | LOW | CONFIRMED | Close answer echoes forbidden 1005 (RFC 6455 §7.4) | 1 test |
| F9 | LOW | UNVERIFIED | ensure_mounted/backfill/discovery block the socket thread — latency, not loss | none (deliberate) |

## Fix-pass status (t_5d79d74d, 2026-12-24)

Fixed on this branch (repro markers deleted, tests green): **F1** (per-project
hook registries + surfaced refusals), **F2** (dead feeds release the attach
claim — and the serve-RESPAWN half fixed on t_faad6df3: a dead supervised
chain is detected on the next mount touch, re-spawned deliberately via
`_respawn_serve()`, and its mounts are torn down and re-established natively;
failed respawn falls back to the honest serve-DOWN state),
**F3** (incremental backfill), **F4** (hello carries `oldest_seq`), **F7**
(protocol violations close 1002 in-session), **F8** (1005/1006 never sent),
**F5** (t_b1792c33: DURABLE SEQ WATERMARK — chosen over a wire epoch/reset
field, because the never-reuse promise is the contract clients honour TODAY
and a watermark makes it true across a bounce with zero client change, while
an epoch field leaves the reuse on the wire and fixes nothing until a client
consumes it. Consumed seq values checkpoint to `~/.hscc/api_seq/<project>.seq`
(same-dir tmp + replace + fsync, monotone) and `get_store` seeds a rebuilt
store's `first_seq` above what disk says. Mechanism + rationale: the "Durable
seq watermark" section of `session_event.py`.).
LEFT: **F6** (needs a tmux-turn tracking + interrupt
subsystem — mechanism designed in `docs/DESIGN-tmux-turn-stop.md`, awaiting
an implementation card). F9 stays docs-only (UNVERIFIED).

## Non-findings checked and cleared

- Gap-free/duplicate-free live/replay handoff (`snapshot_and_subscribe` +
  `seq < boundary` dedupe) — interleaving-verified, incl. eviction.
- Auth-before-upgrade (401 never upgrades) — `_route` 847 before 857-859.
- Inbound framing: mask enforcement, fragmentation interleaved control
  frames, 16 MiB fence, rsv fence — all RFC-conformant (`ws_frame`).
- Store fan-out: listener exceptions swallowed per-listener (368-374) so one
  bad subscriber cannot kill appends — correct.
- `_reap`/retention on chat jobs and the stop-cancellation wiring
  (`_interrupt_relay`, `notify_turn_stopped`) — consistent with the job
  surface audited in t_f19ac9c9 (PR 1060); no double-report.
- Degraded↔native mount transition once serve is back — correct gating
  (`native_attached()` distinguishes tail-only); it only fails in the
  OTHER direction, which is F2.
