kind: Added

- **`orchpad_overview` agent tool (main orchestrator only) and
  `GET /v1/orchpad/overview`.** A read-only cross-pad view over every
  orchestrator pad. Per the operator re-scope, hscc adds no overview logic of
  its own — both surfaces delegate to the standalone orchpad CLI's own
  `show --all-under <profiles> --json` (orchpad O4, orchpad 0.2.0) through one
  shared backend, `hscc_daemon/orchpad_overview.py`, so the tool, the route
  and the operator's terminal cannot disagree. A host without orchpad answers
  `ok: false` with the reason, never an error.
