kind: Added
task: t_b6345dfc

* `hscc status` runs a reporting self-audit (RT-1, REPORTING-TRUTH): a
  check that cannot see is never read as clean. Any daemon stream that
  stays blind — never stamped, stamp older than verify's per-stream
  limit (`max(600, 2*interval + 90)`), `ok: null`, or a non-verdict —
  becomes a named finding after N consecutive blind passes: `row X has
  not verified anything since <ts>: <reason>`. N is `threshold_runs`
  (default 3, floor 1) in `~/.hscc/report-audit.json`; the moment a row
  verifies anything its count resets, and a row that merely saw a
  failure (`ok: false`) was NOT blind — it saw. Blind-run counters
  persist at `~/.hscc/report-audit-counters.json` (outside `state/`,
  which verify sweeps as streams); a self-audit that cannot run prints
  `self-audit unavailable: <why>` instead of going silent.
  42 new tests pin the N-threshold, the naming, the verdict law,
  reset-on-verify, and the status surface itself.
---
kind: Docs
task: t_b6345dfc

* `docs/ops/report-self-audit.md`: the blind-row law, the N knob, the
  two files the audit owns, and the follow-up card's scope
  (fleet-check/doctor-row wiring of the same core). Indexed in
  `docs/README.md`.
