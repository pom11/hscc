kind: Changed
task: t_2fbb1a42

* hscc-api gateway_driver: ported off the retired ``hermes_state.SessionDB``
  surface onto the Hermes 1.0.2 storage interface — the history backfill and
  store-tail reads now open the profile's state.db through
  ``persistence_assembly.open_persistence_reader`` and read with the public
  ``messages.read_transcript`` / ``active_watermark`` verbs (same ACTIVE-view
  rows, byte-identical wire dicts), and stop() no longer reaches into
  ``session_turn_leases`` private access: it nudges the serve to stop its
  in-flight turn over the driver's own PTY so the lease's owner releases it,
  the only handoff the 1.0.2 identity-checked fence permits.
