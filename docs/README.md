# docs

HSCC follows a doc-driven flow: **spec → plan → build**, with the plan's
checklist as the acceptance contract the reviewer checks against.

Internal design specs and per-workstream implementation plans are kept **local
and untracked** (under `docs/superpowers/`, gitignored at `.gitignore:60`) —
they're working documents, not part of the published repo. The shipped record
of what changed lives in the top-level [`CHANGELOG.md`](../CHANGELOG.md) and
the GitHub releases.

**Authoring an entry:** never edit `CHANGELOG.md`. Add one file per kanban
card at the repo root's `changelog.d/<your-task-id>.md` (see its
[`changelog.d/README.md`](../changelog.d/README.md)), and `[Unreleased]` is
generated from those fragments at release. The rule exists because the shared
`[Unreleased]` section had become a serial merge-conflict point for concurrent
cards.

## This index

Every tracked file under `docs/` is enumerated below — one line each: what it
is, plus a status. The claim is gated, not just declared: `readme_lint.py`
rule (4) (DOC-UNLISTED) fails when a tracked file under docs/ has no
backtick-quoted index entry here:

- **live** — current reference; trust it (re-verify claims before acting).
- **record** — historical record of a card/incident; kept for provenance,
  not current truth. Code and the live docs win on any conflict.
- **superseded** — replaced by something specific; the superseder is named
  inline.

Find a file by what it is: [Reference](#reference) · [Roadmap &
handoffs](#roadmap--handoffs) · [Investigations & top-level audits](#investigations--top-level-audits)
· [design/](#design) · [ops/](#ops) · [template-examples/](#template-examples) ·
[verification/](#verification) · [reports/](#reports) · [audits/](#audits).

## Reference

- `docs/README.md` — this index. **live**
- `docs/API.md` — `hscc api` HTTP surface: endpoints, auth, payloads, CLI. Referenced from the root README. **live**
- `docs/DESIGN-api.md` — design spec for the external-app HTTP API (stdlib, Tailscale-bound, token-auth, `speak` field); the reasoning behind `API.md`. **live**
- `docs/DESIGN-template-explicit-placement.md` — schema-v3 template design: explicit `nodes:` placement + `routing:` blocks; shipped in v1.7.x and the basis of every template since. **live**
- `docs/DESIGN-probe-before-write.md` — delegation routing + the probe-before-write guard: why `delegation.model` is written from what the worker proxy actually serves (`/v1/models` probe) instead of the routing alias, the two-registries 404 trap, and the one probe contract for the whole fleet. Extracted out of `hscc-cluster/README.md` (R4). **live**
- `docs/DESIGN-tmux-turn-stop.md` — design spec for stopping a tmux-delivered chat turn (1064-F6): per-project turn registry, `repl_inject.stop_turn` gate chain, never-swallow interrupt, honest five-way ack. Design only — implementation card pending. **record**
- `docs/PROJECT-COMMANDS.md` — old↔new command mapping (`flightdeck …` → `hscc project …`) and naming notes; the sanctioned survival list for the legacy name. **live**
- `docs/FLEET.md` — how the fleet is organised: role specs and the profile generator (layered SOUL), the review loop, the autonomy flag, failure escalation, and the launchctl ops lore. Linked from the root README. **live**
- `docs/WHY.md` — why HSCC exists: the gaps stock Hermes leaves open (cluster control, role roster, review dispatch, autonomy, bootstrap) against what HSCC adds, plus a worked end-to-end example. Linked from the root README. **live**
- `docs/COMPAT-7.30.md` — compat audit of hermes-agent upstream v2026.7.30 (v0.19.1) vs the HSCC fork+patches (patches 0001–0006). **superseded** by `docs/audits/NOTES_t_507108a7.md` (patches re-carried onto v2026.9.11); the live pins live in `hscc-bootstrap/runtime-versions.json`. **record**
- `docs/hermes-017-new-features.md` — feature digest of hermes-agent 0.17.0 (kanban lifecycle hooks etc.) as adopted by HSCC. **superseded** by later runtime bumps (pin is v2026.9.24 per `hscc-bootstrap/runtime-versions.json`). **record**
- `docs/hermes-features-01-evidence.md` — HERMES FEATURES 01 (t_d33fa357): what each decided Hermes v1.1.1 switch ships as (goals 20, helper queue off, background summaries on, LSP off), the evidence per row and the trials still open. **live**
- `docs/hermes-features-01-tool-permissions.md` — HERMES FEATURES 01 (t_173988a7): whether Hermes v1.1.1 per-tool `approvals.tools` allow/ask/deny rules can enforce fleet rules without relying on agent memory — rule grammar and invariants, the four fleet-rule recipes (BC env, cluster-tools-for-two-profiles, no-mail/Teams, sandbox-publish), kanban-worker refusal behaviour (instant `BLOCKED:`, no hang), the terminal walk-around ceiling, and a scratch-HERMES_HOME proof. **live**
- `docs/hermes-plugins-v1.3.0-readiness.md` — register of every Hermes-internal import in the shipped plugins vs the `hermes_sdk` surface at the v1.1.1 pin (live-probed), which patches could become plugins, and one proposed card per plugin. Pinned by `hscc_daemon/tests/test_plugin_internals_register.py`. **active**
- `docs/UPSTREAM-kanban-wake-once-gate.md` — upstream proposal (t_f26d89c0): make one kanban event wake its recipient once across the two emitters — the hermes root cause (`uuid4` wake identity), the board-DB wake claim, and what `orch_waker` retires when it lands. **live** (pending upstream decision)
- `docs/UPSTREAM-memori-offline-startup-t_f28a2f97.md` — draft for the memori maintainers, a start without internet hangs (not posted)
- `docs/RELEASE-PLAN-hermes-1.0-deps.md` — release plan (review artifact, not executed): cut the shared runtime from `v0.23.0` + the seven-commit HSCC patch set onto upstream `v1.0.2` (the 2026-12-04 MCP registration-drift reconcile), safe pattern — venv moved ASIDE with `mv`, never `rm`; `apply_patches`; `ensure_memori_sdk.py --apply` on every env; dispatch caps 10/3 re-checked live; autodown stays disabled. Carries the exact inverse rollback, the cold-MCP acceptance check, and the six memori-line PRs (#932–#937) in scope. **live** (t_2fca5602)

## Roadmap & handoffs

- `docs/ROADMAP.md` — the live subproject roadmap: milestones with ids (`template-routing`, `template-engine`, `profile-provisioning`…), checked off as work lands. **live**
- `docs/ROADMAP.draft.md` — earlier snapshot of the same file (pre-v1.8.3/1.8.4 progress). **superseded** by `docs/ROADMAP.md`. **record**
- `docs/HANDOFF.md` — 2026-09-01 session-resume runbook (board triage, cherry-pick-verify-ship). Obsoleted by the current kanban dispatcher + this R-wave docs set. **record**
- `docs/TASK_t_7cc2e7d5_handoff-consume.md` — task doc consuming the session-ownership handoff design (app drives session 1:1). **record**

## Investigations & top-level audits

- `docs/INVESTIGATION-bot-mode-relevance.md` — whether hermes "Bot Mode" (v2026.8.16.2 era) fits HSCC's headless deployment. **record**
- `docs/INVESTIGATION-flightdeck-port.md` — design record of porting flightdeck into hscc (hscc became the single tool; the port shipped). **record**
- `docs/INVESTIGATION-per-project-profiles.md` — per-project Hermes profiles ("bots") vs project-linking for the EcoFire family. **record**
- `docs/audit/2026-12/AUDIT-ws-bridge.md` — t_dc2cb205: HSCC-AUDIT-2026-12 — ws-bridge + chat reconnect handling and message-loss windows (9 findings, 10 repros, 1 CRITICAL reproduced). **record**
- `docs/bootstrap-audit-1-install-audit.md` — bootstrap audit 1/3: install_payload / install_scripts / install_soul / apply_patches correctness + silent-failure hunt. **record**
- `docs/bootstrap-audit-2-correctness.md` — bootstrap audit 2/3: detect / doctor / enable_plugins / ensure_review_feature. **record**
- `docs/bootstrap-audit-3-preserve-serve-template.md` — bootstrap audit 3/3: preserve_autodown / serving_gen / suggest_template / install_triggers. **record**
- `docs/dispatch-assignee-validation.md` — t_d3c929aa: validation guard for dispatch `--assignee`. **record**
- `docs/hermeticity-audit-t_2985e00b.md` — hermeticity audit of the test suite. **record**
- `docs/load-smoke-reds-t_17c46ab9.md` — from-red ledger for the 2.23.0 plugin load smoke (PR #1118): the three run-red faces, one line each (symptom / root cause / fix location) — all three rig-side, none caused by v1.1.0 — plus the tag-identity and memori-protobuf-PINS faces. **record**
- `docs/qrscanner-audit.md` — QRScannerView screen audit (t_8320013b). **record**
- `docs/review_part2_5_READMEs.md` — README review part 2/5 (hscc_daemon, scripts, ios-app, templates, install), 2026-09-25. **superseded** by `docs/audits/README_REVIEW_2026-10-15.md`. **record**
- `docs/review_t_8ac9e87c.md` — README review (bootstrap, cluster, roles, api, commands), 2026-09-25. **superseded** by `docs/audits/README_REVIEW_2026-10-15.md`. **record**
- `docs/review_t_d20fb383.md` — README review (memori, memori_byodb, sparkrun-hermes), 2026-09-25. **superseded** by `docs/audits/README_REVIEW_2026-10-15.md`. **record**
- `docs/audit/2026-12/AUDIT-release-tap.md` — read-only audit of the release cut/fold/tag/tap tooling (fragment consumption truth, version-pin coverage, tap bump correctness); card t_59350eb0, 2026-12. **record**
- `docs/t_f109e7ea-findings.md` — app→CLI two-way findings: working/reasoning indicator + 1:1 session surfacing. **record**
- `docs/t_18318fd9-findings.md` — findings for the `hscc autodown status --json` flake: a foreground-mode WARN line from `daemon_ops.log` was prefixed to stdout's JSON; the fix is both sides (stderr for diagnostics, machine channel kept clean). **record**
- `docs/t_16eb73ab-profile-target-measurement.md` — t_16eb73ab STEP-1 measurement (measure-first, no code): the three profile-home sets (profile list / board-assignee census / homes already carrying payload), why the assignees census cannot isolate a board, and the dry-run baseline that framed the operator's target-profiles decision. **record** — the decision it gated shipped on t_32f97d20.
- `docs/t_32f97d20-target-profiles-seed.md` — t_32f97d20 seed derivation: the board-isolated rule behind `DEFAULT_TARGET_PROFILES` (distinct hscc-board assignees ∩ on-disk homes), the ghost exclusion, and the operator override file. **record** — the live truth is the constant in `hscc-bootstrap/install_payload.py` plus `~/.hscc/target_profiles.json`.

## design/

- `docs/design/2026-12-24-nested-projects.md` — nested projects: tree file, one-writer resources, waits across boards, briefs and decisions, plus the upgrade path and full check for existing installs. **live**
- `docs/design/node-pause-auto-resume-t_110adc1a.md` — decision trail for the daemon ending an expired node pause on schedule: why the tick body lives with the executor and the cadence in the loop's table, why the schedule is the overlay file read per tick instead of an in-memory timer, why the pass clears a pause only after the units are back (and never via the overlay's bulk expiry helper), and why it calls the shared resume policy rather than the verb's output. Three of those deliberately contradict the card's prose, and the file says which and why. **live** companion to `docs/ops/node-pause.md`.
- `docs/design/2026-11-20-widget-redesign.md` — operator picks for the apps 1.4 widget consolidation (5 widgets, native look): the design contract every later widget card builds against, landing pick-by-pick — Cluster C1 + the Monitor/Cluster Graph retirement (PR #487), Boards B3 + the Board Status/Projects retirement (PR #492). **live**
- `docs/design/2026-11-20-widget-redesign-mock.html` — clickable mock companion to that spec (one band per widget type at real sizes, with the sticky pick bar). **live** companion.
- `docs/design/2026-11-20-carplay-mock.html` — clickable mock for the CarPlay scene (card W5g of the same spec): six designs (A–F) drawn on a real 800×480 pt CarPlay canvas with sample data, each with template/shows/actions/updates/why and a sticky pick bar. The operator picked design C "Rows with gauges" (2026-11-20); the spec's **CarPlay** section cites this file as the shipped scene's visual reference (built in PR #509). **live** companion.
- `docs/design/2026-11-19-main-orchestrator-design.md` — design for the ONE main orchestrator (named at bootstrap, default `general`): its own board is the kanban default, cluster authority except LIVE publish, daemon-owned wake-ups, `hscc orch inject` to project orchestrators, `hscc notify` alert feed (`list`/`ack`; push dropped 2026-11-19). **live** (built as cards M1–M10).
- `docs/design/2026-11-19-merge-queue-design.md` — design for the daemon-owned local merge queue (MQ1): per-repo FIFO of green PRs in its own worktree, atomic ledger, rebase → gates → force-with-lease → squash merge, conflicts/red gates handed back to the card's worker. **live**
- `docs/design/2026-10-15-template-declarations.md` — spec: template-declared `endpoints:`, `proxy:` and caps ("the template is the declaration, apply is the writer"). **live** — and the doc's own **2026-10-19 addendum** supersedes its §2.3/§6.2 details (nested `gateways.litellm.router_settings` read order, engine file moved to `src/sparkrun/plugins/litellm/engine.py`, blessed defaults).
- `docs/design/media-serving.md` — media workstream M0 design: image/video model servers on the Sparks behind the `:4000` proxy (runtime per model, OpenAI facade contract, LiteLLM registration, template `kind`, VRAM co-tenancy, NAS staging, LAN-only boundary). **proposed** — the support matrix has since landed and grown (see next row).
- `docs/design/media-serving-support-matrix.md` — media serving support matrix: candidate image models × servers × quant formats on GB10 (2026-10-30 pass, PR #117 lineage), plus the **MEDIA 09 addendum (2026-12-27)**: the five video tasks (T2V/I2V/FLF2V/extend/V2V) × SGLang Diffusion `/v1/videos` task enum × per-model licence × the Hermes `video_generate` surface vs our `video_gen/openai_compat` plugin. **live** research record — every unmeasured-on-GB10 row is flagged UNVERIFIED inside.
- `docs/design/video-input-capability-spec.md` — the MEDIA-09b contract: the `video_input` capability entry (fields, registry placement beside `_MODEL_CAPS`), the SGLang Diffusion `task_type` wire enum (`V2V`/`F2V` canonical spellings, case rule, 400 text), the tool-input → wire-field mapping (`video_url`/`video_reference`, `source_request_id` consumed client-side — never a server field), and the MiniMax-H3 territory-block licence note. **contract** — spec only; the implementation card (t_53172652) follows it, no code lives here.
- `docs/design/media-4node-layouts.md` — media M8: the two PREPARED (never applied) 4node layouts — 3 text nodes + one image-or-video node. Root cause of the live `3node-flux2-media` validate failure (occupied nodes, not a kind defect), the deliberate 4/2 cap lowering and its restore, the operator way there and back, and how the proxy lists the media name without touching the 3 text aliases. **prepared** (fakes-tested only).
- `docs/design/media-4node-shape-t_5cb98093.md` — MEDIA 09 runtime shape design for `4node-media-*`: 4th-node placement and memory shares (image variant first, video second, never both), session/drain semantics on a chat↔media switch, the four ruled failover classes (zero text impact by construction), the exact pre-live A–E checklist, and the one-command switch protocol (template apply with `--take-node`, §3, implemented in t_eaba8f04). **design + prepared config only** — nothing on the design card touched the fleet.
- `docs/design/2026-09-30-project-session-continuity.md` — design: project session continuity across surfaces (Approach 1); verified live in `docs/audits/session-continuity-verify-2026-09-30.md`. **live**
- `docs/design/2026-10-02-session-ownership-handoff.md` — design: session-ownership handoff between app and CLI ("remote-control" continuity); consumed by `docs/TASK_t_7cc2e7d5_handoff-consume.md`. **record**
- `docs/design/idle-autodown.md` — design for the serving-layer idle autodown/autoup (the autodown feature's authoritative design; operator-facing summaries also live in the root README and `hscc_daemon/README.md`). **live**
- `docs/design/idle-autodown-report.md` — implementation map for autodown (per-phase files/functions). **live** companion to the design doc.
- `docs/design/IOS_REDESIGN_2026-10-14.md` — iOS redesign spec: AppShell drawer over one NavigationStack, 17 drawer rows — the IA the app ships today. **live** (operational state in `ios-app/README.md`)
- `docs/design/ios_redesign_mockup.html` — clickable mockup companion to the redesign spec (9 frames). **live** companion.
- `docs/design/2026-08-28-ios-app-v1.md` — original iOS operator-console v1 design (three-tab IA). **superseded** by `docs/design/IOS_REDESIGN_2026-10-14.md` (drawer IA). **record**
- `docs/design/2026-08-30-audit-report.md` — "Monday readiness" audit of the v1 app. **record**
- `docs/design/telegram-optional.md` — design + implementation log for making Telegram fully optional; the removal then shipped (`docs/audits/telegram-removal-report.md`). **record**
- `docs/design/cluster-up-launch-hardening-t_be4b94ca.md` — design record for the `hscc cluster up` launch hardening (per-unit launch phase timeout via `HSCC_CLUSTER_UP_LAUNCH_TIMEOUT`, 180s default; already-serving-unit hang fix) + per-unit alias detection; shipped in v2.12.0, written before the code. **record**
- `docs/design/doctor-row-registry-t_32a06db9.md` — design record for the doctor feature-row registry: why `run_doctor()` was a merge hotspot (three hunks every feature row edited), why a registry beat `doctor_<feature>.py` splits (the row suites patch the hooks on the doctor module), and the semantics that must not move. **live**
- `docs/design/2026-12-24-resync-carry-verdict-t_2ce24614.md` — design record (C1): no upstream carrier seam can carry `memori / faiss-cpu / grpcio / pyfiglet / orchpad` across a managed-env generation — the three existing persistence mechanisms, why each fails, and the smallest hermes-side proposal. **record**
- `docs/design/disk-watermarks-t_a51cbbed.md` — design record for the disk-watermark pair (one measurement, two enforcement points): the daemon's `disk` stream names a WARN once per episode under 15 GB free (the stamp carries the measured bytes), and carrier 0019 makes the dispatcher REFUSE to start new cards under 5 GB free — a doomed spawn costs an attempt, a refused start costs nothing. **live**
- `docs/design-carrier-manifest-installed-payload-t_82412340.md` — design record for the carrier manifest the installed payload now ships: why the deployed `hermes runtime pin` row was half-blind (`runtime-versions.json` fans out with the payload, `patches/` does not), why the fix is an install-time emission of the `patch_subjects` derivation rather than a runtime read of the source checkout, and the three postures that must stay distinct — manifest ABSENT keeps the honest green-with-count, PRESENT verifies like a checkout, present-but-UNREADABLE is an honest fail, never a traceback escaping the doctor run. **live**
- `docs/design/screens/` (3 PNGs below) — earlier root-tree reviewer proof shots cited by `ios-app/README.md` and the redesign spec; the current full 12-screens × light/dark capture set lives under `ios-app/docs/design/screens/`.
- `docs/design/screens/appicon-springboard.png` — springboard proof the AppIcon replaced the `H` placeholder. **live** evidence.
- `docs/design/screens/phase2-home.png` — Phase-2 home reviewer screenshot. **live** evidence.
- `docs/design/screens/phase2-home-first-run-notifications-prompt.png` — Phase-2 first-run notifications-prompt reviewer screenshot. **live** evidence.

## ops/

Operator-facing runbooks: how to turn a shipped feature on, drive it, and retire
what it replaced. (Design rationale stays in `design/`; this directory is the
"what do I actually type" layer.)

- `docs/ops/hermes-media.md` — media workstream M6 enablement recipe: how a Hermes
  instance *calls* fleet media through the `:4000` proxy — `image_gen` config-only
  (`provider: openai` + proxy `base_url`, model id sent verbatim) and `video_gen`
  via the fleet's `openai_compat` plugin — plus the revert. Client-side companion
  to `docs/design/media-serving.md`; no fleet action lives here. **live**
- `docs/ops/node-pause.md` — the node-pause overlay's operator surface: `hscc node
  pause|resume|paused` (the plan, then the `y/N` question that replaced `--apply`,
  with `--yes` for scripts and `--dry-run` to look; the every-model-runs-alone
  eligibility rule, `--force` / `--until`, refusal strings quoted from the code),
  what a
  pause leaves byte-identical (templates, `serving.json`, the applied-template
  record, kanban caps, autodown, proxy config), which loops skip a parked node
  (watchdog auto-heal, the heal breaker, autoscale, the autodown wake,
  `hscc_daemon/health.py`'s keepalive and proxy repair paths, and `hscc cluster up`
  with the post-boot, recovery and API paths that call it), why there is no
  `--include-paused`, the span rules, the orchestrator-model refusal, and how the
  daemon keeps a past `--until` as a timer. **live**
- `docs/orchestrator-playbook.md` — the per-orchestrator `PLAYBOOK.md`: where it
  lives (the profile home, never the repo), the create-once law (a later run
  answers `kept` and leaves an edited file byte-identical), the
  `created`/`kept`/`failed:<why>` report token on the profile step, the
  `hscc-roles/playbook-template.md` seed with its 11 headings, and why the
  Branch line ships as `fill in`. **live** (t_35bb94b4)
- `docs/ops/orch-waker.md` — the built-in orchestrator waker: the eight wake-worthy
  events, batch/debounce/rate rules, skip rules, `~/.hscc/orch_waker.json` config,
  `hscc orch waker status|enable|disable` verbs, state + audit schemas, the doctor
  row, and the retirement procedure for the `~/bin/orch-waker` stopgap — including
  the resolved state-file / stream-state collision that once made the built-in inert. **live**
- `docs/ops/disk-hygiene.md` — `hscc clean`: the kanban workspace hygiene (archive a
  finished card's workspace, then remove it). The five flags, why the dry run is the
  default and read-only by construction, the `would` prefix, the engine's closed
  skip vocabulary (`dirty / unpushed / stashed / unreadable / claim / archive-failed`),
  what the verb never touches (`~/dev`, `~/.hscc`, hermes config/sessions/memory, the
  board DBs, comments, attachments, unfinished cards), the archive location under the
  hermes home and how to restore one with `tar -xzf`, and the standing note that the
  gateway's weekly `~/bin/clean-mac.sh --apply` crontab line stays until the operator
  moves it. **live**
- `docs/ops/report-self-audit.md` — RT-1 reporting self-audit (t_b6345dfc):
  the blind-row law (UNCHECKED / STALE / UNVERIFIABLE / UNKNOWN are blind; a
  seen failure is not), the `threshold_runs` N knob in
  `~/.hscc/report-audit.json`, the per-stream stale limit reused from
  verify, the two files the audit owns, and why a self-audit that cannot
  run says so instead of going silent. **live**
- `docs/ops/daemon-config.md` — every `HSCC_` setting the daemon plane reads:
  name, code default, what it gates, and the blessed way to set one for the
  installed launchd job (edit the plist template + `launchd-setup.sh force`;
  no env-file loader exists). The two reader classes (guard_env validated vs
  plain string) and a per-section table enforced by
  `hscc_daemon/tests/test_daemon_config_docs_t_21c9f2a1.py` — the table rows
  and the code's string literals must name the same set, defaults included.
  **live**

## audit/

- `docs/audit/2026-12/AUDIT-bootstrap-doctor.md` — HSCC-AUDIT-2026-12
  (t_e154cfd7): bootstrap stage ordering/idempotence, apply_patches
  coverage (the documented-empty sparkrun set as a guaranteed-WARN branch +
  never-green bare `--check`), doctor row truth beyond REPORTING-TRUTH 2-4
  (pin-row describe prefix collision, gateway-reload misattribution).
  BD-1..BD-7, 4 hermetic repros pinned. **record**
- `docs/audit/2026-12/AUDIT-node-recovery.md` — AUDIT t_c8abf13d: node recovery
  paths (recovery streak counts ticks, not fresh probe verdicts — reproduced),
  `install_gpu_clock_cap` empty-hosts fix (holds), node pause route-sync PR 1026
  (holds). **record**
- `docs/audit/hermes-home-joins.md` — the HERMES_HOME join classification: every
  path join on `$HERMES_HOME` in the tree, marked ROOT-intent / PROFILE-intent /
  AMBIGUOUS with the decision rule (Hermes exports `HERMES_HOME=<root>/profiles/<name>`
  under a profile session) and a severity-ranked list of the unfixed members.
  Report-only companion to the `hscc_daemon.hermes_python` venv ladder. **live**
- `docs/audit/2026-12/AUDIT-project-provisioning.md` — AUDIT t_6bd1b1b1: project
  new/remove/purge + orch profile rendering (F1 failed ROADMAP commit reports ok
  yet blocks the purge guard — fixed; F2 W2-5 purge leaves board-keyed waker
  fail state behind — reproduced, LEFT for a design card; F3 create_project
  rollback still trusts the delete rc the way #1022 proved it can't be trusted —
  fixed). **record**
- `docs/audit/2026-12/AUDIT-daemon-streams.md` — 2026-12 read-only audit of the
  daemon periodic streams / health-verdict machinery (`PERIODIC_INTERVALS` SOT,
  daemon.log producers, verdict correctness, stream liveness): F1
  `check_heartbeat` claims ok=True with unreadable fleet data, F2 the
  recovery thread is unobservable, F3 missing-file blindness, F4 cadence prose
  drift — the silent-stall class (per-minute ERROR lines while status reads
  OK). 4 findings (1 HIGH, 2 MEDIUM, 1 LOW), 3 reproduced, no fixes made.
  **record** (t_266ac644)
- `docs/audit/2026-12/AUDIT-memori-plugin.md` — memori plugin whole-surface
  audit (t_ccc2422d, non-MT remainder): deployed-payload lag vs the MT-4
  plugin-copy assert's blind spot, curation `.bak-*` accumulation, the
  compact-over-cap dead path at 47k facts, the dead cloud-fallback branch,
  unbounded sync-capture threads. Read-only; live DB via mode=ro only. **record**
- `docs/audit/2026-12/AUDIT-gateway-leak.md` — 2026-12 read-only audit of the
  gateway_leak guard (PR 1033 as merged, plus fix-in-flight PR 1035): F1 a
  host with NO swap configured reads as swap-exhausted → no-drain restart of a
  healthy gateway every rate window; F2 the host-pressure stamp puts the
  string "WARN" in a boolean-contract field and 2 of 3 consumers then report
  that episode HEALTHY; F3 a no-swap host still indicts a 4–8 GB gateway into
  a no-drain restart; F4 a second episode's plan-persist clobbers a KEPT
  (unreleased) trail — a daemon kill mid-episode-2 strands episode-1 cards
  forever; F5 a legitimate full drain overshoots verify's 600 s staleness
  limit, so the guard reports itself STALE while performing its one designed
  action; F6 the drain's "no new dispatch" promise misses cards that become
  READY during the ≤600 s grace; F7 a future `last_restart_at` (clock
  step-back) stretches the rate-limit lockout. 7 findings + 3 observations,
  6 reproduced (fenced HOME-sealed rigs, zero argv reaching real binaries).
  No fixes made. **record** (t_f73d5f21)
- `docs/audit/2026-12/AUDIT-hscc-api.md` — 2026-12 read-only audit of the
  hscc-api surface + `repl_inject` (auth boundaries re-verified green,
  injection paths, error propagation): 5 findings, none critical, each with
  a reproduced xfail(strict) repro in
  `hscc-api/tests/test_audit_ws_cluster_repro_t_f19ac9c9.py`. **record** (t_f19ac9c9)

### 2026-12/

- `docs/audit/2026-12/AUDIT-guards.md` — read-only audit of the public-repo guard family (`address_guard` / `ai_name_guard` / `commit_identity_guard`, the #1032 names-file work, the advisory-wall design question, `.githooks` path integrity): class×gate coverage matrix, live ENFORCE posture, 7 reproduced misses (commit-msg fail-open, names-scan blind to file paths, ACMR-vs-ACMRT staged asymmetry, cwd-scoped `--tracked`, `#`-line strip premise, hatch-tier skip divergence, one-hook posture check) + 2 informational; repros in `scripts/tests/test_audit_guards_repros_t_ccb2b95c.py`. **record** (t_ccb2b95c)
- `docs/audit/2026-12/AUDIT-cli.md` — CLI + argparse audit (t_95a306d6):
  command truth (dispatch tables vs `COMMAND_HELP` vs reality), hand-rolled
  arg handling + the `flightdeck.cli` argparse lane, exit codes vs reality.
  Read-only; repros live under `tests/` with subprocess stubs. **record**
- `docs/audit/2026-12/AUDIT-kanban-dispatch.md` — read-only audit of the
  dispatcher slot math, claim/reclaim, crash/GIVE-UP handling, waker emission
  and pause/resume: one CONFIRMED finding (a per-board kanban read error
  silently drops that board from the fleet total, so an at-capacity healthy
  fleet DECLARES a GENUINE STALL — the residual door into the
  triple-saturation class, fenced repro at
  `hscc_daemon/tests/test_dispatcher_wedge_error_masks_capacity_t_ceda8908.py`),
  plus the verified-clean cap/wake seams. **live** (t_ceda8908)
- `docs/audit/2026-12/AUDIT-proxy-watchdog.md` — 2026-12 read-only audit of the
  :4000 worker-proxy watchdog / repair / replay seam (`check_proxy` and the
  whole proxy path): F1 replay "verification" is port-presence only — an
  untracked foreign listener resolves the replay VERIFIED and clears the
  durable failed-replay streak (HIGH); F2 the in-flight branch repeats the
  presence rule and prints a false identity claim (MEDIUM); F3 successful
  scoped-drift ticks inflate the global `relaunch_streak` and thereby cap
  detached replays of a genuinely dead proxy (MEDIUM); F4 operator remediation
  names a path where the replay log is NOT (LOW); F5 recorded live-effect —
  this audit's own unfenced repro restarted the live :4000 proxy. Repro rigs
  are pytest-driven but not committed (fix cards own the pins). No fixes made.
  **record** (t_c55dd0fd)

## template-examples/

- `docs/template-examples/example-colocation.yaml` — annotated example: colocated models on one node (not a shipped layout). **live**
- `docs/template-examples/example-routing-split.yaml` — annotated example: split serving/routing (not a shipped layout). **live**

## verification/

- `docs/verification/WS3-verification.md` — verification record: native 0.17 profile API (workstream 3). **record**

## reports/

- `docs/reports/t_23bf61f3-ci-pytest-leg.md` — final state of the card that put the 12-leg pytest roster in CI (`pytest-legs`): push/PR leg selection, per-leg matrix, venv cache, the advisory/enforce switch, and the measured wall times. **record** (t_23bf61f3)

## audits/

Working directory of per-card audit/incident reports. The **live** ones below
are current operational references; everything else in `audits/` is the
**record** of a landed card — search this index (or `git log --oneline --
docs/audits/`) rather than reading them blind.

### Live references

- `docs/audits/2026-11-23-agent-surface.md` — agent-surface coverage matrix (t_4c12ff7f): every `hscc` CLI verb × the 26 `hscc-cluster` agent tools × the 12 `hscc-commands` slash commands × the 96 API routes × the bundled skill that documents it, each cell marked MISSING / STALE / INTENTIONALLY CLI-ONLY; per-tool state sources (`serving.json`, `applied_template.json`, `node_pauses.json`, `cluster.json`, daemon state files) and who else writes each; and what `hscc bootstrap` installs from where, with its UPDATE-vs-SKIP semantics measured. Findings F1–F13 + operator decisions D1–D11. **live** — the gate doc for the 2.17.4 tools/skills/profile/doctor/QA cards.
- `docs/audits/2026-11-23-main-only-surface.md` — the main-only cluster surface, measured against the real Hermes loader: how `plugins.enabled` actually resolves **per home** (no root→profile overlay; the dispatcher injects `HERMES_HOME=<profile dir>`, so 0/52 profile configs enable any plugin and the cluster tools are already absent for workers, project orchs *and* the main orchestrator profile), the six `hscc-cluster` hooks as a 6th surface with the process each one fires in (all six worker-lane, and a disabled plugin keeps neither tools nor hooks), the `_migrate_to_21` grandfather that is one migration away from granting all 52 profiles the full surface, the SOUL/skill text that still promises the tools (`install_soul.py:75-100` → 1 of 53 deployed SOULs), the concrete per-profile YAML, and four hermes-side asks. **live** — the gate doc for the main-only-surface cards (t_e98c6ad4, t_b52e70ba, t_c3a29c37, t_caf98114, t_035b1b0b). (t_1700dfc8)
- `docs/audits/2026-11-23-sparkrun-passthrough-main-only.md` — LEFT-2 of that audit, measured read-only: how the `sparkrun-hermes` `sparkrun_exec` passthrough registers and for which home (the gate lives inside `register()` via `main_orch.plugin_tools_allowed`, so the per-home `plugins.enabled` tier — not a root overlay — decides, and `profile_name` comes from `HERMES_HOME`), who can call it today (52 scanned configs = root + 51 profiles: enabled in `general` only, plus root-listed-and-inert), why the plugin registers no hooks, and that no worker, dispatcher, hook or gateway-slash path needs the passthrough (slash verbs shell `sparkrun` themselves via `cmdlib`; hooks use their own subprocess). §7 recommends the two atomic cards to cut after operator review: **F1** — `sparkrun_exec` bypasses the `cluster-guard` capacity gate *and* its audit log (`toolset != "hscc-cluster"` early-exits), so `sparkrun stop --all` / `proxy stop` reach the fleet ungated and unlogged; **F2** — four bundled `skills/` dirs in the plugin are inert while `_DESC` points models at them. §9 lists what must NOT be "fixed". **live** — the gate doc for the F1/F2 cards. (t_471788e0)
- `docs/audits/read-surface-logging_t_88abe739.md` — the `t_2c218de8` class beyond the doctor door: the ONE leak point (`autodown._load_kanban_db_or_default` → `_note_kanban_unavailable` → `daemon_ops.log`, whose file write is unconditional while only the stderr echo is gated), the six once-per-process WARN leaves that inherit it with the budget each one spends, the five read surfaces measured in a sealed-`$HOME` sandbox to create `$HSCC_HOME/daemon.log` (`autodown status [--json]`, `kanban blocked|stale|monitor`) plus two latent ones that need a pin conflict or a malformed file to fire, what is ACCEPTABLE and why, the credential-minted-by-a-read finding explicitly kept OUT of this class (§4), and the smallest fix that closes the class (§5). **live** — the gate doc for the read-surface-logging fix cards. (t_88abe739)
- `docs/audits/load-burners-sigint-trace-stage_t_5f9fab03.md` — where the `load_burners.sh` SIGINT stall dies, measured by the harness's own opt-in `HSCC_LOAD_BURNERS_TRACE` stage trace: the stalled harness stops at `in-wait` with ZERO `int-trap` markers (4/4 paired suite-traces) while its burners keep running, the rescue TERM trap runs fine, a bounded-slice wait rewrite was measured and REJECTED (~105 command boundaries, trap still never ran) — bash 3.2 never delivers that SIGINT to its own handler, so no wait/trap shape or timeout inside the POSIX harness is the fix; next probes listed. **live** — the gate doc for the load-burners SIGINT fix cards. (t_5f9fab03)
- `docs/audits/support/t_5f9fab03/stalled-harness-traces.txt` — raw `HSCC_LOAD_BURNERS_TRACE` lines of the four stalled harnesses (pids 68888/68900/16834/16835), paths scrubbed to `/Users/<operator>`. **record**
- `docs/audits/support/t_5f9fab03/stall-68888.txt` — watch_stall-style (scratch script) snapshot of a stalled harness (pre-polling build): STAT `Ss`, burners `Rs` at 100 % CPU, load 3.62/14 cpus. **record**
- `docs/audits/support/t_5f9fab03/stall-68900.txt` — the same capture for the sibling suite's stalled harness. **record**
- `docs/audits/support/t_5f9fab03/stall-16834.txt` — stalled-harness snapshot ON the rejected polling build: the 0.1 s `sleep` slice cycling, `/usr/bin/sample` stack in `__wait4`. **record**
- `docs/audits/support/t_5f9fab03/stall-16835.txt` — same as the previous on the sibling suite. **record**
- `docs/audits/support/t_44a09412/sigprobe.c` — reads a live process's BSD signal state with `sysctl KERN_PROC_PID` and proves which fields are real: two selftests show `p_sigmask`/`p_siglist` are unpopulated on this XNU while `p_sigignore`/`p_sigcatch` track reality; `--sample` covers a stalled window, `--prep` manufactures a known mask/disposition state before `exec` (t_44a09412). **live**
- `docs/audits/support/t_44a09412/sigcanary.c` — parked target with a chosen blocked set, used to calibrate a "is this signal blocked" read against known ground. **live**
- `docs/audits/support/t_44a09412/probe_stalled.sh` — pins a stalled `load_burners.sh` harness (trace stops at `in-wait`, no `int-trap`, older than `MINAGE`) and samples its dispositions plus the QUIT/TTIN canaries before the test's `terminate()` closes the ~10 s window. **live**
- `docs/audits/support/t_44a09412/control_calibrate.sh` — the three known signal states (mask blocks the whole `block_ints` set / only INT / clean mask) a probe must tell apart before its answer about a real stall means anything; it is what exposed the launcher-`SIG_IGN` and SIGTSTP-canary traps. **live**
- `docs/audits/support/t_44a09412/pair_chase.sh` — the t_f8e6fe38 pair shape (two full `scripts/tests` suites, two worktrees, same commit) with the stalled-harness probe attached to each suite's trace. **live**
- `docs/audits/support/t_44a09412/chain_attr.py` — launches the real harness the way `scripts/tests` does (`Popen`/`start_new_session`) and holds the chain alive for an outside read. **live**
- `docs/audits/support/t_44a09412/chain_walk.sh` — walks that chain (worker shell → `sh` → python → `/bin/sh` harness) and reads SIGINT's disposition at every link, so the first link showing `ignored INT=1` is named as the owner. **live**
- `docs/audits/support/t_44a09412/stalled-harness-signal-state-A.log` — the live readout of a stalled harness (pid 2056): three `sysctl` samples all `ignored INT=1 / caught INT=0` with `caught TERM=1 HUP=1`, TSTP and a second SIGINT both ignored, QUIT killing it. Paths scrubbed to `/Users/<operator>`. **record**
- `docs/audits/support/t_44a09412/stalled-harness-signal-state-B.log` — the same capture on the sibling suite's stalled harness (pid 2249). **record**
- `docs/audits/support/t_44a09412/pair-chase-launch.log` — the pair run this evidence came from (`1 failed, 738 passed, 4 skipped` in each suite: only the SIGINT arm). **record**
- `docs/audits/load-burners-signal-owner_t_8bb39d12.md` — who owns the `load_burners.sh` SIGINT loss: the POSIX **asynchronous-command rule** (a non-interactive shell hands `cmd &` SIGINT as `SIG_IGN`, the ignore survives `execve`, a shell may not `trap` an inherited ignore), not bash 3.2's queue and not a race — `cmd &` alone fails the `[2-130]` arm 100 % on ONE test file with no sibling suite (1 failed/6 passed in 14.09 s vs 7 passed in 4.14 s foreground), the same 2×2 on the real harness shows the disposition is causal and the async shape neither necessary nor sufficient, and the shipped `run_tests.sh` pack mode launches every leg that way; fix = the harness restores `SIG_DFL` and re-execs once. **live** — closes the load-burners SIGINT lane. (t_8bb39d12)
- `docs/audits/support/t_8bb39d12/async_rule.sh` — the POSIX async-rule repro with no pytest in the picture: same child foreground / `cmd &` / `( … ) &` / `cmd &` with job control on (set -m), printing its own SIGINT+SIGQUIT disposition. **record**
- `docs/audits/support/t_8bb39d12/harness_shape.sh` — the causal 2×2 on the REAL harness: `fg`/`bg`/`fg_ign`/`bg_reset`, each probed from outside with `sigprobe` and then sent the SIGINT the test sends (disposition, delivered-or-not, exit status). **record**
- `docs/audits/support/t_8bb39d12/pytest_shape.sh` — the same four launcher shapes around `pytest scripts/tests/test_load_burners.py`: the RED-BEFORE that needs no sibling suite and no load. **record**
- `docs/audits/support/t_8bb39d12/trap_probe.sh` — why detection is the shell's own trap listing (trap -p INT): bash 3.2 reports an EMPTY trap for a signal it inherited as `SIG_IGN` (and runs it normally on `SIG_DFL`), at zero process cost. **record**
- `docs/audits/support/t_8bb39d12/setdisp.py` — set SIGINT/QUIT (or named signals) to `SIG_IGN`/`SIG_DFL` then exec: manufactures the async-frame ignore in the foreground, which is what proves the disposition — not the `&` — is causal. **record**
- `docs/audits/support/t_8bb39d12/pidexec.py` — record this pid, then exec. Needed because `$$` inside `( … )` is the *parent* shell's pid in bash 3.2, which sent the first version of `harness_shape.sh` probing the wrong process and reading `caught INT=1` off a demonstrably deaf harness. **record**
- `docs/audits/support/t_8bb39d12/sigint_probe.py` — the harness's own detection primitive as a file: exit 0 iff SIGINT is inherited `SIG_IGN`. **record**
- `docs/audits/support/t_8bb39d12/red-before-bg-shape.txt` — the RED-BEFORE failure block verbatim (`[2-130]`, `TimeoutExpired … after 10 seconds` at `test_load_burners.py:110`), paths scrubbed to `/Users/<operator>`. **record**
- `docs/audits/support/t_8bb39d12/proof.sh` — the `t_5f9fab03` proof bar as one sequential driver: 3 pair runs (two suites, two worktrees) + one serial suite + the shared consumers with the trace unset, asserting per run that the arm passed AND `int-trap` + `cleanup-exit 130` markers exist (non-vacuity, `t_f8e6fe38` LEFT-4). **record**
- `docs/audits/support/t_8bb39d12/proof-results.txt` — that driver's output: 6/6 INT arms passed with their markers, `sigint-reset` 9 per async suite vs 0 foreground, no survivors. **record**
- `docs/audits/support/t_8bb39d12/serial_at_head.sh` — re-take the bar's serial full-suite run at the commit that ships (the pair runs predate this card's docs-index entries, which the lint test then rightly flags). **record**
- `docs/audits/README_REVIEW_2026-10-15.md` — repo-wide README audit (t_6e1e8443): measurements, per-file verdicts, the R1–R7 target-state spec this docs wave executes from. **live**
- `docs/audits/CLI_HELP_2026-10-15.md` — CLI help-surface audit: canonical command inventory + REAL EXAMPLE DATA renders (post-F1 forms). The F-lane landed via PR #57; this doc remains the reference for quoted CLI output. **live**
- `docs/audits/SPARKRUN_041_COMPAT_2026-10-20.md` — sparkrun v0.4.0 → v0.4.1 compat record: deployed topology (fork branch `feat/proxy-least-in-flight-041` @ `1aaa6479`, checkout `~/dev/sparkrun-041-verify`, venv `.venv-sparkrun-041`), live verification, rollback line (`-040` @ `~/dev/sparkrun-live`). **live** — THE current sparkrun topology pointer (supersedes the 0.4.0-era statements in `docs/audits/SPARKRUN_040_COMPAT_2026-10-19.md`)
- `docs/audits/SPARKRUN_040_COMPAT_2026-10-19.md` — sparkrun v0.3.10 → v0.4.0 compat record: the 0.4.0 deployment (`feat/proxy-least-in-flight-040` @ `b5c60edd`, checkout `~/dev/sparkrun-live`) — that topology is the **rollback line** since the 0.4.1 cutover; see `docs/audits/SPARKRUN_041_COMPAT_2026-10-20.md` for what is live. **record** (supersedes the 0.3.10-era statements in `docs/audits/DEPBUMP_GUARD_2026-10-16.md` and `docs/audits/sparkrun-service-path-t_b543e530.md`)
- `docs/audits/HEAL_CASCADE_2026-10-14.md` — heal-cascade incident: why the heal-lease / heal-breaker / launch-guard trio exists; rationale cited by `hscc_daemon/README.md`. **live**
- `docs/audits/IOS_CHAT_REPORT_2026-10-14.md` — iOS chat end-to-end overnight report; baseline for the chat path as shipped. **live**
- `docs/audits/PROXY_RELAUNCH_NOOP_2026-10-18.md` — proxy :4000 outage while the 5-min relaunch loop no-opped: root cause + fix. **live** incident record.
- `docs/audits/2026-11-05_stream-silence-incident.md` — fleet-wide stream silence with every health check green: **verdict NOT LOCATED** — all four card layers refuted on evidence; primary suspect is established-flow loss on the gateway en0 DHCP/T1 lease clock (899 s marks, 11/11 bursts land +11…+54 s before a mark), clock confidence ~75%, packet mechanism unproven; repro recipe explicitly NOT validated. **live** — supersedes the earlier "located" framing; §9 is the ready-to-card LEFT list. (t_22b546e3)
- `docs/audits/2026-11-06-hermes-0.23-compat.md` — Hermes v0.23.0 compatibility verdict + cutover checklist: Python 3.14 runtime rebuild recipe (uv-managed 3.14, optional-package freeze diff), config migrations 32 → 52 and the values they reset, and the post-cutover verify list. **live** — the v0.23.0 upgrade authority. (t_c73f4871)
- `docs/audits/2026-11-22-proxy-connection-error.md` — proxy `:4000` outage 2026-11-22, every completion 500 `Connection error` while `/v1/models` stayed 200: investigation only, no fixes applied. Establishes the corrected window (21:58–22:55 local, not 22:10), that the check-blindness is **by construction** (`check_proxy` never probes a completion, `health.py:1113`; `proxy_stall`'s through-proxy probe must **succeed** to alarm, `proxy_stall.py:247-255`), that repair verification can never pass under a `uvx` launcher (tracked wrapper PID ≠ `lsof` listener — reproduced live on a healthy proxy), and that the same predicate arms `_reap_orphan_proxy_listener` to SIGKILL a healthy proxy. Rules **out** macOS Local Network/errno 65 on unified-log evidence, and records that the `--restart` that fixed the outage truncated the only litellm-side evidence. §6 lists six atomic fix cards; §7 is the LEFT list. **live** incident record. (t_f54f735a)
- `docs/audits/DEPBUMP_GUARD_2026-10-16.md` — dep-bump fork-branch guard + `router_settings` drift check (t_39d7c915). Guard design **live**; the 0.3.10 fork-branch names it cites are the rollback line since the 0.4.0 cutover — see `docs/audits/SPARKRUN_040_COMPAT_2026-10-19.md`.
- `docs/audits/address-guard-binary-policy-t_3e6d3db7.md` — the address guard's binary policy (what counts as a real address, placeholder ranges `10.0.0.x` / `100.64.0.1`). **live**
- `docs/audits/commit-time-address-guard-t_ec2c2f95.md` — commit-time address-guard hook: mechanism + bypass rules. **live**
- `docs/audits/ci-backstop-address-guard-t_9a4b7687.md` — CI backstop for the address guard (`--tracked` leg). **live**
- `docs/audits/changelog-decomposition_t_95f1d6e1.md` — why `changelog.d/` exists and the proof it works; companion to `changelog.d/README.md`. **live**
- `docs/audits/session-continuity-verify-2026-09-30.md` — integration + end-to-end live verification of session continuity. **live** evidence for the design doc.
- `docs/audits/2026-10-31-proxy-stalls.md` — LiteLLM proxy `:4000` stall investigation (t_447dd0aa, 2026-10-30/31 episodes): investigation only, no fixes applied; §6 (t_c95a2137) names the per-request stall component (LiteLLM router retry `asyncio.sleep`) while magnitude/trigger stay unmeasured and questions (b)/(c) stay banked to follow-up cards. **live** incident record — the current authority on proxy stalls; analysis companions `docs/audits/t_c95a2137_analyze_access.py` / `docs/audits/t_c95a2137_shape_split.py`.
- `docs/audits/2026-10-31-integration-audit.md` — the A–F integration audit synthesis (t_7c43c0ba): per-area GREEN/RED verdicts, the GAP-A…F list with fix-card status, the stopgap-retirement table and the 2.15.0 gate. **live** — the release gate this doc defines is only satisfied when every area reads GREEN.
- `docs/audits/sparkrun_proxy_venv_cutover.sh` — the detached proxy-venv cutover script (stop → swap symlink → start → verify, auto-rollback on any failed gate, bounded drain wait so rollback can restart while the old proxy drains). How the live 0.4.0→0.4.1 cutover ran (cited by `docs/audits/SPARKRUN_041_COMPAT_2026-10-20.md`); edit the config block for the target tag. **live** runbook — run only from a session whose model does not ride `:4000`.
- `docs/audits/ARTIFACT_t_563350d9.md` — per-project permanent chat sessions (registry-persisted session id, relay/history resolve the same session). **record** of the shipped feature.
- `docs/audits/GAP_PRIORITISATION_2026-09-26.md` — Phase-3 triage: which missing capabilities deserve an API route / iOS surface vs CLI-only. **record** (decision rationale for the iOS backlog).

### Cluster / daemon incidents & fixes (all record)

- `docs/audits/autoheal-startup-grace-t_a763020e.md` — auto-heal startup grace keyed on container age: implementation report.
- `docs/audits/autoheal-startup-grace-remote-t_cd6a895a.md` — the same grace made inert-by-design wrong: resolve container age through sparkrun instead.
- `docs/audits/autoheal-solo-remedy-t_4c9dd6d4.md` — auto-heal remedy spawned a SOLO instead of restoring the TP pair.
- `docs/audits/daemon-loaded-but-dead-t_a6697001.md` — hscc_daemon plugin loaded but the daemon loop dead: root cause + fix.
- `docs/audits/duplicate-workload-t_e1ff0e8e.md` — gentle relaunch created a duplicate workload `serving.json` never declared.
- `docs/audits/false-fail-streams-t_3fe0cd05.md` — false-fail health streams (DGX / gateway / NAS).
- `docs/audits/stream-flow-tcc-t_fc2e955d.md` — daemon streams FAIL every tick but PASS fresh: TCC root cause.
- `docs/audits/log-rotation-t_aec5aebd.md` — daemon.log hit 299 MB with no rotation; both daemon log paths rotated.
- `docs/audits/node-stream-ownership-routes_ws-t_e1cfda68.md` — node stream ownership + ws relay / Rust panic root cause.
- `docs/audits/payload-drift-t_ab336532.md` — surface installed-payload drift automatically.
- `docs/audits/route-fleet-ssh-via-sparkrun-t_17cdc637.md` — route hscc-cluster fleet SSH through sparkrun.
- `docs/audits/sparkrun-service-path-t_b543e530.md` — sparkrun resolution under a service-supervised PATH.
- `docs/audits/t_22b546e3_renew_correlation.py` — its burst-vs-DHCP-mark correlation table generator (chunked `log show`).
- `docs/audits/t_22b546e3_stream_forensics.py` — cross-profile stale-kill / stream-drop sweep.
- `docs/audits/t_22b546e3_metrics_watch.py` — engine /metrics advancement sampler (the wedge discriminator).
- `docs/audits/t_17dc00ee_signal15.md` — investigation: who sends SIGTERM to the hscc daemon.
- `docs/audits/t_17dc00ee_context.txt` — raw signal-15 log extract attached to the investigation above.
- `docs/audits/t_873590dd_engine-wedge-inert.md` — engine-wedge self-heal is inert: measured diagnosis.
- `docs/audits/t_cc8879e0_wedge-load-aware.md` — engine-wedge check declared a BUSY (healthy) unit wedged.
- `docs/audits/t_1c4e8160_heartbeat-liveness.md` — durable daemon liveness heartbeat + `daemon_liveness()`.
- `docs/audits/t_8334f251_status-gates-on-heartbeat.md` — `hscc status` gates RUNNING on durable heartbeat liveness.
- `docs/audits/t_8c729895_report.md` — dispatcher_wedge.py: drop the expired hermes_cli.kanban_db compat shim.
- `docs/audits/t_8306890e_plan.md` — plan: configurable dispatcher worktree root + EcoFire worktree relocation.
- `docs/audits/t_8306890e_report.md` — final report: same workstream, landed.
- `docs/audits/hscc-cli-interpreter-t_2bcbe6f9.md` — hscc CLI interpreter (venv/shebang) durable fix.
- `docs/audits/ws_relay_stop_noop_flake_t_163fa09f.md` — p313 collection-order flake in `test_ws_relay_not_noop.py`.
- `docs/audits/rc143-suite-reaper-t_6bb29d46.md` — rc=143 mid-suite SIGTERM root cause.
- `docs/audits/doctor-hermes-home-t_267f9d88.md` — doctor + HERMES_HOME: was the check wrong or only the tests.
- `docs/audits/approvals-single-query-mode-t_0a90efc7.md` — bootstrap wiring of `approvals.single_query_mode` for workers.
- `docs/audits/worker-shell-diagnostics-t_74e1ff6f.md` — kanban worker shell diagnostics.
- `docs/audits/worker-shell-persistence-t_74e1ff6f.md` — audit: how workers can persist work (toolset + non-lossy gap).
- `docs/audits/backup-retain-atomicity_t_9462260b.md` — backup pile growth + non-atomic backup writes.
- `docs/audits/drift-guard-test-dir-census-t_69a1c9f2.md` — widening the DIRS drift guard to every `tests/` dir.
- `docs/audits/run-tests-scripts-leg-t_95d864fc.md` — `run_tests.sh` never ran `scripts/tests`: the fix + evidence.
- `docs/testing/loadstress-leg.md` — the `loadstress` leg: the stop/sidecar teardown class under bounded CPU pressure, with the measured load and the anti-rot arms.
- `docs/audits/memory-path-resolution-t_7a16aed0.md` — memory endpoint profile-resolution fix.
- `docs/audits/t_c95a2137_analyze_access.py` — read-only analysis companion to `docs/audits/2026-10-31-proxy-stalls.md`: reconstructs per-connection structure of the uvicorn access capture from the client ephemeral source port.
- `docs/audits/t_c95a2137_shape_split.py` — read-only analysis companion: shape split (long-lived vs fresh connections, loopback-holder correlation, response-backlog trace) over the operator capture.
- `docs/audits/node-recovery-watchdog-t_ebbe38d1.md` — node-recovery part 1: arm the GB10 SBSA hardware watchdog cluster-wide via systemd (no BMC on the Spark; a 2h hard-freeze with no panic line was the trigger); shipped v2.14.0.
- `docs/audits/node-recovery-doctor-t_94598b3a.md` — node-recovery part 3: the doctor's node-recovery check (watchdog + panic-to-reboot) — per-node read-only probes over the sparkrun ssh path answering "would this node come back on its own?"; shipped v2.14.0.
- `docs/audits/node-recovery-notifier-mask-t_61850b24.md` — node-recovery part 5: mask `snap firmware-updater`'s crash-looping user notifier unit cluster-wide (~7k restarts measured on one Spark); shipped.
- `docs/audits/t_9a9aeab1_brew_venv_hermes_runtime.md` — the brew keg venv shipped without the hermes runtime deps (`httpx` etc.), so `project new --apply` died mid-import and left an orphan stub profile; root cause + fix design; shipped v2.14.0.
- `docs/audits/lossless-generate-pontaje-t_0f2ee405.md` — measured report of what `hscc.py generate` dropped from `ecofire-pontaje-engineer/SOUL.md` (one spec-pointer line under an emittable heading); drove the lossless-generate fix.
- `docs/audits/content-loss-list-t_5b362400.md` — why the role-SOUL doctor check's heading sweep cannot see CONTENT loss (a hand-patched paragraph under an emittable heading reads clean until the next generate deletes it) and the content-loss list that replaced it.
- `docs/audits/protocol-violation-budget-already-implemented.md` — audit proving the protocol-violation budget was already implemented upstream.
- `docs/audits/task-completions-null-taskid-t_1497a937.md` — forensics behind the 797 all-null rows in `~/.hscc/task_completions.jsonl`: the card assumed a hermes hook kwarg drift that does not reproduce; the rows were the suite's own un-patched noop tests appending to the operator's live ledgers, plus the reader audit and the `_identity`/conftest fix.
- `docs/audits/kind-allowlist-decision-t_f48f84c4.md` — decision packet behind the changelog kind gate: re-verified evidence, the blast-radius-zero proof, and the operator's resolution (hard exit-2 gate in the parse pass; closed vocabulary = the 7 canonical kinds plus `Docs`).
- `docs/audits/analyze.py` — scratch log-analysis script used by the daemon-log investigations.
- `docs/audits/overnight-2026-09-22.md` — overnight report: project session linking + digests epic.
- `docs/audits/overnight-2026-09-22.log` — raw log attached to the overnight report above.
- `docs/audits/overnight-2026-09-24.md` — overnight report: v2.1.1 cut.
- `docs/audits/home-path-enforcement-decision_t_34de41c3.md` — the decision behind `HOME_PATHS_ENFORCE = True`: the 198-finding baseline re-measured with the shipping guard, why `SANCTIONED_HOME_USERS` was NOT widened (`spark` is a real fleet account — the `ssh_user` default), why the proposed left-boundary lookbehind was REJECTED (it blinds the guard to a home path after a `\n` escape), and which placeholder each class of finding scrubbed to.
- `docs/audits/operator-identity-decision_t_25f7a806.md` — the fourth spelling of the same class: the operator's own short name with no home root in front of it (captured command output, an identifier, and a path flattened into a slug, where `/Users/` never occurs so a grep and the guard both read it clean). The 21-occurrence / 8-file baseline, why detection is allowed only as a RUNTIME identity (never a literal, never a deny-list), why the offender is reported without the name, the 2.24.0 flip to enforcing, and the 2.24.1 normal-word exemption (an account named after a common word offends nothing).
- `docs/audits/GOAL_REPORT_2026-09-26.md` — summary of the 2026-09-26 24h autonomous run.
- `docs/audits/GOAL_LEDGER_2026-09-26.md` — the same run's raw ledger (2.3 MB; append-only event log).
- `docs/audits/api-token-mint-on-read_t_cc7b6023.md` — audit of `hscc api status` minting the API bearer token on a read: **verdict VIOLATION** — the verb advertises "Read-only report" / "QR when a token exists" while its QR block called `load_token()`, which generates on first run; the mint is one line (`api_cli.py:1275`) reached by both `status` and `verify --json` (via the `api_route_sweep.py` fallback hop), and it also silently changed `hscc notify list`. The fix moves the mint behind `hscc api start` — readers get `peek_token()`, which never creates. (t_cc7b6023)

### Guards, hygiene & upstream reports (record)

- `docs/audits/BRANCH_HYGIENE_2026-10-17.md` — origin branch-cleanup audit.
- `docs/audits/worktree-hygiene-2026-10-05.md` — worktree / `wt-*` branch hygiene for the primary checkout.
- `docs/audits/DISPATCHER_HOLD_UPSTREAM_2026-10-17.md` — upstream report: the Hermes dispatcher counts benign holds as "stuck".
- `docs/audits/board-pin-t_b014c2b8.md` — audit + decision record for `hscc_daemon/board_pin.py`: measured proof that `HERMES_KANBAN_DB` outranks an explicit `board=` inside a worker/delegation fence, every board-opening surface in this repo with `file:line`, which are guarded as reads vs refused as writes, and the (unfiled) upstream issue draft. **live**
- `docs/audits/board-pin-storage-t_d768a8bb.md` — 1.0.2 port-audit of the guard itself: closed as already-sanctioned — zero runtime `hermes_state`/`SessionDB` surface (static and import-audited on the 1.0.2 runtime), its two kanban calls anchored to 1.0.2 definitions hermes itself uses, and a temp-state probe (raw door still reproduces the pin hijack, guarded reads land on the named board, a `mode=write` conflict refuses pre-write). **live**
- `docs/audits/board-pin-pause-t_70c97264.md` — the pause half of the same fork hazard: `kanban_pause` shells out to `hermes kanban` with the inherited environment too, and its `_hold` (reclaim/block) plus `resume`'s unblock are WRITES under a worker pin — the decision table (scrub the read's child env / refuse the write before anything spawns, per board) and why `enforce`'s stream goes red instead of reporting "nothing to hold". **live**
- `docs/audits/orch-waker-import-leak_t_2be3b04e.md` — root cause of the order-dependent wake-ledger failures: `autodown._load_kanban_db_or_default` leaves a planted `<tmp>/hermes-agent` at `sys.path[0]`, so the next file re-imports a fake `hermes_cli` and board enumeration silently shrinks to one board. Per-test `hermes_cli` import isolation in `hscc_daemon/tests/conftest.py`. **live**
- `docs/audits/daemon-alone-run-order-dependence_t_572b4856.md` — the *other* half of that leak: hermes' REAL tree reaching a test process and surviving a closed import window, so the same `importorskip` answers one way alone and another way in-leg. Per-file alone-vs-in-leg enumeration for `hscc_daemon`, the refuted `sys.path` hypothesis, the symmetric per-test cache restore, and what the stamp may and may not claim. (t_572b4856)
- `docs/audits/kanban-registry-hermeticity_t_c11f0d88.md` — the third host-state leak in that family, this one on the flightdeck PROJECT registry: `hscc kanban stale` narrows to registered boards, so one test's fake `hscc` board cleared the filter only because the operator has an `hscc` project — green on the laptop, `IndexError` on a registry-less runner, advisory-green in CI. Measured leg-wide (1 failure in 4100 daemon tests), the pin + fence + out-of-process poisoned-registry guard that replaced it, and the M2/M3 probes that show the guard fires on a state the file's own run still calls green. **live**
- `docs/audits/support/t_572b4856/alone_sweep.sh` — the sweep that audit is built on: run a leg once through the canonical runner, then every one of its test files alone with the same argv and the same env scrub, and diff. Takes the interpreter, so one command proves it on both.
- `docs/audits/support/t_572b4856/diff_alone_vs_leg.py` — the diff half of that sweep: per-nodeid status from junit **and** per-site skip reason from `-rs`, because a skip whose reason text changed is a different answer even when the counts match. Exit 1 = at least one file answers differently alone than in-leg.
- `docs/audits/support/t_572b4856/resid_probe.py` — the pytest plugin that named the residue in that audit: it logs every `sys.path` mutation touching hermes' real tree and every first import of a hermes name with the opener's stack, then prints what is still resident at session end. `sys.path` empty + modules resident is what separates a leaked window from a leaked module cache.
- `docs/audits/support/t_b94a2b39/leg_tmp_signal_probe.py` — the harness that produced the signal matrix: drives the shipped runner through its own `HSCC_TEST_PY` seam with a stub-interpreter pack, kills it with one signal per trial, and reports per signal whether `/tmp/hscc-legs-*` survived, how many legs were orphaned, and the leaked dir's exact file sizes. `SIGPROBE_REPEATS=n` for a rate.
- `docs/audits/support/t_b94a2b39/exit_trap_signal_arm.sh` — the isolation arm: a shell holding ONLY an `EXIT` trap, one signal each, printing whether the trap ran. It ran for TERM/INT/HUP/QUIT/PIPE and not for KILL, which is what pins `SIGKILL` as the one death no handler in a shell can beat.
- `docs/audits/support/t_b94a2b39/exit_trap_signal_arm2.sh` — the second arm: does a *co-installed* trap (TERM/INT) or sitting in an external foreground command change what bash does with an untrapped fatal signal? Both measured no — so the shipped runner's `QUIT` leak is runner-state-specific and is pinned as behaviour, not explained as a bash rule.
- `docs/audits/support/t_b94a2b39/signal_matrix_before.txt` — the raw before-table the audit's §2/§5 quote (`QUIT` 3/3 leaked dirs, `KILL` 3/3, `TERM`/`INT` 0/3, 2 orphaned legs per untrapped fatal signal).
- `docs/audits/support/t_b94a2b39/pre_existing_pair.txt` — the two `/tmp/hscc-legs-*` dirs the card inherited, captured before the sweep reclaimed them: `stat` lines plus the one byte-line each log held (`7 passed in 0.2s`), which is the *test stub's* output at its default sleep — the evidence that the litter was test-harness residue and not a gate run.
- `docs/audits/support/t_5db4cbba/sigpipe_probe.py` — the two-posture SIGPIPE harness: drives the shipped runner through its own `HSCC_TEST_PY` seam and reports, per posture, whether the leg-log dir survived, the mean number of legs still in flight after the runner died, and the runner's rc. Postures: `external` (kill the runner's pid), `head_live` (reader holds the pipe open, then closes while legs are in flight), `head` (reader closes at the banner), `control_term`. Read `SIGPROBE_PLAN` — with a uniform leg plan `head_live` scores a vacuous zero, because the runner's next write to stdout falls exactly when those legs have just finished.
- `docs/audits/support/t_5db4cbba/pipe_sites.py` — the enumeration the SIGPIPE ruling rests on: splits every unquoted pipe in a shell script at any nesting depth and reports each one's writer, whether that writer is a shell builtin (the only way a closed reader can signal the shell itself), and whether the consumer is entitled to stop reading early.
- `docs/audits/support/t_5db4cbba/pipe_trap_probe.py` — the trap-semantics matrix on the shipped bash: for each pipe shape, the runner's rc with a `PIPE` trap installed and without, and whether the trap fired. The three shapes that exist in the runner are rc 0 both ways; only "the shell's own stdout is a closed pipe" differs, and it was already fatal.
- `docs/audits/support/t_5db4cbba/closed_stdout_arm.py` — the arm that decides whether the fatal handler is reachable at all when the reason it is running is a closed stdout: the handler's own banner is four writes into that pipe. Action markers go on a dedicated `exec 9>>` fd, because a builtin stdout redirection in that posture came back containing the banner and was therefore unfit as evidence about ordering.
- `docs/audits/support/t_5db4cbba/sigpipe_matrix_before.txt` — the raw before-table the audit's §3 quotes: `external` 2.0 mean orphans, `head` leaking the dir 1/3, rc 141 in every trial.
- `docs/audits/support/t_5db4cbba/sigpipe_head_live_before.txt` — the staggered-plan before-row (`head_live` 1.0 mean orphans), which is the non-vacuous version of the closed-reader posture.
- `docs/audits/support/t_5db4cbba/sigpipe_matrix_after.txt` — the same harness on the fixed runner: 0.0 mean orphans in both postures, rc unchanged at 141.
- `docs/audits/board-pin-fork-t_8616f2a5.md` — the fork half of the same hazard: the dispatcher-wedge board-state gate reads board state through `hermes kanban` in a subprocess, where `board_pin`'s in-process scrub cannot reach, so the gate must hand the child an environment instead — the decision table (scrub the read / refuse the probe when the runner cannot be handed one) and what it deliberately leaves to `t_dad0da32` and `t_70c97264`. **live**
- `docs/audits/STOPGAP_REACHABILITY_t_3367cb04.md` — is the wake-dedupe stopgap deletable yet? Measured verdict: **no**. Deleting `gateway_wake_cursors` / `gateway_already_delivered` at `ae162a7f` turns 7 of `test_orch_waker_dedupe.py`'s tests red, 4 of them an actual doubled wake, because neither the deployed Hermes (`045881137d`) nor upstream `origin/main` has §3.1's `kanban_wake_claims` — the claim channel suppresses nothing and the cursor ledger is the only evidence channel. Carries the ordered deletion predicate, the two invariants a cleanup must not "simplify" away (a claim the same emitter holds is fan-out; one-claim-one-wake holds only while a claim means one destination), and the merge state that makes the cross-emitter dedupe not-yet-live. Tripwire: `hscc_daemon/tests/test_orch_waker_stopgap_load_bearing.py`. **live** (t_3367cb04)
- `docs/audits/wedge-default-board-pin-t_dad0da32.md` — decision record for the residual left by the card above: `dispatcher_wedge` rebuilt `multi` from the *slug* (`board != "default"`), so `default` was the one board the pin guard could not see; why (a) "default is a real board" was chosen over refusing, and why `multi` is read from autodown's enumeration instead of `bool(board)`. **live**
- `docs/audits/telegram-removal-plan.md` — plan for removing Telegram from hscc_daemon / bootstrap / scripts / cluster / api.
- `docs/audits/telegram-removal-report.md` — the removal, shipped (t_07fd5b86).
- `docs/audits/architect-rewrite-card.md` — card spec: project digest (bounded archive digest).
- `docs/audits/architect-rewrite-findings.md` — finding the second mechanism that rewrote card assignee to `architect`.
- `docs/audits/NOTES_t_507108a7.md` — re-carriage of `patches/hermes/` onto hermes v2026.9.11 (supersedes `docs/COMPAT-7.30.md`'s patch ledger).
- `docs/audits/NOTES_t_5132deb3.md` — cli-help follow-up: `cluster up/down --help`, escalate/autoscale `-h`, CLI-wide `-h` gap.
- `docs/audits/NOTES_t_fc307a51.md` — cli-help F5: top-level help surface.
- `docs/audits/PR33-FOLLOWUPS-t_36580090.md` — PR #33 review follow-up decisions.
- `docs/audits/REBASE_PR35_2026-10-18.md` — PR #35 rebase-onto-main resolution.
- `docs/audits/readme-review-t_0ae232a4.md` — README review (docs + hscc-skills + hscc-project), 2026-09-25. **superseded** by `docs/audits/README_REVIEW_2026-10-15.md`.
- `docs/audits/readme-review-t_d90de5b6.md` — README review (root + hscc-cli + install), 2026-09-25. **superseded** by `docs/audits/README_REVIEW_2026-10-15.md`.
- `docs/audits/audit-ux-pass-2026-09-24.md` — full audit + UX pass epic decomposition.
- `docs/audits/dead-code-audit-t_58f21007.md` — dead-code & dangling-reference audit.
- `docs/audits/verdict-api-autodown-status-read_t_85875291.md` — verdict on the question the parent read-surface audit left open: may a server route append to the daemon's log? `GET /v1/autodown/status` shares `hscc autodown status`'s payload builder, so one un-cached GET appended the kanban interlock WARN to `$HSCC_HOME/daemon.log` from the API process. VIOLATION, with the three readings that fail to keep the write, the repo's own-log convention (`api_cli.py`'s `log_file=API_LOG_FILE`, the rename-rotating handler), and the shipped shape — `autodown.silent_read()` around the one borrowed call, kanban leaf only, WARN budget deferred not spent. **live**
- `docs/audits/confirm-gate-audit-t_c77f243f.md` — confirm-gate audit: iOS client ↔ hscc-api.

### iOS / Phase-1 reconciliation & screen audits (record)

- `docs/audits/AUDIT_ACTIVITYFEED_t_03f8192d.md` — screen audit: ActivityFeedView.
- `docs/audits/AUDIT_APPROVALS_t_48bbf99b.md` — screen audit: ApprovalsView.
- `docs/audits/AUDIT_SessionHistoryView.md` — screen audit: SessionHistoryView.
- `docs/audits/AUDIT_SessionsView_t_bf2394ab.md` — screen audit: SessionsView.
- `docs/audits/CardsView-audit-t_cb300f9c.md` — screen audit: CardsView.
- `docs/audits/phone-performance.md` — phone performance audit.
- `docs/audits/token-auth-device-path.md` — token & auth handling audit, device path end-to-end.
- `docs/audits/verify-chat-roundtrip.md` — E2E chat pipeline proof (t_f909de4e).
- `docs/audits/stop-running-turn-audit-t_6efb89ff.md` — chat: stop/cancel a running turn — gap record.
- `docs/audits/monitor-liveactivity-t_03d318cd.md` — HSCC Monitor Live Activity work notes.
- `docs/audits/bgtask-crash-fix-t_1b8792ca.md` — BGTaskScheduler crash fix work notes.
- `docs/audits/t_ca133e7d_decode_drift.md` — decode-fixture drift recheck (the fixture additions the fixtures README counts).
- `docs/audits/phase1-api-history-disposition-t_e2856bfe.md` — Phase-1 [api-history] branch disposition.
- `docs/audits/phase1-approvals-autodown-disposition-t_b578972f.md` — Phase-1 [approvals + autodown controls] disposition.
- `docs/audits/phase1-chat-composer-disposition-t_d331843e.md` — Phase-1 [chat-composer] disposition.
- `docs/audits/phase1-detail-error-views-reconciliation.md` — Phase-1 [detail-error-views] ledger.
- `docs/audits/phase1-fleet-monitoring-reconciliation.md` — Phase-1 [fleet-monitoring] ledger.
- `docs/audits/phase1-serving-alerts-widget-disposition-t_c14a427c.md` — Phase-1 [serving/alerts/widget] disposition.
- `docs/audits/phase1-settings-profile-disposition-t_1bfe8908.md` — Phase-1 [settings-profile] disposition.
- `docs/audits/preserved_branches/AUDIT_BoardHygiene_t_c13011d7.md` — BoardHygieneView audit rescued from a deleted Phase-1 branch.
- `docs/audits/preserved_branches/REPORT_t_9b678f46.md` — AutodownView audit rescued from a deleted branch.
- `docs/audits/preserved_branches/REPORT_t_fd2be5be.md` — HealthResponse.decode fix report rescued from a deleted branch.
- `docs/audits/preserved_branches/searchview_audit_t_51bad645.md` — SearchView audit rescued from a deleted branch.

### RICH CLI theming epic + Phase-2 sweeps (record)

Audit notes (`*_audit.md`) ship with their e2e verify scripts (`*_verify_e2e.py`).

- `docs/audits/t_1ca5c6e9_audit.md` — theme `project` + `map_sessions` CLI output (card 1/21).
- `docs/audits/t_1ca5c6e9_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_b2d2c0ae_audit.md` — theme `message`/`ask`/`report`/`qa` output (card 2/21).
- `docs/audits/t_b2d2c0ae_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_4a548958_audit.md` — theme `review`/`roadmap`/`standup`/`why` output (card 3/21 group A).
- `docs/audits/t_4a548958_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_1b206473_audit.md` — theme archive/hygiene/incident/reconcile output (card 3/21 group B).
- `docs/audits/t_1b206473_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_8f0031e0_audit.md` — theme `daemon`/`daemon_install`/`start`/`update`/`init` output.
- `docs/audits/t_8f0031e0_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_c2cae6e9_audit.md` — themed Rich audit: sync/release/ingest/metrics.
- `docs/audits/t_c2cae6e9_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_d7a8d1f3_audit.md` — theme `doctor`/`decompose`/`legacy`/`lint`/`verify` (group C sub-b).
- `docs/audits/t_d7a8d1f3_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_e67544b1_audit.md` — theme hscc-cluster standalone CLI entry points (21 raw sites).
- `docs/audits/t_e67544b1_verify_e2e.py` — its e2e verification script.
- `docs/audits/t_e67544b1_verify_deployed.py` — its deployed-tree verification script.
- `docs/audits/t_28d1653c_report.md` — RICH CLI sparkrun-hermes final report.
- `docs/audits/t_69ddd670_report.md` — RICH CLI hscc_daemon residual (raw sites → themed).
- `docs/audits/t_6b994390_report.md` — RICH CLI hscc_daemon/api_cli.py (raw prints → themed).
- `docs/audits/t_baef4e5f_report.md` — RICH CLI hscc-roles (17 raw sites → themed).
- `docs/audits/t_e287cfb6_report.md` — generator emits + preserves per-profile `memory:` block.
- `docs/audits/demo_memory_regen.py` — hermetic demo for the card above (double-generate must not revert `memory:`).
- `docs/audits/t_e6bff987_audit.md` — cwd-dependent MissingStyle `error` flake in test_project.py.
- `docs/audits/t_d5780187_audit.md` — make test_standup.py hermetic (stop live-state flake).
- `docs/audits/rich_markup_escape_t_716cf37c.md` — Rich markup injection in human views: audit + fix.
- `docs/audits/t_04e16e60_theme_sweep.md` — Phase-2 [detail-template] theme sweep audit.
- `docs/audits/t_320a8332_theme_sweep.md` — Phase-2 cluster + control surfaces theme sweep.
- `docs/audits/t_b89d9029_theme_sweep.md` — Phase-2 [project-sessions] theme sweep audit.
- `docs/audits/t_dacdbc4a_theme_sweep.md` — Phase-2 [chat] theme sweep audit.

### memori capture chain (record)

- `docs/audits/t_3969ace6_memori_capture.md` — root cause of memori_byodb silence since 2026-06-13.
- `docs/audits/t_57e5b3f7_memori_capture_fix.md` — fix: capture never wrote conversation/facts.
- `docs/audits/t_9e8732b8_memori_profile_capture.md` — capture still not working after the first "deployed" fix.

### memori embedding cache (record)

- `docs/audits/fastembed-cache-dir-t_317a0f30.md` — why the memori SDK's vendored `fastembed` crate wrote one 87 MB model cache per cwd (nine roots / 782 MB measured on this host), the red/green proof that `FASTEMBED_CACHE_DIR` is honoured by the compiled crate, and why the pin lives at provider import rather than in the hermes-owned gateway launchd plist. **record** (t_317a0f30)

### memori SDK shadowing (live)

- `docs/audits/memori-sdk-shadowing-t_2ab0eda1.md` — why the cloud provider dir named `memori/` shadowed the installed `memori` SDK for any repo-root/plugins `sys.path` process, the measured options (private-name load ruled out, rename chosen), the rename to `memori_cloud/`, the installer's `RETIRED_PAYLOAD` migration for stale deployed dirs, and the regression check. **live** (t_2ab0eda1)

### test environment: the thin sibling interpreter (record)

- `docs/audits/sibling-interpreter-hermes-gap_t_02c98915.md` — why 21 hermes-integration tests hard-failed under the sanctioned `p313` sibling interpreter (it is a thin pytest env with no `ruamel`/`hermes_state`), the 21-test roster, the measured rejection of dep-stuffing the sibling env, and the capability-probe skip posture now written into `scripts/run_tests.sh`. **record** (t_02c98915)
- `docs/audits/require-real-hermes-lazy-sibling-seam_t_ace3c8d5.md` — measured-clean follow-up to the same predicate weakness: the five `require_real_hermes`-gated files were swept file-alone on the CI-faithful thin venv, `p313` and canonical (0 errors; on thin the gate does **not** skip — the gated tests run) and an `sys.addaudithook` import-attempt counter shows they never enter hermes' `connect()` at all, while a control that does enter it dies at `kanban_db_connect.py:766` on thin. Records why (`list_boards()` never connects; `orch_waker` opens its own read-only URIs), the `HERMES_DELEGATED_CHILD_CONTEXT` fencing posture that masks this seam, and two instruments that produced fake zeros before the audit hook. **record** (t_ace3c8d5)

### Test-suite leg strategy (live)

- `docs/audits/hscc-bootstrap-leg-strategy-t_b9e517a9.md` — fresh `--durations=0` measurement of the `hscc-bootstrap` leg (1183 passed in 292.03 s, 14 CPUs, load 2.13/2.53): the three installer-subprocess files are 177.54 s = 60.8 %, every duration is spread rather than timeout-quantised, and the decision is **leave as-is** — share-installed-home loses test isolation, split-leg moves wall time without reducing it on the serial runner. **live** (t_b9e517a9)
- `docs/audits/merge-queue-gate-leg-timings_t_fdc2bff0.md` — the merge queue's local gate measured leg by leg (roster **1323 s** at `ps -o pri` 20, `hscc-api`+`hscc_daemon`+`hscc-bootstrap` = 76 %) against the same suite inside the live gate at **pri 4** (the `scripts` leg alone ≥1362 s vs **192 s**, ≥7.1x), the four `taskpolicy` A/Bs showing the 2.17.3 QoS elevation cannot reach the launchd `ProcessType => Background` role (`-c utility` leaves a `-b` child at 4, `-B -p $$` exits 0 and still reports 4, no `default` clamp exists on this macOS), the serial-vs-three-deep A/B at gate priority (188 s vs **96 s**, all legs green), and the ranking that follows: the plist is the 4–7x and is operator-owned, bounded leg concurrency is the ~2x that is reachable in code and is capped by the longest leg, and `MAX_LOCAL_TEST_LEGS = 3` narrowing is already live and cannot reach the target alone. **live** (t_fdc2bff0)
- `docs/audits/parallel-default-two_t_97013930.md` — `HSCC_TEST_PARALLEL`'s default moving 1 → 2, and what that contract change cost: both stream readers checked before the flip (`during suite:` has no parser anywhere — the grep, not an argument; merge_queue's digest anchors read the stream at the **default** width because `_selected_leg_gate` sets legs and never a width, and the queue runs one `run_tests.sh` at a time under `flock`), the two consecutive full-roster runs and the narrowed `hscc_daemon scripts` gate timed at gate QoS rather than derived from per-leg durations, why 2 and not 3, and what would move it back. **live** (t_97013930)
- `docs/audits/packed-roster-reds_t_4fc35c1f.md` — the three red legs that kept `HSCC_TEST_PARALLEL`'s default at 1, measured one by one: neither of the two mechanisms the parent card suspected (the runner's deferred reaping, the pack's own process groups) caused any of them; `hscc-api`'s `('Z', '<defunct>')` setup error is a race inside the `sidecar` fixture asserting liveness of the child its own `stop` mode tells to exit (8/30 red under bounded burners with **no packing at all**, 0/25 at ordinary priority, 0/25 for the `serve` arm under the same load), `.github/scripts` was deterministic and never ran because the pack spliced that leg's *path* into a log *filename*, and `scripts` came back green packed. **live** (t_4fc35c1f)

### Read doors that write `daemon.log` (live)

- `docs/audits/latent-read-warns_t_4dcb34e6.md` — the four latent read-path WARNs left over from the read-surface audit: a per-leaf verdict table (`board_pin._emit`, `node_pauses._warn`, `kanban_live._note_caps_unreadable` → **FIX**; `kanban_pause._warn_pin_once` read-refused → **ACCEPT**, with the call-graph proof), and the shape the fixes must keep — a nameable WARN route per module borrowed by a `silent_read()` context manager that echoes to stderr instead of appending to `$HSCC_HOME/daemon.log`, and restores the budget in `finally` because a silent mute would be a fail-open dressed as a fix. Explains why the doctor door guard is structurally blind to latent leaves (no sandbox arms a pin or plants a corrupt overlay), why the mute lives at the borrower and never inside `collect`, and which `kanban_cli.py` / `kanban_live.py` / `cards_live.py` seams must nest rather than widen. **live** (t_4dcb34e6)
- `docs/audits/leg-tmp-leak_t_b94a2b39.md` — why a leg pack leaked its `/tmp/hscc-legs-*` dir, measured signal by signal against the shipped runner (`QUIT` 3/3 leaked dirs and orphaned both legs; `KILL` 3/3; `TERM`/`INT` clean, which is why the trap-only candidate is a no-op for this bug and why `SIGKILL` — no handler at all — is the case only a sweep can reclaim), the ruling (a bounded **age**-floor sweep at 3× the queue's own cap on one invocation, so a sibling worker's live pack is never deletable without any liveness probe, plus `HUP`/`QUIT` handlers that reap the legs and re-raise to keep `$?` at `128+N`), the two premises it corrected (the card's pre-existing dirs were *test-stub* residue, provable from the `7 passed in 0.2s` line and a missing `legs.tsv`; and `find /tmp` sweeps nothing on macOS because `/tmp` is itself a symlink), and the three scope lines it refuses to cross (untrapped `SIGPIPE`, the window after the pack where `SIGINT` is restored to its default disposition, and sweeping on the serial path). **live** (t_b94a2b39)
- `docs/audits/sigpipe-orphan-legs_t_5db4cbba.md` — the `SIGPIPE` that card left out, decided with the measurement it declined to guess at. The enumeration first: every real pipe in the runner is a command substitution with an **external** writer (three `$(ps … | tr …)` on the measured base; five of the same class in the port erratum, audit §6), and **no** `| head` / `| wc` / `| grep` and no builtin writer anywhere — so the "script that pipes through head/tr" premise describes the *caller's* pipeline, not the script's interior. Then the trap matrix on the shipped bash 3.2.57: every shape that exists is rc 0 with a `PIPE` trap and rc 0 without, and a `| head` inside a command substitution never reaches the parent shell either; the only shape that changes is the runner's own stdout being a closed pipe, and that was **already** fatal at rc 141 — so the trap adds cleanup, not a death, and the feared benign-consumer regression does not exist. Two corrections to the parent audit's record: `PIPE` *does* leak the dir (1/3 in the closed-reader posture, so "measured never to leak" was an artefact of measuring only the external posture), and a uniform-leg plan scores a **vacuous** zero orphans because the runner's next write to stdout falls exactly when those legs have just finished — the staggered `SIGPROBE_PLAN` is what makes the posture able to fail. Ruling: `_on_fatal_signal PIPE 141` beside `HUP 129`/`QUIT 131`, re-raising so `128+N` is byte-identical (2.0 → 0.0 and 1.0 → 0.0 mean orphans), with the rejected watchdog alternative named and the reason it was rejected (killing a remembered process group by pid on a host where several cards run packs concurrently is the name-based-sweep hazard the runner already refuses). **live** (t_5db4cbba)
- `docs/audits/memori-recall-identity-t_7f3acbcb.md` — the two orch turns whose byte-identical recall blocks the reviewer measured: replaying the two full persisted queries through the plugin path **refutes** the suspected query-path collapse (distinct inputs → distinct blocks), and the three laws that instead hold — engine truncation past ~2000 query chars (identical heads + distinct tails → byte-identical top-5 incl. scores), template dominance (shared card-prefix → shared top-3), and cluster collision (the rendered block carries no date and no score, so two turns landing on one near-duplicate fact cluster render the same block text) — with the shipped fixes: date on every entry, mild recency re-rank, a query-excerpt INFO log, and the distinct-queries-get-distinct-blocks pin. **live** (t_7f3acbcb)

### Packed-leg verdicts: harness failure vs test failure (record)

- `docs/audits/pack-harness-failure-verdict_t_f508ce51.md` — decides the question t_692814f5's log-path fix left open: a packed leg the **harness** could not run was reported byte-for-byte like a leg whose **tests** failed. Decided as a distinct verdict ON the anchored `✗` row rather than an extra diagnostic line, because both readers are anchored — `merge_queue._failure_lines` keeps only `^(FAILED|ERROR)\s` / `^✗\s` / `^\d+ failed\b` lines (so an unanchored note never reaches a gate handback), and `.github/scripts/leg_verdict.sh` calls `pytest exit 1` an ordinary TEST failure, i.e. `::warning::` + a GREEN check with `HSCC_TESTS_ENFORCE` unset — so the failed-redirect instance (`wait` leaves **1**) was advisory-green in CI while the SIGKILL instance (leaves 137) was hard-red by luck. Records why the empty log is load-bearing and not decoration, why the class is pack-only (the `.rc` record is a pack-only artefact; the serial row is byte-identical), the four readers checked before the wording was chosen, the executed red/before pair (4 failed / 6 passed against `cc72fbf7`, the 6 survivors being the controls that must not move) and the card's own repro pair with the pre-flatten `logf=` re-applied. **record** (t_f508ce51)

### HSCC-AUDIT-2026-12 — sparkrun contract (draft)

- `docs/audit/2026-12/AUDIT-merge-queue.md` — read-only audit of the merge queue grading/rebase/re-queue lifecycle (24 h drop rule, `waiting:draft` handling, grade-attempt branch moves): findings per `file:line` with repros or verified-clean verdicts. **live** (t_a104d8ee)
- `docs/audit/2026-12/AUDIT-sparkrun-contract.md` — static diff of every hscc consumption of sparkrun against the **0.4.2 runtime** (editable install resolved exactly as `sparkrun_bin` resolves it): the `_SPARKRUN_STATUS_SCRIPT` symbol chain, job-meta keys and every CLI verb/flag verified **intact** (negative result stated), and the drift found — the fork's `bba61557` solo-entry rename (`cluster_id`→`workload_id`) half-ported: `node_pause_exec` reads both spellings but `health.py:629` (`?`-ids in the fleet view) and `launch_guard.py:160` (unnamed refusals) don't, masked by a green guard-suite whose fixtures still encode the pre-rename key; plus `sparkrun_bridge` still carrying the pre-t_b543e530 PATH-dependent venv resolution. Three strict-xfail repros pin the drift. **draft** (t_4ceebcce)
