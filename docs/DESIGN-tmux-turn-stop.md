# DESIGN: stopping a tmux-delivered turn (1064-F6)

Status: DESIGN ONLY — no subsystem code lands on this branch. Implementation
is one follow-up card (est. ~80-120 impl lines + ~120 test lines, below).
Audit finding: F6 of `docs/audit/2026-12/AUDIT-ws-bridge.md`; repro
`hscc-api/tests/test_ws_bridge_reconnect_audit_t_dc2cb205.py::
test_f6_stop_must_interrupt_a_tmux_delivered_turn` (xfail-strict, flips green
under the fix).

## 1. The hole, with anchors

tmux-first is the mainline delivery path. A WS `send` resolves the project's
REPL pane and types into it:

- `routes_ws._handle_client_send` → `_tmux_pane_for(project)` (routes_ws.py:342)
  → `_spawn_worker(lambda: _tmux_deliver(project, text, pane))`
  (routes_ws.py:187).
- `_tmux_deliver` (routes_ws.py:377) calls `repl_inject.deliver(pane, text)`
  (repl_inject.py:1048) — a busy capture, a bracketed paste, Enter — and appends the
  `working` frame with `via=tmux`. The pane genuinely runs a turn.

The `stop` frame has no path to that turn:

- `_handle_client_stop` (routes_ws.py:655) → `interrupt_user_turn(project)`
  (routes_ws.py:610) → `_interrupt_hooks.get(project)`.
- Exactly these projects get a DEGRADED (tail-only) driver mounted
  (gateway_bridge.py:550-571), and that driver DOES register an interrupt hook
  (gateway_driver.py:1311) — but `interrupt()` returns False whenever
  `self._pty is None` (gateway_driver.py:1520-1522), which is always, for a
  degraded mount.
- Because a hook EXISTS, `_interrupt_relay` (the relay-job cancel,
  routes_ws.py:539) never runs. And the tmux path never registered a
  `_ChatJob` in the first place — there is nothing to cancel even if it did.

So a tmux turn has none of the three things an interruptible turn needs:
**tracking** (nothing remembers which pane is running a turn), **signal**
(no Ctrl-C ever reaches the pane), **confirmation** (no read decides whether
the turn actually ended). The operator gets `stopped: false, "No chat turn in
flight to stop."` — a false statement about work visibly in progress.

## 2. Design law

1. **The pane is the only witness.** There is no callback when a pane-driven
   turn ends; every liveness verdict must come from a fresh pane read, never
   from cached state. (This is also why the design needs no completion hook —
   §3.1.)
2. **Blindness is never a verdict.** A capture that returns nothing raises
   `InjectError("unreadable")` (repl_inject.py, t_402507aa) and the stop path
   must surface it as its own honest outcome — never as `stopped`, never as
   "nothing in flight".
3. **Never type into a pane you have not proven is safe.** No keystroke (a
   stray Ctrl-C included) goes to a pane read as idle, or to a pane parked on
   a dialog (the 2026-12-04 gate: a dialog is waiting for keystrokes and an
   injection ANSWERS it).
4. **Honest ack beats a boolean.** "Attempted, unconfirmed" is a different
   truth from "stopped" and from "nothing in flight"; the wire payload already
   has a free-text `message`, so honesty costs nothing on the contract.

## 3. Minimal viable mechanism

### 3.1 Tracking — a third per-project registry in routes_ws

Same pattern as `_relay_hooks` / `_interrupt_hooks` (the F1 fix):

```python
_tmux_turns: dict[str, dict] = {}
# project -> {"pane_id": "%3", "target": "sess:0.1", "profile": ...,
#             "delivered": bool, "started": ts}
```

- **Register** in `_handle_client_send` at the pane branch, BEFORE
  `_spawn_worker` (routes_ws.py:187): the pane dict is already resolved on the
  socket thread at that point, so a fast stop cannot arrive before the
  record exists. Initially `delivered=False`.
- **Mark delivered** in `_tmux_deliver` on a successful `repl_inject.deliver`
  receipt; **pop** the record in the existing `tmux_delivery_failed` branch —
  a turn that never landed is nothing in flight.
- **No completion hook, no TTL thread.** A stale record is harmless because
  liveness is re-read from the pane at stop time (§3.2a) — an idle pane
  retires its own record. One record per project, replaced by the next
  delivery. Memory is bounded by project count, deliberately uncleaned.

Why not a `_ChatJob`? A job models a turn THIS process drives (a Popen
transport it can terminate). The pane turn belongs to the operator's REPL;
there is no transport to own, only a pane to look at and a keystroke to send.
A job would be a lie-shaped abstraction.

### 3.2 Signal + confirm — one new repl_inject verb

All pane logic lives in repl_inject and nowhere else. One function:

```python
def stop_turn(pane: dict, sleep_fn=time.sleep, busy_fn=None,
              state_fn=None, screen_fn=None) -> str:
    # returns "stopped" | "idle" | "sent_unconfirmed"
    #         | "unreadable" | "blocked"
```

Sequence, each step's failure returning its own token:

a. **Busy pre-read.** `is_busy` (the BUSY_MARKS table, 4-line window —
   never re-derive busy from one string). Raises `unreadable` → return
   `"unreadable"`. Reads **idle** → return `"idle"` and send NOTHING (law 3).
b. **Dialog gate.** The same gate `plan_pane` runs on delivery:
   `read_program_state` (the 7501 reader), else `read_screen_state`. If
   `program_state_blocks(state)` → return `"blocked"`, send NOTHING.
   Ctrl-C into an approval dialog may itself be an answer; until a live check
   proves hermes treats it as cancel, the gate holds (it already refuses
   deliveries for exactly this reason).
c. **Send.** `run_tmux("send-keys", "-t", pane_id, "C-c")` then
   `run_tmux("send-keys", "-t", pane_id, "Enter")` — tmux key NAMES, not
   literal bytes (send-keys' key-name translation is the sanctioned route;
   `deliver()` already ends with `send-keys ... Enter`). This mirrors the
   proven PTY shape, which is pinned as `["\x03", "\r"]` in
   test_gateway_driver.py (`test_interrupt_sends_ctrlc_then_cr`).
   VERIFY ON A LIVE PANE before shipping: confirm `C-c` then Enter aborts a
   1.0.2 TUI turn exactly as the PTY bytes do (the PTY path writes raw bytes;
   tmux translates key names server-side — same expected bytes on the pane's
   pty, but the pane is the only witness, so measure it).
d. **Confirm.** Bounded re-read: at most 3 `is_busy` reads inside a ~1.5 s
   total window, all sleeps through `sleep_fn` (injectable, tests pay 0).
   Busy cleared → pop the registry entry, return `"stopped"`. Still busy at
   budget → return `"sent_unconfirmed"` — the signal is on the wire, the
   pane has not gone idle, say exactly that.

Keep the whole sequence inside repl_inject's existing hermeticity guard
(`run_tmux`/`run_ps` refuse on a real host unless a test replaced them).

### 3.3 Dispatch — try harder before saying "no"

`interrupt_user_turn` today dispatches to ONE hook and reports its bool. The
degraded hook returning False is what hides the tmux path, so the chain
becomes a never-swallow sequence (same principle as the F1 registry fix):

1. driver hook → True → done (live serve PTY — today's proven path);
2. `_tmux_turns[project]` present → `repl_inject.stop_turn(pane)` → map
   result;
3. `_interrupt_relay(project)` (the REST-job cancel).

The chain is safe from double-stop: a tmux record exists only when that
project's LAST send was routed to a pane, and send routing is tmux-first,
serve-fallback — mutually exclusive per send. The record itself is the
discriminator; a serve-driven turn has no record, so step 2 cannot fire for
it (and an orphaned stale record for an idle pane is answered `"idle"` at
§3.2a without sending anything).

### 3.4 The ack — five truths, one shape

`interrupt_user_turn` returns a status string instead of a bool (internal
seam: the only callers are `_handle_client_stop` and tests — verified by
grep, no other consumer). `_handle_client_stop` renders:

| status               | `stopped` | message                                       |
|----------------------|-----------|-----------------------------------------------|
| `"stopped"`          | true      | "Turn stopped."                               |
| `"sent_unconfirmed"` | false     | "Interrupt sent to the terminal pane — it has not gone idle yet." |
| `"blocked"`          | false     | "The pane is waiting on a dialog — Ctrl-C could answer it. Resolve the dialog in the terminal." |
| `"unreadable"`       | false     | "Cannot read the terminal pane — cannot tell whether a turn is in flight." |
| `"nothing"`          | false     | "No chat turn in flight to stop." (existing string, now only when true) |

`stopped: true` remains reachable ONLY with confirmation. Wire shape is
unchanged (`kind`, `stopped`, `message`), so no client change is required.
`notify_turn_stopped(project)` (routes_ws.py) folds "Turn stopped by
operator." into the transcript on the `"stopped"` branch only — the
`sent_unconfirmed` branch has no store notice yet (the pane itself will
render the abort if it lands).

## 4. The tests that pin it

Hermetic, on the existing harness; the F6 repro flips from xfail-strict to
green as-is, plus four to pin each branch:

- **f6a stopped** — deliver a turn (fake `repl_inject.deliver` + faked
  `_tmux_pane_for`, real `_handle_client_send` → `working/via=tmux` lands);
  pane capture fixture BUSY (a real busy mark from
  `tests/fixtures/repl_inject_panels/busy_midturn.txt` vocabulary), then
  IDLE after the interrupt. Real `_handle_client_stop` → recorder proves a
  `send-keys -t <pane-id> C-c` argv hit the fake tmux; ack `stopped: true`;
  store carries the stopped notice; `_tmux_turns` entry gone.
- **f6b idle = no keystroke** — pane fixture reads idle → recorder proves NO
  `send-keys` argv was issued at all, ack `"No chat turn in flight"`, stale
  record retired. (Pins: the false ack fires only when it is TRUE.)
- **f6c unconfirmed** — pane stays busy through the whole window →
  `send-keys ... C-c` WAS issued, ack `stopped: false` + the "sent, not
  idle yet" message. Never claim stopped.
- **f6d blind pane** — empty capture (`""` → the `unreadable` raise) →
  no `send-keys`, honest unreadable ack.
- **f6e blocked dialog** — screen fixture with an approval panel →
  no `send-keys`, ack names the dialog. (12-04 gate pinned on the stop path,
  not just the send path.)

Harness traps already known (obey them or the leg dies before the assertion):
the socket fake's `capture-pane` returns `""` so it needs an explicit
busy/idle prop screen, not a loosened read; `run_tmux`/`run_ps` replacements
must be module-attribute patches on `repl_inject` and the recorder signature
takes `input=`; drive busy through the `busy_fn`/`screen_fn` seams, tmux
argv through the recorder.

Acceptance: the f6 repro + f6a-e green, and the full ws-bridge + repl_inject
legs unchanged.

## 5. Deliberately out of scope

- **Registry expiry via the store tail** (drop the record when a
  `done=True` assistant event folds in) — unnecessary while the stop-time
  pane read is authoritative; add only if a real double-stop ever shows up.
- **A poller watching every tmux turn** (background re-busy-checks) — no
  consumer exists until something other than `stop` needs pane liveness.
- **Interrupting a queued message** — a `mode=queue` delivery lands in the
  REPL's `/queue` as a not-yet-running turn; Ctrl-C stops the CURRENT turn,
  it does not dequeue. A "clear the queue" verb is a separate object.
- **F5's seq-space reset** — its own LEFT card; no coupling with this
  mechanism. (F2's serve-respawn half was fixed on this branch separately —
  the native-PTY interrupt path it restores is step 1 of §3.3 and unchanged
  here.)

Rejected: SIGINT to the pane's client pid (wrong layer — a raw-mode TUI
reads its pty master, a SIGINT may never reach the input handler, and the
pane's lead process may be a shell above the REPL); `kill-pane` /
`respawn-pane` (destroys the operator's REPL); `detach-client` (kills tmux
session state, not the turn).
