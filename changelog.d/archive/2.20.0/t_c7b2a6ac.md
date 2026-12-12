kind: Changed
task: t_c7b2a6ac

* Release-plan instructions renamed to the 1.0.2 command names: the two
  `/reload-mcp` mentions in `docs/RELEASE-PLAN-hermes-1.0-deps.md` now read
  `/reload mcp`. Tree-wide grep for `/reload-skills` and `/heartbeat`-as-command
  found no other live hits — every remaining `heartbeat` string is the HSCC
  daemon's own liveness file/stream naming (unchanged by 1.0.2) or a record doc.
