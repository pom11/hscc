# template apply: never hand `--ensure` to a unit sparkrun already reports as running

`hscc cluster apply` against a fleet whose units were already up could spend a
full `PROVISION_TIMEOUT_S` (900 s) per unit: `sparkrun run --ensure` on a job
that is already running prints `Job already running` and then blocks in its
readiness observation — which needs a fresh first inference TOKEN from a launch
that already happened. It cannot succeed by construction; the live case hung on
every worker in serial.

The apply launch loop skipped the call only when the HTTP serving probe ALSO
answered (`already_running_same AND _span_already_serving`); a unit whose
`/v1/models` was empty/slow (mid-load, cold cache, transient net) fell through
to the hang. Now ANY unit the `sparkrun status` sweep already attributes the
wanted recipe to is skipped when not force-recreating — the probe stays as a
faster path, no longer a gate.

Also added: a test-proven hard bound on the apply loop's sparkrun launches —
a fake subprocess that never exits is cut off at `PROVISION_TIMEOUT_S`
(deterministic fake, no real fleet, no timeout-widening).
