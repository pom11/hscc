kind: Added
task: t_a51cbbed

Disk watermarks, named before they bite. A data volume that bottomed at
178 MiB free silently crashed ~7 workers and blocked the replay gate with
nothing on any surface naming the cause. New daemon stream `disk`
(hscc_daemon/disk_pressure.py, 60 s): one read-only statvfs per tick, a
named WARN condition under `WARN_FREE_BYTES` (15 GB) logged once per
episode with a clean recovery line, a `refuse` condition under
`REFUSE_FREE_BYTES` (5 GB); the stamp carries the measured free bytes.
`hscc status` gains the `disk` row plus an always-printed line naming
both watermarks and the current reading. The dispatcher-side clause
(refuses new card starts under 5 GB, cards stay ready, nothing
half-started) ships as hermes carrier 0019. No delete and no cleanup
logic anywhere — measurement and two thresholds only.
