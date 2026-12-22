kind: Fixed
task: t_1df8accd

* The `sparkrun reservations` doctor row now reads the reservation ledger only on the control host — where the sparkrun client actually runs. The per-node leg had answered UNVERIFIABLE on all four DGX nodes, every doctor run, forever (`sparkrun CLI not found on this node`): nodes are targets of sparkrun's remote execution, not sparkrun clients, so they hold no ledger and no owner pids for a probe to judge. A row that can never verify is noise, not coverage — it is removed rather than retried around.
---
kind: Removed
task: t_1df8accd

* The node-side surface of `doctor_sparkrun_reservations` (`remote_command`, `check_host`, the clusterlib ssh transport, and the base64 shell payload that only served them) is gone, pinned by attribute-level and AST-level tests so a second transport for a leg that can never answer cannot creep back. `run_doctor_fix()` loses its `ssh_factory` parameter; the release half keeps its one seam (`local_runner`) and still never deletes on an unanswered probe.
