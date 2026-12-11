kind: Changed
task: t_365fcf3d

- **`hscc_daemon/kanban_blocked.py` ported off Hermes internals onto the
  1.0.2 public surface.** The module never imported Hermes code — its board
  access already rides the two sanctioned seams (`autodown`'s kanban-lib
  loader and the `board_pin` doors, the latter measured already-sanctioned
  by t_d768a8bb) — but it still carried pre-1.0.2 internals dependencies in
  prose and in one write. The dead citations went first: `kanban_db.py:4491-4493`
  and `kanban_db.py:7789-7809` no longer exist (the 1.0.2 file is 4170 lines;
  `reclaim_task` sits far above its old offset and the circuit-breaker
  blocked-write moved to `kanban_db_dispatch._record_task_failure`) — both
  guards are now quoted as CODE, which does not rot, re-grounded read-only
  against the 1.0.2 runtime this card. The false claim that the read-only
  listing door exists because "the brew venv has no `hermes_state`" is gone:
  1.0.2's write-door preflight is `sqlite_support.preflight_db_writability`
  and no `hermes_state` symbol stands behind any kanban door — the door's
  real reason is that hermes' `connect()` is a WRITE path (schema init,
  column migrations, run backfills) a SELECT never belongs behind. The one
  behavioral change: the recovery comment now rides the loaded lib's PUBLIC
  `add_comment` verb when it provides one (1.0.2 writes the
  `task_comments` row, the paired `commented` event and its own commit
  there), degrading to the direct insert for stubs and pre-verb libs; the
  `task_events` `recovered` row stays a direct insert — no public
  append-event verb exists. Temp-state tests only, never a live board; the
  1.0.2 door's READ-ONLY fence on delegated children now also documents why
  `--recover` from a worker shell fails closed by itself.
