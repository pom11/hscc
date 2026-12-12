# probe_04_e2e_continuum — B3/B4/B5 residual triage (card t_4a881570)

Task: decide whether B3/B4/B5 are probe-harness bugs, an isolated-serve
session-controls config gap, or expected-under-worker-model behaviour, with
evidence. Isolated scratch homes/ports only; live 9119 never touched.

Base: PR #971 head `ad937116` (branch `wt/t_efae17c0`), worktree
`qa/t_4a881570` @ .workspaces/t_4a881570/hscc.

## Findings so far

- F0.1 The 1.0.2 gateway refuses `prompt.submit` with
  `permission_denied field=subscription detail=resume required` whenever the
  submitting WS connection has no `session.resume` subscription for that
  session id — `gateway/session_controls.py:1005-1006` (`submission()`
  raises when `ref.session_id not in self.subscriptions`; constant in
  `gateway/session_contract.py:11`). So B5's log line means: the CLI client
  submitted a prompt for a session it never resumed on that connection.
- F0.2 The scratch-home gateway that logged the refusal was
  `gateway run --quiet --idle-exit --sessions-only` (CLI autostart,
  gateway.pid argv), profile=default.

## B3/B4 (reply-window residuals)

TBD — measuring.

## B5 (CLI --continue refused)

- F5.1 RESIDUAL STATE OF LAST RUN (read from a copy of
  `/tmp/hscc_e2e_home/state.db` @ scratch `t4a881570/state.db`): only the two
  probe-seeded sessions exist; the named session has exactly its 2 seed rows;
  **no `E2EPHONE_7f3a9c2e` message ever landed**, `session_admissions` is
  empty. So B4 was NOT a slow-reply artifact — the phone message was never
  admitted into state.db at all. B3 ("feed advanced past the phone message")
  has the same root cause, not a 90s-window problem.
- F5.2 B5 REPRODUCES DETERMINISTICALLY, 2s of gateway uptime, fresh home
  `/tmp/hscc_qa_b5` (config.yaml model block → :4000, qa_seed.py
  `profile_name=hscc-orch`, title `hscc`): CLI prints
  `↻ Resumed session 20260930_e2e_named_hscc "hscc" (1 user message, 2 total
  messages)` then `Error: permission_denied` + `session_id: ...`, exit 1.
  Gateway log one second later:
  `prompt.submit refused for profile=default: permission_denied
  field=subscription detail=resume required` (`/tmp/hscc_qa_b5/logs/gateway.log`).
- F5.3 Mechanism: `prompt.submit` requires a `session.resume` subscription
  for the session on the submitting connection
  (`gateway/session_controls.py:1005-1006`). `session.resume` of a session
  stored under a different profile scope raises
  `AuthorityRefusal('profile_mismatch')` (`gateway/run_inbound.py:1325`,
  `session_api.py:274`), and `profile_mismatch` is in `RESUME_GONE`
  (`hermes_cli/gateway_connection.py:28`) — the thin client keeps/abandons
  and submits anyway, answering with the bare `permission_denied`. The probe
  seeds `profile_name="hscc-orch"` while the isolated single-profile gateway
  serves only `default` (gateway_state.json:
  `multiplex_standalone_reason: only one profile exists`).
- F5.4 PENDING EXPERIMENT: same home + seed, but
  `profile_name=default` (qa_seed.py arg 2, home /tmp/hscc_qa_b5d).
  Green → B5 is a probe-harness defect (seed under the gateway's own
  profile); red → hermes thin-client issue, file upstream with F5.2 repro.

## Verdict + exit-code contract

TBD.
