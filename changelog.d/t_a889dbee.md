kind: Fixed
task: t_a889dbee

- **`hscc verify`'s `daemon_streams` row could still never read green on a
  healthy fleet: two more non-stream writers sat in the state dir as
  ok-less files** the GAP-F-2 arm named `not-checked`, holding the row
  UNVERIFIED on every run forever. `kanban_paused.json` is the
  paused-board POLICY document — literally `{}` when nothing is paused,
  rewritten only on operator `pause`/`resume` — and a policy written on
  operator action has no ticks to be judged by. Its liveness was ALREADY
  a supervised stream two doors down (`kanban_enforce`, stamped by
  `enforce_tick` on every 60 s path including the deliberately-idle one)
  and its content is judged directly by the feature's doctor row;
  stamping the document itself is the option the feature's own
  `STREAM_NAME` record rejects (its non-`_` keys enumerate as board
  names, and a second full-document writer on a CLI-owned file is the
  t_fa9a2faf collision shape). `reasoning_policy.json` is the template's
  reasoning-tier CONFIG SNAPSHOT — one idempotent write per
  `hscc template apply`, months-old by design when nothing is
  re-applied — so a stream contract would have stamped an `ok` nobody
  asserts or a timestamp the freshness math calls stale: the
  proxy_launch false red one PR earlier, re-opened for a config file.
  Both are now declared non-streams through the SAME one set
  (`verify._NON_STREAM_STATE_NAMES`) and the SAME one predicate
  t_a3636f8f consolidated, and the drift pin grew to cover both
  writers' own constants (`kanban_pause.PAUSED_FILENAME` import-pinned,
  both `HSCC_REASONING_POLICY` defaults source-pinned). GAP-F-2 itself
  is untouched and re-pinned where it belongs: an UNKNOWN ok-less dict
  — and each policy shape one character off its declared name — still
  reads `not-checked` and holds the row UNVERIFIED.
---
kind: Verified
task: t_a889dbee

- The card's symptom reproduced verbatim from the operator's live
  stream dir (read-only, before): `checked=21 healthy;
  kanban_paused.json: not-checked (no ok/timestamp);
  reasoning_policy.json: not-checked (no ok/timestamp)` with
  `ok=None`. After, same dir, same command: `all 21 streams healthy`
  with `ok=True` — the first green `daemon_streams` row that directory
  has ever produced, and the live `kanban_enforce` stream inside that
  21 is what now demonstrably covers the pause feature.
- `hscc_daemon/tests/test_verify_state_schema.py`: 15 -> 19 cases —
  the card's green case per file, the name-not-shape control one
  character off each declared name, the GAP-F-2 negative control on a
  never-declared ok-less dict, and the extended four-writer drift pin.
