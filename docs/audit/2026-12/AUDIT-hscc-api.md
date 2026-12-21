# AUDIT — hscc-api surface + repl_inject (READ-ONLY)

- Card: t_f19ac9c9 (parent manifest t_b87673cb, HSCC-AUDIT-2026-12)
- Date: 2026-12-21
- Auditor: backend-engineer
- Base: origin/main @ 59fc351808
- Scope: `hscc-api/` route surface — auth boundaries, injection paths, error
  propagation — plus `repl_inject.py` end-to-end.
- Constraints honored: NO fixes shipped (audit doc + 5 xfail(strict) repro
  tests + README index line only). No finding claims critical; every finding
  below is backed by a REPRODUCED failure shown in §Repro. No invented
  symbols: every claim cites a line read at this base or a command run.

## Repro location + safety (12:5x / 13:0x directives)

All repros live at `hscc-api/tests/test_audit_ws_cluster_repro_t_f19ac9c9.py`
(under the repo's tests/ tree, this card's worktree), exec nothing
(subprocess to a real binary is never reached — no Popen/run is called by
any of them), open no port (the one socket test uses an in-process AF_UNIX
socketpair), and ran ONLY with `HSCC_STATE_DIR` pointed at the directive's
tmp dir. Nothing touched :4000, `~/.cache/sparkrun`, `~/.hscc`, or launchctl.

Run command (reproducible at this base):

```
HSCC_STATE_DIR=<tmp> uv run --with pytest,pyyaml,rich,httpx \
  python -m pytest hscc-api/tests/test_audit_ws_cluster_repro_t_f19ac9c9.py -q -rxfail
```

Output (verbatim tail):

```
XFAIL ...::test_cluster_up_dry_run_reaches_the_backing - AUDIT-A
XFAIL ...::test_fragmented_message_spanning_feeds_reassembles - AUDIT-B
XFAIL ...::test_reassembled_total_respects_max_payload - AUDIT-D
XFAIL ...::test_drain_socket_drops_malformed_close_without_raising - AUDIT-C
XFAIL ...::test_profile_install_rejects_option_like_source_and_name - AUDIT-E
5 xfailed in 0.05s
```

Each test asserts the CORRECT behaviour and is `xfail(strict=True)`: a strict
XPASS fails the suite the moment the defect is fixed, so these double as
regression locks.

## Findings

### A — `POST /v1/cluster/up`: the body's `dry_run` never reaches the backing; the fleet is brought up anyway — MEDIUM — CONFIRMED

- `hscc-api/routes_ops.py:771` reads `dry_run = bool(data.get("dry_run"))`,
  and `:784` uses it ONLY to skip adding `speak`. The backing,
  `routes_ops.py:385-389` (`_backing_cluster_up`), hardcodes
  `eng.cmd_cluster_up(dry_run=False)`; `_backing_cluster_down` (`:392-396`)
  does the same and does not even read the field.
- Business logic: a request declaring `dry_run: true` must PREVIEW, matching
  the engine's own `cmd_cluster_up(dry_run=True)` planning mode (the CLI's
  `--dry-run` semantics). A client that sends `confirm: true, dry_run: true`
  today gets a REAL fleet-up plus a response that merely lacks `speak` —
  the flag lies about what it did.
- Repro: `test_cluster_up_dry_run_reaches_the_backing` — fake engine records
  the call; body `{"confirm": true, "dry_run": true}` → recorded
  `dry_run=False`. Red until the handler forwards the flag.
- Severity rationale: authenticated + confirm-gated, fully recoverable
  (`cluster/down` exists) — but it silently converts an operator's requested
  preview into a fleet-wide action.

### B — WebSocket fragmentation spanning a TCP read kills the session — LOW — CONFIRMED

- `hscc-api/ws_frame.py:185-209` (`iter_frames`): the reassembly accumulator
  (`curr_opcode`, `curr`) is LOCAL to one generator call. The only state that
  persists across reads is `FrameDecoder._buf` (byte buffer).
- Caller: `hscc-api/routes_ws.py:786` — `_drain_socket` invokes
  `ws_frame.iter_frames(decoder, data)` FRESH on every `recv()` (the decoder
  object is reused, the generator is not).
- Business logic: RFC 6455 (§5.4) permits a data message fragmented across
  frames, and any server that reads in chunks must reassemble across reads.
  Today, the first fragment is buffered into a generator that then returns
  (discarding it), and the CONTINUATION arriving on the next read raises
  `WSProtocolError("continuation frame without a data frame")` — a
  spec-legal client pattern drops the live stream (which then feeds finding
  C's unhandled-error path).
- Repro: `test_fragmented_message_spanning_feeds_reassembles` (two
  `iter_frames` calls on ONE decoder): second feed raises instead of
  yielding `(OP_TEXT, b"abcd")`.
- Note: existing `test_ws_frame.py` (22 tests, green) covers fragmentation
  only WITHIN a single feed — the cross-read dimension is untested, which is
  why this survives the leg.

### C — a CLIENT WS protocol error becomes a server-side unhandled 500, written onto an already-upgraded socket — MEDIUM — CONFIRMED

- `hscc-api/ws_frame.py:243` (`parse_close_frame`) raises
  `WSProtocolError` for a close payload of exactly 1 byte (a client spec
  violation). Its call site, `hscc-api/routes_ws.py:803-807`, wraps
  parse + `sock.sendall` in a `try` that catches ONLY `OSError` — the
  protocol error escapes `_drain_socket` (`:786` — the `iter_frames` for-loop
  and the close branch have no `WSProtocolError` handler), escapes
  `_live_loop` (`:700`) and `handle_session_ws` (no handler), lands at
  `api_server.py:865-868` — the dispatcher's generic
  `except Exception → log.exception("unhandled error") → _send_json(500, ...)`.
- Business logic: an inbound-data fault is a CLIENT error — the server must
  drop (or close-notify) the session quietly. Here it logs a full traceback
  per event AND writes a JSON 500 body onto the framed WS session, which a
  spec-following client will interpret as an unsolicited server TEXT frame —
  a forged-looking payload inside the trusted stream. An authenticated
  buggy/malicious client can spam cheap 1-byte close frames to grow
  `~/.hscc/api.log`.
- Repro: `test_drain_socket_drops_malformed_close_without_raising` — real
  AF_UNIX socketpair, client sends a masked 1-byte-payload CLOSE; today
  `_drain_socket` raises `WSProtocolError`, correct answer is `False`.
- Same escape path also fires for finding B's mid-stream raise
  (`routes_ws.py:786` for-loop).

### D — WS reassembled-message total is unbounded across CONTINUATION frames — MEDIUM — CONFIRMED

- `hscc-api/ws_frame.py:152-153` enforces `max_payload` (default 16 MiB)
  PER FRAME. `iter_frames` (`ws_frame.py:201-209`) then appends every
  CONTINUATION payload into `curr` with NO total-size fence.
- Business logic: the 16 MiB ceiling exists to bound per-connection memory
  ("bounded", `ws_frame.py:49`); a reassembled message must respect the same
  ceiling, else the fence is trivially defeated by chunking: any number of
  ≤16 MiB CONTINUATION frames accumulates without limit (bounded only by
  the 128-connection admission cap, `api_server.py:722` — 128 clients ×
  unbounded is process death by OOM on the API server, the app's dashboard
  and Chat transport).
- Repro: `test_reassembled_total_respects_max_payload` —
  `FrameDecoder(max_payload=8)` fed three 8-byte fragments yields a 24-byte
  message with no error; correct is a refusal at the ceiling.
- Reach: requires an authenticated client that fragments deliberately —
  no known client does it today; it is a fence defect, not an open hole.

### E — `POST /v1/profile/install`: `source` and `name` reach the hermes CLI argv unvalidated — LOW — CONFIRMED pass-through, UNVERIFIED downstream impact

- `hscc-api/routes_profile.py:420`: `source`/`name` are passed as
  `str(...)` straight into `_backing_install` (`:297-306`), which builds
  `["profile", "install", source, "--yes", "--name", name]` and
  `_run_hermes` (`:276-282`) runs them as a real argv — so an option-looking
  `source` (`"--force"`, `"--help"`, …) is consumed as an OPTION of the
  hermes CLI, not as a value, and a path-bearing `name` is never checked.
- Contrast — the sibling export path validates first:
  `routes_profile.py:344` gates on `_valid_profile_name` (`:333-335`,
  `[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}`) before argv-building.
- Business logic: install must validate the same way export does (and/or
  terminate user values with `--` / reject leading `-`), so user strings can
  only ever be VALUES. No shell is involved (argv list, no `shell=True`
  anywhere in `hscc-api/*.py`) — this is argument/option injection against
  the downstream CLI, whose own handling of the injected option was NOT
  exercised here (left UNVERIFIED deliberately; confirming it means
  enumerating hermes-install's option surface, out of this card).
- Repro: `test_profile_install_rejects_option_like_source_and_name` —
  `_run_hermes` replaced by a recorder; body
  `{"confirm": true, "source": "--force", "name": "../outside"}` → argv
  records `source="--force"` at position 2 and name verbatim.

## Clean checks (no finding — what was verified and how)

- **Auth boundary (re-verified at this base):** the central gate
  `ApiHandler._authorize` (`api_server.py:902-910`) remains the first
  statement of `_route` (`:845-847`) before path parse, WS-upgrade, body
  read and dispatch; token compare is `hmac.compare_digest`
  (`token_valid`, `:179-183`), empty supplied/expected both refuse. The
  August sweep was RE-RUN, not trusted: `test_auth_all_routes.py` +
  `test_repl_inject.py` + `test_repl_inject_socket.py` + `test_ws_frame.py`
  + `test_keepalive_bounds.py` → **298 passed** (command identical to the
  repro command, same tmp HSCC_STATE_DIR).
- **Token lifecycle:** `load_token` fail-closed on unreadable/EMPTY token
  (`api_server.py:95-139`), 0600 atomic first-run create; `peek_token`
  never creates (`:142-176`).
- **Bind discipline:** `_REFUSED_BINDS` (`api_server.py:264`) +
  `_assert_local_bind` (`:398-415`) refuse `0.0.0.0`/`::`/empty and any
  non-interface address; tailnet comes only from the Tailscale CLI.
- **WS upgrade auth:** `_is_ws_upgrade`/`_dispatch_ws`
  (`api_server.py:857-900`) run AFTER `_authorize` — an unauthenticated
  upgrade gets 401 JSON, never a 101 (unchanged from August).
- **No shell:** `grep shell=True|os.system routes_*.py repl_inject.py
  api_server.py routes_ws.py` → only hit is `ast.literal_eval`
  (`repl_inject.py:729`, AST-safe, on a ps output line).
- **Path reads:** `/v1/profile/export/{file}` — regex `[^/]+`, rejects
  `/`,`\`,`.`,`..` AND re-checks `resolve().relative_to(export_dir)`
  (`routes_profile.py:457-470`, symlink-safe); `/v1/logs` — fixed
  source allow-list, clamped limit, redaction before serving
  (`routes_logs.py:48-56,184-206`).
- **repl_inject seams:** every exec funnels through `run_tmux`/`run_ps`
  (`repl_inject.py:444-528`) with the pytest hermeticity identity guards;
  every argv is a LIST; pane targeting is discovery-only
  (`resolve_pane:915-932` refuses no-match AND ambiguity —
  never guesses); the 12-04 dialog gate (`plan_pane:939-1002`) refuses a
  BLOCKED pane before any tmux call, and the busy-read that could misreport
  an approval pane as idle is ordered behind it (12-04 trap fix intact).
  One design residual, documented at `repl_inject.py:146-177`: OSC 7501 is
  push-only/tmux-consumed, so `read_program_state` returns None everywhere
  and the screen-scrape gate is the whole defence — stated, not a
  regression.
- **Non-findings noted for the record:** the handshake
  (`routes_ws.py:709-720`) does not validate `Sec-WebSocket-Version` (a
  version-mismatched client gets 101 then mis-framing — spec hygiene,
  reachable only by a broken authenticated client, no severity claimed);
  read routes that degrade to `200 + "… unavailable" speak`
  (`routes_ops.py:613-631,679-760`, `routes_profile.py:389-401`) are the
  dashboard-poll contract, deliberate per their docstrings.

## Summary

| ID | Area | Severity | Tag |
|----|------|----------|-----|
| A | cluster/up dry_run never forwarded | MEDIUM | CONFIRMED (repro) |
| B | WS cross-read fragmentation kills session | LOW | CONFIRMED (repro) |
| C | client WS error → server 500 onto upgraded socket | MEDIUM | CONFIRMED (repro) |
| D | WS reassembled total unbounded | MEDIUM | CONFIRMED (repro) |
| E | profile install argv unvalidated (contrast export) | LOW | CONFIRMED pass-through / UNVERIFIED downstream |

No criticals. Auth boundary (the August posture) re-verified green at this
base. Suggested fix homes (NOT done here, this card is read-only): forward
`dry_run` through `_backing_cluster_up/down`; hoist reassembly state onto the
decoder + enforce the ceiling on the reassembled total; add
`except WSProtocolError: return False` around the `_drain_socket` iteration
(and reply-close before drop per §7.4.1); validate install `source`/`name`
with the export `_valid_profile_name` rule + reject leading `-`.
