kind: Fixed
task: t_ceda8908

* The dispatcher-wedge detector fails SAFE on a per-board kanban
  read error: the errored board's running tasks used to leave the
  fleet total silently, an at-capacity healthy fleet looked roomy,
  and N ticks of unknowable data declared a false GENUINE STALL
  (feeding the restart ladder). `evaluate_stall_tick` now consults
  the capture's per-board errors — an unknowable tick never counts
  and clears a declared stall, the same posture the module keeps for
  a wholesale-unreachable kanban lib; the errors still ride the
  stream, named.
