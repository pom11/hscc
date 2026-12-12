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

- F34.1 HYPOTHESIS KILLED BEFORE WINDOWS WERE TOUCHED: last run's state.db
  (F5.1) had ZERO phone-message rows and ZERO admissions — a 90s window
  cannot be the bug when the row never lands at all.
- F34.2 MEASURED (full isolated stack, home /tmp/hscc_qa_b34, isolated
  `hermes serve --isolated` on 127.0.0.1:9312, token pinned, driver
  `/api/pty?resume=<SID>`, send at t+41.5s): USER ROW in state.db at t+46.7s
  (~5s after submit), `session_admissions` count 1, ASSISTANT reply row at
  t+51.8s. No window or wait-logic change was needed — the 90s window is
  ample once the seed uses a profile the gateway serves.
- VERDICT B3/B4: NOT harness-window bugs, NOT model-latency artifacts:
  same root cause as B5 (seeded `profile_name="hscc-orch"` vs the isolated
  gateway serving only `default`). The TUI-side resume of that session
  refuses the same way as the CLI side (RESUME_GONE), the typed message is
  never admitted, so nothing advances the feed or the store — B1/B2 stay
  green because they only prove the WS write path.

## Verdict + exit-code contract

ONE cause for all three reds: the probe seeds sessions with
`profile_name="hscc-orch"`, a profile that does not exist in the scratch
home, so 1.0.2 session authority refuses every resume (`profile_mismatch`)
and the submission surfaces as `resume required` (B5) or silently never
lands (B3/B4). Fix = probe change only, in
`hscc-api/tests_gateway/probe_04_e2e_continuum.py`:

1. `seed_named_session()` / `_seed_named()`: pass `profile_name="default"`
   (the scratch home's own profile). C-section `wallproj` seeds included.
2. B5 assertion: stop accepting an echoed prompt token (F5.5); ask the
   resumed session to reproduce the FIRST seeded user message verbatim
   (unique text not present in the prompt) and assert on that.
3. B3/B4: keep the 90s window as-is (measured 5s end-to-end); optionally
   also assert `session_admissions` advanced, to separate admit-failure
   from reply-latency on any future regression.
4. Exit-code contract: unchanged (probe prints N/13; non-zero discipline is
   the caller's). Document in the docstring: the scratch home's sessions
   MUST be seeded under the profile the isolated gateway serves; under
   1.0.2 a foreign profile_name is refused resume by design
   (gateway/run_inbound.py:1325, session_api.py:274).

Evidence scripts (workspace root, reusable): `qa_seed.py` (profile arg),
`qa_b5_run.py`, `qa_b34_run.py` (full timeline). Homes used:
/tmp/hscc_qa_b5, /tmp/hscc_qa_b5d, /tmp/hscc_qa_b34, port 9312 — live 9119
never contacted, operator ~/.hermes never written.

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
- F5.4 MEASURED: same flow, seed `profile_name=default` (home
  /tmp/hscc_qa_b5d): exit 0, `E2EPHONE_7f3a9c2e CONTINUED_OK` echoed — the
  gateway accepted the submit, no refusal logged. VERDICT B5:
  probe-harness defect — the probe seeds sessions under a profile
  (`hscc-orch`) the isolated single-profile gateway does not serve, so the
  1.0.2 authority refuses resume (`profile_mismatch` → RESUME_GONE, thin
  client then submits unsubscribed → `resume required`). Probe fix:
  seed with the scratch home's own profile (`default`), or provision the
  profile in the scratch home. Not a hermes defect, not a session_controls
  config gap on the isolated serve itself.
- F5.5 NEW WEAKNESS surfaced by the green run: the model replied
  "E2EPHONE_7f3a9c2e CONTINUED_OK" while explicitly stating it FOUND no such
  tag in history — it echoed the tag from the prompt. B5's
  `PHONE_TAG in stdout` assertion can go green WITHOUT proving retrieval.
  Probe fix: ask for something only obtainable from the seeded history
  (e.g. print the FIRST user message verbatim), never a token the prompt
  itself carries.

## VERIFIED

Full PATCHED probe, fresh isolated home /tmp/hscc_qa_full + isolated
`hermes serve --isolated` 127.0.0.1:9212 (qa_full_run.py):
**RESULT: 13/13 checks passed, PROBE_EXIT 0** — including B3 (feed
advanced), B4 (phone row in state.db), B5 (verbatim retrieval proof,
phrase absent from the prompt). Residual non-blocking stderr worth its own
card later: `gateway: failed to release turn lease on ...:
hermes_state.SessionDB has no attribute '_session_turn_lease_key'` — a
1.0.2 retired-private-method survivor in the driver's cleanup path; it did
not affect the outcome.
