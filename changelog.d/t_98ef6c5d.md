kind: Fixed
task: t_98ef6c5d

## merge-queue: `add` now refuses a queue that can never drain

`hscc merge-queue add <project> <pr>` wrote straight to the ledger, so an
entry queued onto a disabled (`no gates`) or unregistered project was a
permanent orphan — no tick reaches a disabled project's FIFO, so nothing
claims it, retries it, or clears it. Measured: PR pom11/orchpad#9,
enqueued 6 s before a hand-merge, sat as a stuck `queued=1` for 4 days
(W3 audit, C3).

`add` now refuses with exit 1 when the project has no registry entry or
its queue is not effectively enabled, naming the two real fixes (declare
`merge_queue.gates`, or `hscc merge-queue enable <project>`, then
re-add). The hold guard's pattern, one layer over: policy at the CLI,
`add_to_queue` stays a pure ledger primitive. An enabled-but-paused
project still accepts (pause keeps entries for resume by design).
