kind: Changed
task: t_7ede4fdd

- **`hscc project sessions` reports the session's own stored `message_count`
  cell, the same one `hermes sessions` prints, and reaches for no other count
  verb.** The orchestrator row used to chase a compaction-aware total through
  a session-store verb the 1.0.2 runtime no longer carries: measured by
  read-only introspection of v1.0.2+7 (no store opened), the compatibility
  handle declares `list_sessions_rich`, `get_session` and `close`, and answers
  any name outside the plugin guide — `message_count` among them — with its own
  `AttributeError(…use the storage interface instead)`. The call raised every
  time and the fail-soft around it swallowed it, so the number the operator
  read was the ACTIVE segment of a compacted thread, presented as the whole
  thread: a wrong count, silently, on the one field a human compares against
  the CLI. The count is now read in one place, `_session_row_summary`, and the
  supported lineage-wide read is named in the module docstring rather than
  approximated here — it needs a store handle, which the opener that hands out
  this one does not own (a `project_lifecycle` follow-on card).
- **The discovery fakes now mirror the runtime's name fence.** Both session
  handles in `test_session_discovery.py` refuse any verb outside the measured
  carried set, and the carried set itself is pinned against the real runtime
  when the interpreter has it. This is the regression net for the class, not
  for one call: the old fake answered `message_count`, which is precisely why
  a dead verb kept passing CI while production could not call it.
