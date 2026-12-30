kind: Added

- `hscc template apply <name> --confirm --take-node <node>` — one command to
  switch a single node out of its current unit and into the new layout
  (MEDIA 09, t_eaba8f04; design `docs/design/media-4node-shape-t_5cb98093.md`
  §3). Until this flag, the switch was the M8 two-command dance: a teardown
  that dropped the node's `serving.json` record, then the apply — because
  `resolve()` refuses to place a family on a node another family reserves,
  and that guard runs before apply's stop-pass can tear anything down.

  The reclaim runs FIRST, before any write: the node must be reserved in
  `serving.json`, must not be the orchestrator's, must hold exactly one unit
  that runs on that node alone, its chat family must keep a healthy unit, and
  its backend must read ZERO requests in flight — an unreadable in-flight
  count refuses too (fail closed, no override flag). A media unit is
  additionally checked against its job store (`GET /v1/videos`) and refuses
  while a job is queued or rendering. It then stops that unit through
  node-pause's own span-aware exec path and removes the record — the same
  checkpoint `tests/test_media_4node_layouts.py` defines as `resolve()`'s
  precondition — and continues a normal apply. A failed apply re-runs the
  stopped unit; a reclaim whose record removal fails rolls back on the spot.

  Caps are untouched by this flag: `--force-caps` and the two operator env
  vars remain the only caps movers (t_598fae61), and `--take-node` never
  implies `--force-caps`.
