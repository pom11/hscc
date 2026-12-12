kind: Changed
task: t_2fbb1a42

* hscc-api gateway_driver: ported off the retired ``hermes_state.SessionDB``
  surface onto the Hermes 1.0.2 storage interface — the history backfill and
  store-tail reads now open the profile's state.db through
  ``persistence_assembly.open_persistence_reader`` and read with the public
  ``messages.read_transcript`` / ``active_watermark`` verbs (same ACTIVE-view
  rows, byte-identical wire dicts).
* gateway_driver ``stop()`` is now local-only: closing the app's chat view
  closes the two upstream sockets and nothing else. It no longer reaches into
  ``session_turn_leases`` private access (1.0.2 retired third-party release:
  the fence is identity-checked at the holder) and it types no interrupt
  bytes into the serve's PTY — a view close must never abort a live
  orchestrator turn. No 1.0.2 sanctioned detach verb exists on the client
  surface, so the serve's own owner-side release at turn end and the lease's
  300 s TTL (measured, throwaway profile — see PR #949) are the reapers.
* the gateway backfill/tail/degraded tests build their temp state.db through
  the public write verb (``append_messages_batch`` was itself a 1.0.2-retired
  SessionDB name — 16 of those tests were red on main), and every reader
  seam now follows the temp dir, so no test can reach the operator's live
  profile store.
