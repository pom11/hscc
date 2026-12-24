kind: Fixed
task: t_204daadc

* `gateway_leak`: a host-pressure episode no longer puts the string `"WARN"`
  in the boolean `ok` field — the stamp keeps `ok: True` and names the
  condition in a `WARN:`-prefixed detail, the same warn shape
  `cron_watchers`/`proxy_router` document. A string in `ok` was invisible to
  the verify sweep (which indicts only `ok is False`) and truthy to the
  trigger engine's degradation test, so a real pressure episode reported
  itself HEALTHY on both surfaces.
* `hscc status` renders a WARN-shaped stream row as `WARN` (yellow) instead
  of `OK`, and `hscc verify`'s daemon-streams row names the stream carrying
  the warn rather than reporting a bare "all N streams healthy". A warn is
  still never a RED, and a warn never fires a `state.<stream>.degraded`
  trigger rule — the per-window `host_swap_pressure` event row stays the
  alerting channel for it.
