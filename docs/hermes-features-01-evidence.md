# HERMES FEATURES 01 — evidence per §1 row (card t_d33fa357)

Base: origin/main @ 74251b4b06 (v2.23.0, hermes runtime v1.1.1 live since 28 Dec 02:05).
Source: the fleet decision table for the v1.1.0/v1.1.1 feature surface (not
vendored into this repo). Law honored throughout: **no trial on the live
home** — trials run in a scratch home only; the switches they need are listed
at the bottom, unset in shipped config.

Runtime facts measured this run:
- `hermes --version` → `Hermes Agent v1.1.1+14.gc3135e3.dirty` (install `/Users/<operator>/.hermes/hermes-agent`).
- Tool-policy runtime enforcer exists: `approval/tool_policy.py` — `approvals.tools`
  maps `{name-or-glob[(arg=glob)]: allow|ask|deny}`, strictest verb wins, enforced
  at both dispatch funnels, **fails closed**, and a deny holds even under
  `--yolo` / `approvals.mode: off`. A dry-run explainer (`explain_tool_call`) ships
  with it — the wiring PR can prove each rule with it before enabling.
- `hermes tools list` on the live home: toolsets are flat names (`web`, `terminal`,
  `delegation`, `cronjob`, `computer_use` …); plugin toolsets register per-home.

| # | Row (decision) | Status | Commit | Evidence |
|---|---|---|---|---|
| 1 | Tool allow/ask/deny policy (LIVE writes blocked for workers; cluster tools = main orchestrator + hscc surface; mail/Teams deny) | LEFT (design already answered by sibling) | — | `docs/hermes-features-01-tool-permissions.md` (t_173988a7, merged to main during this run) already answers the mechanism from the shipped v1.1.1 tree: `approvals.tools` is a hard config-side gate on tool dispatch, refusals never hang a worker; named ceiling — anything reachable through `terminal`/`execute_code` needs containment below the tool layer (our existing headless remote-write gate covers that). Remaining slice = the bootstrap wiring itself: per-profile-class `approvals.tools` maps (workers deny the 32 cluster tools + `sparkrun_exec` — today these are ALSO registration-gated to `<main>` via `cluster_tools_allowed`, t_e98c6ad4 R3/D-B, so the policy is the second belt; all homes deny the mail/Teams connector surface `connectors__<app>__<tool>`), proved per-rule with hermes' own dry-run explainer before enabling. |
| 2 | Background long-chat summaries on our own model, load measured | SHIPPED (pin) / trial LEFT | 554b2b32c7 | Switch = `compression.prepare_ahead` (v1.1.1 default True — "write the next summary in the background near the trigger"), pinned True fleet-wide so an upstream flip can't silence it. Summaries ride the compression auxiliary request path (`auxiliary.compression`), i.e. our own model unless overridden. Extra-load number NOT yet measured (needs a forced-compaction run on a scratch home; count summarizer calls in `logs/agent.log` usage rows) — trial LEFT. |
| 3 | 6 h network-drop survival vs orch-waker stall rule | LEFT (mechanics captured) | — | Drop-survival is runtime behavior (gateway boot auto-resume + `delegation.resumable_ttl_hours=48` / `max_resumable=32`, `auto_resume` default OFF). Our stall rules do NOT key on turn latency: autodown's wake-stall fires on `state=waking` with NO live lock holder, 2-tick debounce (`hscc_daemon/autodown.py:1709,1935-2138`); a HUNG turn KEEPS its lock, so it is reclaimed only by the dispatcher stale-timeout path, not by the wake rule. The 6 h trial must prove the hung-then-resumed turn still trips a reclaim — needs a real drop window. |
| 4 | Goals stay 20; one orch trial at 60 | SHIPPED (20) / trial LEFT | 836413d59e + this PR's review commit | `goals.max_turns` pin flipped 250 → 20 (upstream default is 250 since v1.1.0; the 2.23.0 stage pinned 250 as its then-default into every home that had none). Review follow-up: the stage now also converts a value of EXACTLY 250 to 20 ONCE (that stamp, not an operator number), reported on the stage line, file backed up as today — any other number, 60 from the trial included, stays. Tests 15/15 green (250→20, 60 stays, absent→20, second run no-op). The 60-trial stays LEFT as an explicit per-home override (trial-switch list below). |
| 5 | Helper-agent queue — respect 10/3 caps or ship OFF | SHIPPED OFF | a07ae18c85 | Queue = `delegation.max_tasks_per_call` (0 = per-batch limit only; raise to queue). 10/3 = `kanban.max_in_progress`=10 / `max_in_progress_per_profile`=3 (`hscc-bootstrap/enable_plugins.py:98-99`, propagated + doctor-checked by 2.23.0). Queue never proven against those caps on this cluster → pinned 0 (OFF) explicitly. |
| 6 | Plugins → hermes_sdk toolkit migration plan | LEFT | — | The import inventory is the sibling card's deliverable — HF-02 t_9a675812 (approved at PR #1136, 27 Dec). Migration sequencing onto the `hermes_sdk` toolkit before the v1.3.0 cut is a scheduling task for the orchestrator, one plugin per card; `hermes plugins validate` reports per-plugin host-compatibility. |
| 7 | LSP trial: one Dart + one Python worker, Mac memory measured | SHIPPED (off) / trial LEFT | 554b2b32c7 | `lsp.enabled` pinned False fleet-wide. Trial (LEFT): flip `lsp.enabled: true` on ONE Dart + ONE Python worker home; measure the analysis daemons' RSS (idle-timeout is 600 s by default, so capture during a live session). `lsp.install_strategy` default `manual` — servers land in `<HERMES_HOME>/lsp/`, no silent npm. |
| 8 | suggested-prompts / proactive-jobs / plugin auto-update OFF in bootstrap | SHIPPED (2.23.0) — verified | (e31de8a474, 2.23.0) | Already pinned False fleet-wide by the 2.23.0 pin stage: `display.prompt_suggestions`, `cron.proactive`, `plugins.auto_apply` — present in `pin_settings.py` PINNED table, 15/15 tests green on this base. Nothing further to ship. |
| 9 | Commands no longer see secrets — flows/sandbox keys only inside the run | LEFT | — | Not yet located as a single config switch; hscc dispatch injects worker env at spawn (gateway plist / launchd env preserved by `preserve_gateway_env.py`). Needs a scratch-home worker run proving a dispatched flow/sandbox run still sees its keys in-process while `quick_commands`/hooks do not. |
| 10 | skills.sh / ClawHub removal — one-time installed-skills check | Measured; cleanup LEFT | — | Sweep of `~/.hermes/skills/` + `~/.hermes/profiles/*/skills/`: no installed SKILL references clawhub or skills.sh. Stragglers found: five orphan `skills_sh_search_*.json` index-cache files under `~/.hermes/skills/.hub/index-cache/` — dead cache from the removed feature; removal is a live-home delete (LEFT). |

Exclusions honored: NO ssh-to-machines, NO computer-use / voice / cloud / mobile.

## Trial-scoped switches (LEFT — never shipped, never touched on a live home)

1. `goals.max_turns: 60` — only for the one orch running the 60-turn trial (row 4).
2. `lsp.enabled: true` — only for one Dart + one Python worker home, RSS
   measured during a live session (row 7).
3. `delegation.max_tasks_per_call: <N>` — only inside a helper-queue trial
   capped against the 10/3 dispatch caps (row 5).
4. 6 h drop trial (row 3) needs NO shipped switch (survival is automatic in
   v1.1.1); if the trial extends to delegation children resuming across the
   drop, that extra knob is `delegation.auto_resume` (default false) — set
   only inside the trial home, and only after the base trial is measured.
5. Row 10 stragglers: `~/.hermes/skills/.hub/index-cache/skills_sh_search_*.json`
   (five files) are dead cache from the removed marketplace — a live-home
   cleanup, recorded here as a measurement, not a config value.

All fleet pins apply via the 2.23.0 bootstrap stage
(`hscc-bootstrap/pin_settings.py`, re-run is a byte-for-byte no-op when pinned).
