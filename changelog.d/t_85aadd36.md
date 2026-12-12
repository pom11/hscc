kind: Changed
task: t_85aadd36

- **`flightdeck/core/project_lifecycle.py` ported off the deprecated
  `hermes_state.SessionDB` onto the 1.0.2 public storage interface.** The
  delegated runtime program (the child that runs under the hermes venv
  interpreter, t_9a9aeab1) drove `SessionDB` methods directly. Measured
  against the 1.0.2 runtime, two of those ops are dead: `SessionDB` now
  carries only the plugin-guide methods, and `message_count` /
  `get_session_title` raise `AttributeError` — so
  `session_discovery`'s message-count refresh silently degraded to the
  under-reporting column value on every delegated run. Every op now opens
  the profile's store through `persistence_assembly`
  (`open_persistence_reader` for reads, `open_persistence` +
  `profile_scope` for the ensure/append writes) and calls only public
  repository verbs (`sessions.resolve_by_title/create_exclusive/set_title/
  get/list_sessions/get_title`, `messages.read_transcript/display_count/
  append` with the dataclass commands). The in-process opener returns a
  `SessionDBHandle` adapter over the same door so the digest/discovery/seed
  call shapes are unchanged; the remote-handle wire protocol (op names,
  one JSON line, the `no_runtime`/`no_db`/`op_error` classification) is
  unchanged. The fabricated-venv E2E fixture now plants a fabricated
  `persistence_assembly`/`persistence` surface instead of the fake
  `hermes_state`, and pins the count op that was dead at 1.0.2.
