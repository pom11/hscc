# AUDIT — ws-bridge + chat: reconnect handling, message-loss windows

Card t_dc2cb205 (HSCC-AUDIT-2026-12 child, lineage parent t_b87673cb). READ-ONLY audit — no production code changed.
Base: main @ 59fc351808. Repros live in `hscc-api/tests/` of this branch only, per the 13:1x AUDIT LAW (repro under the repo tests/ tree, stubbed subprocess tripwire asserted, no live :4000 / serve / ~/.hscc contact).

## Method

Full read of the WS surface: `hscc-api/routes_ws.py` (816 l), `hscc-api/session_event.py` (475 l),
`hscc-api/gateway_bridge.py` (676 l), `hscc-api/gateway_driver.py` (1550 l), `hscc-api/ws_frame.py` (250 l),
plus the dispatch/auth seam in `api_server.py` (`_route` / `_is_ws_upgrade` / `_dispatch_ws`) and the WS route's
history sibling `routes_session.py` (ensure_mounted call-site). Call-graph greps for
`start_serve` / `relay_user_message` / `interrupt_user_turn` / `ensure_mounted` to establish install and lifecycle sites.
Repro tests: `hscc-api/tests/test_ws_bridge_reconnect_audit_t_dc2cb205.py` (each test cites its finding).

Client-side scope limit (method statement): the iOS client chat screen named in
`ios-app/README.md:116` (`StreamingChatView`, `URLSessionWebSocketTask`) has **no source on disk** in this
tree (`grep -rln "URLSessionWebSocket|session/ws"` over `ios-app/Sources` and `macos-app/Sources` → 0 files),
so how a client treats its cursor across a reset seq space cannot be verified end-to-end here.
All findings below are server-side and each states its blast radius honestly.

## Findings

(To be filled per the table below; each: file:line | business-logic statement | repro | severity | CONFIRMED/UNVERIFIED.)

## Findings table (summary)

| # | Severity | Grade | One-line |
|---|----------|-------|----------|
| F1 | CRITICAL (reproduced) | CONFIRMED | Cross-project send swallow: the relay hook is one global slot; last-mounted driver silently drops every other project's app messages |
| F2 | HIGH | CONFIRMED | Dead serve readers never reconnect and still claim `native_attached()`, so the mount is never repaired; no serve respawn path exists at all |
| F3 | MEDIUM | CONFIRMED | Re-backfill on remount re-translates the FULL history (not incremental) whenever the store advanced since the last backfill → duplicate transcript, ring-buffer eviction of real history behind it |
| F4 | MEDIUM | CONFIRMED | WS replay gap on ring eviction (2000) has no signal in `hello` (no `oldest_seq`), long-disconnected clients silently miss rows |
| F5 | MEDIUM | server-half CONFIRMED | api-server restart resets a project's seq space to 1 (reusing seq values — breaks the module's own never-reuse invariant); stale client cursors are silently invalidated, no epoch/reset frame exists |
| F6 | MEDIUM | CONFIRMED | A tmux-injected turn can never be stopped over WS, and the `stop` ack claims "No chat turn in flight" |
| F7 | LOW | CONFIRMED | In-session failures (malformed client frame, 5 s send timeout) escape into `_route`'s HTTP 500 handler: an HTTP error write is attempted on a protocol-switched socket + full traceback per bad frame |
| F8 | LOW | CONFIRMED | Close handshake echoes status 1005, which RFC 6455 §7.4 forbids an endpoint from sending |
| F9 | LOW | UNVERIFIED | Blocking work on the WS socket thread (ensure_mounted connect ~8 s + backfill, tmux pane discovery, CLI-owner detection) stalls that connection's event streaming — latency, not loss |

## Details

(to be written as repros land)
