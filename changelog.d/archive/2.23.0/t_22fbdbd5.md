kind: Fixed
task: t_22fbdbd5

- **"no available worker nodes" now names the blockers** (MEDIA 08,
  t_22fbdbd5). The 3node-flux2-media placement check failed on the live
  fleet with `(pool=[], claimed=[])` while both workers sat occupied in
  serving.json — the double-provision guard had dropped them, but the
  message blamed an empty pool, indistinguishable from a broken resolver
  or a cluster with no workers (the exact confusion
  test_validate.py:11-13 exists to prevent). `resolve()` now appends
  `blocked=<ip>-><family>` per reserved node the guard dropped, so
  'occupied fleet' reads differently from 'no workers' and 'resolver
  broken'. Workers absent from the cluster entirely keep the exact old
  message byte-for-byte. No placement behaviour changes: the same
  guard, the same verdict, now legible. Pinned red-first, incl. the
  shipped draft resolving clean on an idle cluster (the declaration
  itself is placeable — 0.25/0.70 fractions are not involved).
