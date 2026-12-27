# AUDIT — CLI + argparse (t_95a306d6)

Read-only audit of the `hscc` CLI surface: command truth (dispatch tables vs
`COMMAND_HELP` vs reality), argument handling (hand-rolled dispatch + the
`flightdeck.cli` argparse lane), and exit codes vs reality. Card:
`HSCC-AUDIT-2026-12` child (parent `t_b87673cb`). NO fixes inside this card —
findings only.

Known and NOT re-reported as new: the missing `doctor` verb on a help surface
(RT-2, card `t_5fb4db31`, branch `rt-2-doctor-cli-t_5fb4db31`).

## Method

- Read: `hscc-cli/hscc_cli/__init__.py` (wrapper), `hscc_daemon/hscc.py`
  (dispatch + help tables), `scripts/hscc_cli_help_audit.py` (the repo's own
  help-surface auditor), and the `flightdeck.cli` argparse seam.
- Repros: pytest-only, live under this repo's `tests/` tree in this card's
  worktree, per the 12:5x safety directive — `subprocess.Popen`/`run`
  monkeypatched and asserted, `HSCC_STATE_DIR` sealed to a tmp dir, no
  `:4000`, no `~/.cache/sparkrun`, no real `~/.hscc`.

## Findings

Repro file for F1–F6: `hscc_daemon/tests/test_cli_audit_t_95a306d6.py`
(this PR). All 10 audit tests + the 26 pre-existing
`test_check_repo.py` / `test_cli_arg_safety.py` tests pass together:
`46 passed in 0.74s` (uv env pytest, HSCC_STATE_DIR sealed to a scratch
dir, sparkrun fence reports no real exec reached). The audit tests pin
the WRONG behavior deliberately — a fix card flips each assertion to the
contract stated in its docstring.

### F1 — `hscc check --repo` with NO value silently reports the cwd's posture (may exit 0)
- **file:line** `hscc_daemon/cli.py:697-704` (extractor: `--repo` with no
  following value sets `has_repo=True`, leaves `repo=None`),
  `cli.py:745-799` (`_cmd_check_repo` never checks `repo is None`),
  `hscc_daemon/guard_posture.py:128-137` + `:124-125`
  (`posture(repo if repo else default_repo())` → `os.getcwd()`).
- **business logic** The extractor's own docstring (`cli.py:682-684`)
  states the contract: "`--repo` with no value is an error the caller
  surfaces — silently defaulting to cwd would hide a typo in the one
  command whose whole point is the posture HERE." No caller surfaces it.
  So `hscc check --repo <path>` mistyped to `hscc check --repo` reports
  the posture of whatever directory the operator happens to stand in —
  and exits **0** when that cwd is armed: a false green on the
  address-guard posture check of a different repo.
- **repro (run, green)** `TestCheckRepoNoValue::test_bare_repo_silently_defaults_to_cwd`
  and `::test_repo_before_flag_consumes_nothing` — both show `posture()`
  invoked with `repo=None` (⇒ cwd default), exit 0, and in the
  `--repo --json` shape a machine caller receives a confident
  `{"state": "armed"}` for a repo it never named.
- **severity** HIGH (correctness of a safety-gate verdict; no fix card known)
- **CONFIRMED**

### F2 — a failed plain `hscc check` exits 0
- **file:line** `hscc_daemon/cli.py:881-896` (single stream: prints
  `Result: FAIL`, returns `None`), `cli.py:858-879` (`all`: prints the
  FAIL table, bare `return`), `cli.py:898-903` (default dgx: same),
  dispatch `hscc_daemon/hscc.py:3462-3466` (`cmd_check(*args[1:])` —
  return value not wrapped, unlike `notify`/`unit-emit`/`update`).
- **business logic** A health-check verb must report failure where a
  caller can key on it. Its own sibling lane spells that out
  (`cli.py:727-731`: "…are all non-zero so scripts/cron can key off
  it"), and `hscc verify` exits `0 if ok else 1`
  (`hscc_daemon/hscc.py:2580`). The plain lane prints FAIL — or swallows
  a check exception as `Error: …` — and leaves the shell at 0.
- **repro (green, pins the wrong rc)**
  `TestCheckFailExitsZero::test_single_stream_fail_prints_fail_but_rc_zero`,
  `::test_check_all_fail_rc_zero`, `::test_check_exception_rc_zero`.
- **severity** MEDIUM (every script/cron that chains `hscc check && …`
  keys on a signal that is never there)
- **CONFIRMED**

### F3 — any unrecognized token to `check` silently RUNS the DGX check, exit 0
- **file:line** `hscc_daemon/cli.py:830-903` — `_cmd_check_impl(stream)`
  has exactly three branches: `stream == "all"`, `stream in check_map`,
  and a catch-all default that runs `check_dgx()` — the one comment in
  the file calls "the most expensive probe in the fleet"
  (`cli.py:812-813`). No branch errors on an unknown name.
- **business logic** An unrecognized stream is a usage error. The repo's
  own adopted rule (F6, `tests/test_cli_arg_safety.py`): an
  unrecognised token "must be REFUSED", precisely because fallthrough
  into the executing branch was a shipped incident (`cluster up --help`
  started the fleet). Here a typo'd name — `hscc check gatewayy` — pays
  for a full live DGX sweep and exits 0 as if the requested check ran.
- **repro (green)** `TestCheckUnknownStreamFallsToDgx::test_typo_stream_runs_dgx_check`
  (stubbed `check_dgx` records the run). Sharpest shape:
  `::test_advertised_theme_flag_becomes_the_stream` — the top-level help
  footer (`hscc.py:511`) advertises `--theme dark|light` "after any
  command", so `hscc check --theme dark` feeds `stream="--theme"`
  (`hscc.py:3466` forwards the raw tail) and a palette preference runs
  the default live sweep, exit 0.
- **severity** MEDIUM (wrong-work + cost on a typo; never a wrong
  verdict — the DGX check's own result prints honestly)
- **CONFIRMED**

### F4 — stray tokens and a lone `--json` are silently dropped (no `--repo`)
- **file:line** `hscc_daemon/cli.py:735-742` — `leftover` from
  `_extract_repo_flag` is only inspected in the `--repo` branch
  (`cli.py:754-759` refuses there, correctly); without `--repo` extra
  positionals vanish, and an extracted `json_mode` is discarded by
  `_cmd_check_impl`, which has no JSON path.
- **business logic** Same refusal rule; the `--repo` branch proves the
  author's intent. `hscc check dgx extra` and `hscc check --json` run
  the human DGX path at exit 0 — a `--json` caller gets prose (and F2
  hides the rc).
- **repro (green)** `TestCheckStrayTokensSilentlyDropped::test_extra_positional_dropped`,
  `::test_json_without_repo_silently_dropped` (the output is not parseable JSON).
- **severity** LOW-MEDIUM
- **CONFIRMED**

### F5 — the documented stream list is a stale subset of what dispatches
- **file:line** `hscc_daemon/hscc.py:549` (`COMMAND_HELP["check"]`:
  "streams: dgx gateway local heartbeat nas watchdog triggers") vs the
  dispatcher's `check_map`, `cli.py:839-856` — which also serves
  `idle`, `workers`, `engine_wedge`, `dispatcher` — plus the `"all"`
  meta-branch at `cli.py:858`.
- **business logic** F5-surface-honesty as the repo enforces it for
  verbs (`hscc.py:420-432`: the help line must name every dispatched
  verb and nothing it refuses). Here four live streams and `check all`
  hide from `hscc check --help` / `hscc help check` — a reader cannot
  discover them, and a typo'd guess instead falls into F3's default.
- **repro (green)** `TestCheckHelpStreamListTruth::test_documented_streams_are_a_subset_of_dispatchable`
  (word-boundary regex against the real `COMMAND_HELP` text).
- **severity** LOW (intentionality UNVERIFIED — no comment marks the
  four as internal-only, unlike e.g. `unit-emit`, whose exclusion is
  explicitly commented at `hscc.py:3479-3484`)
- **CONFIRMED** (drift), intent UNVERIFIED

### F6 — `--theme` is advertised "after any command" but is consumed by only some verbs
- **file:line** claim at `hscc_daemon/hscc.py:511` ("Theme: add
  `--theme dark|light` after any command to pick a palette"). Consumers
  call `_strip_theme_arg` only where it is called: the five bare
  handlers (`hscc.py:2525, 2587, 2618, 2640, 2669`), the cluster parser
  path (see `test_cli_arg_safety.py::test_theme_flag_is_still_tolerated`)
  and a few group modules (`kanban_cli.py`, `autodown_cli.py`,
  `kanban_blocked.py`). `hscc_daemon/cli.py` — the whole
  start/stop/status/check/watch/triggers/notify/log/plist family — never
  imports it (`_strip_theme_arg` grep: 8 files, cli.py not one), and
  their console is `_console()` with auto-detect only (`cli.py:31-37`).
- **business logic** A flag advertised CLI-wide either works CLI-wide or
  the advertisement must name its scope. For `status`/`log`/`triggers`
  the token is silently ignored (palette never changes); for `check` it
  actively misparses (F3's repro); `hscc --help` itself is the claim
  that sends operators to type it.
- **repro** The misparse shape is reproduced green in F3
  (`test_advertised_theme_flag_becomes_the_stream`). The "never
  consumes" side is a static grep claim (call sites above), not a
  behavioral pin.
- **severity** LOW
- **CONFIRMED** (misparse) / grep-evidenced static (no-op family)

### F7 — `hscc watch <typo>` watches nothing, silently, forever
- **file:line** `hscc_daemon/cli.py:906-914` (`cmd_watch` → thin
  passthrough) → `hscc_daemon/daemon_ops.py:437-477` — with
  `stream="gatewayy"` line 459 tails exactly that name; line 462 opens
  the non-existent `STATE_DIR/gatewayy.json`; line 472-473 swallows
  `FileNotFoundError`; the loop never prints and never exits (Ctrl-C
  only).
- **business logic** Same refusal rule as F3/F4: an unknown stream at a
  watch verb is a usage error, not an infinite silent no-op. An
  operator told "Watching gatewayy streams" and shown nothing for
  minutes has no signal that the name is wrong.
- **repro** code-read, straight-line path above; no behavioral test
  pinned this card (needs a STATE_DIR sandbox + bounded interval to
  prove "silent" — a fix card should pin it when refusing).
- **severity** LOW
- **CONFIRMED** (code read), UNVERIFIED by test

## Scope NOT covered by this card (LEFT for follow-ups)

Read at orientation level only, no findings claimed either way:
`notify` (rc *is* propagated via `sys.exit(cmd_notify(...))`,
`hscc.py:3473-3475`; its arg handling inside `notify_cli` unread), the
group modules (`api_cli`, `autodown_cli`, `merge_queue_cli`,
`cards_live`, `orchpad_cli`, `main_cli`, `_handle_orch`, `_handle_node`),
the flightdeck argparse lane behind `hscc project`
(`hscc.py:2845-2918` — its only non-argparse seam is the
`_PROJECT_SUBGROUP_VERBS` promotion, which consults the live parser and
steps aside on collision, read clean), and
`scripts/hscc_cli_help_audit.py`'s own probe results (a full walk costs
135-400 s of CLI spawns and is owned by the `scripts` test leg —
`hscc_daemon/tests/test_cli_help_surface.py`). The
TOP_LEVEL_COMMANDS × COMMAND_HELP × dispatch equality surface is gated
by `test_toplevel_cli_help_f5.py` /
`test_surface_coverage_gates_t_c13de3cc.py` and showed no gap reachable
without running the full audit.

## Summary

7 findings, 0 Critical claimed. Highest: **F1** — a mistyped
`hscc check --repo` gives the *cwd's* guard-posture verdict, exit 0,
violating the extractor's own stated contract. Fix-shape for the whole
family is one rule the repo already adopted post-incident (F6 /
`test_cli_arg_safety.py`): unrecognized argv is a usage error (exit 2),
never a fallthrough into the executing branch.

## Findings NOT taken / rejected during verification

- **`hscc advanced` exits 1 with "Unknown command"** — looked like a
  dispatched-but-missing verb; rejected. `hscc.py:817-820` documents it
  as a help TOPIC, deliberately not dispatchable ("advertising it here
  would be the F5 dead-command finding pointed the other way"). Working
  as designed.
- **bare verbs fall through to "Unknown command: <cmd>"** —
  `verify/stats/throughput/autoscale/escalate` are called without
  `sys.exit(rc)` at `hscc.py:3398-3415`, which LOOKS like a fallthrough
  into the unknown-command else. Rejected: every one of those handlers
  terminates in an internal `sys.exit(…)`
  (`hscc.py:2580, 2611, 2629, 2658, 2696`), so control never reaches the
  else.
- **missing top-level `doctor` verb** — known, RT-2 (`t_5fb4db31`,
  branch `rt-2-doctor-cli-t_5fb4db31`), not re-reported. One extra
  pointer for that fix: `hscc.py:707` (orchpad COMMAND_HELP) already
  tells operators "`hscc doctor` shows its row" — a live reference that
  404s today.
- **`hscc main status --json`, `hscc autodown status --json`** —
  CHANGELOG "machine contract" mentions are those groups' own
  namespaces, not top-level `hscc status`; no top-level caller of
  `hscc status --json` found in scripts/apps. Not a finding.
