kind: Added
task: t_d79e5bd2

* Carrier patch `patches/hermes/0021-…` — a generic kanban dispatch gate:
  a plugin registers `kanban_dispatch_gate(task, board) -> reason | None`,
  and a non-empty reason now holds a ready card BEFORE it is claimed —
  refused, not dropped: the card stays `ready`, spawns once the reason
  clears, and the reason is booked once per change as a `dispatch_gated`
  board event. A hook that raises holds with the error named
  (fail-closed); with nothing registered dispatch behaviour is
  byte-for-byte unchanged. The nested-projects resource/wait gates
  (NESTED 05/06) register onto this hook.
