# hscc-cluster

The cluster-control plugin: the **main-orchestrator-only** toolset Hermes uses
to see and shape the DGX Spark cluster, plus the topology-free template engine
and the agentic work-flow helpers.

> Loaded by Hermes via `register(ctx)` in `__init__.py`. Worker roles never get
> this toolset — only the ONE main orchestrator (named at bootstrap, default
> `general`) can change cluster shape.

## When you touch it

New cluster/health tools, the template intent format, or the apply pipeline.
The template **format reference** is
[`templates/README.md`](templates/README.md), not this file.

## Tools (registered into the `hscc-cluster` toolset)

| Tool | What |
|------|------|
| `discovery_status` | Single source of truth for live topology (orchestrator/workers/NAS, `source: live\|cache`); `probe=true` adds per-node VRAM / power-draw idle / vLLM health. |
| `nas_status` | NAS node + a single mount probe (no fan-out — honors the NAS staging limit). |
| `cluster_status` | Running models, idle nodes, serving units (+ free-VRAM when probed). |
| `list_recipes` / `pick_node` | Browse sparkrun recipes / choose an idle worker. |
| `provision_model` / `stop_model` / `model_health` | Model lifecycle (guarded: `confirm=true`). Correct sparkrun invocation (`--cluster/--port/--ensure`). |
| `node_pause` / `node_resume` / `node_paused` | Park a node for maintenance (stop its units + record the pause the heal paths skip) / restart the recorded units and clear the pause + heal strikes / list what is parked. Guarded: `confirm=true`; the read is read-only. Both halves call `hscc node …`'s own verb functions — no second policy to drift (t_c28f4f14). |
| `autodown_status` | Idle autodown state: armed?, idle window, state (reconciled against the live serving probe), last activity, and which interlock holds a teardown off. **Read-only** — same payload as `hscc autodown status --json` (it calls that verb), so CLI, route and tool cannot disagree. No tool for `enable`/`disable`/`wake`/`cancel`: fleet-power mutations are operator scope (t_c036808c, audit §2.4). |
| `merge_queue_status` | Per-project merge-queue state: enabled (or why off — no repo / no GitHub remote / no gates), paused, queue depth + entries, waiting head, in-flight PR, last outcome. **Read-only** — same payload as `hscc merge-queue status --json` (it calls that verb), so CLI, route and tool cannot disagree. No tool for `add`/`remove`/`pause`/`resume`/`enable`/`disable`: the queue force-pushes and squash-merges, so an agent-writable merge door is a self-merge path (t_96134d32, audit D8). |
| `doctor` | Every HSCC doctor check as structured findings — `checks[]` with `name` / `ok` / `detail` (the one-line cause) / `fix` / `fatal`, plus `ok` and `fatal_failures`. **Read-only** — it runs the operator's own door (`python3 hscc-bootstrap/doctor.py --json`, the command `bootstrap.sh` Stage 1 runs) and relays its payload, so CLI and tool cannot disagree and nothing is cached. No tool for `--fix`: that mode rewrites `config.yaml` via `enable_plugins.enable`, so repair is CLI-only (t_7f570861, audit §12.2 D11 — the *route* was refused because doctor reads this host; an agent tool runs on this host and stands). |
| `heal_status` | Per-node heal-breaker strikes: actions inside the rolling window, the age of each strike, whether the daemon is refusing to heal that node and for how long, and the `hscc heal-clear <node>` verb it deliberately does not expose. **Read-only** — `heal_breaker.snapshot()`, the same module and arithmetic `hscc heal-status` and every heal path use. No `heal-clear` tool: clearing re-arms the repair paths, so it stays an operator CLI verb (t_14b86753, audit D4). |
| `main_status` | The configured main orchestrator and its live shape: name/profile/board from `hscc-roles/main_orch.py`, tmux pane + busy/idle state from the same discovery `hscc main status` uses, and the daemon waker's enabled/freshness/board state. **Read-only** — the main half is the `hscc main status --json` payload (it calls that verb); `main start`/`wakeups`/rename stay CLI-only (t_c920b0ca). |
| `vllm_logs` / `node_diagnostics` / `nas_diagnose` | Debug a node / NAS. |
| `restart_model` / `remount_nas` / `repair_nas_export` / `reap_orphans` | Self-heal (guarded). |
| `orch_message` | Orchestrator-to-orchestrator **nudge** (queue-only, signed, audited) — see [Orchestrator-to-orchestrator messaging](#orchestrator-to-orchestrator-messaging). |

## Modules

- `discovery.py` — the keystone. `discover()` resolves topology **live → cache →
  fail-loud** (no silent fake-IP fallback). Idle is classified by **power draw**
  (≈<15 W on GB10), not util% (which reads ~96% idle). New sparkrun nodes are
  **auto-adopted**.
- `template_intent.py` + `templates/` — templates describe **intent only** (no
  IPs, no ports); at apply, `resolve()` maps them onto the live cluster
  (orchestrator→gateway, `workers: all|N|remaining` → real nodes) and
  auto-assigns ports. `recipe_cost.py` parses `sparkrun show`'s VRAM Estimation
  so placement only proposes layouts that **actually fit** (incl. 2 models
  co-located on one node).
- `cluster_template.py` — the apply pipeline: load yaml → `resolve(discover())`
  → `validate_resolved_plan` → write `serving.json`/`models.json`/`config.yaml`
  + proxies + provision. Transactional: snapshots to `~/.hscc/rollback/<ts>/`
  and **auto-rolls-back** on a failed apply; records the active template in
  `~/.hscc/applied_template.json`. Worker-facing model ids are
  **probe-before-write** — see
  [`docs/DESIGN-probe-before-write.md`](../docs/DESIGN-probe-before-write.md).
- `workflow.py` — the idempotent-resume probe (`probe_task_state`) + the
  `kanban_task_claimed` hook that posts a "resume, don't redo" note to a
  re-dispatched worker, built from its task branch's committed state.

## CLI

Merged into the main `hscc` CLI (this plugin also exposes the same engine as a
library the merged CLI imports):
- `hscc template <list|status|validate|preview|apply> [name] [--confirm] [--take-node <node>]`
  (`--take-node` on `apply` reclaims ONE explicitly named node first — guarded
  stop of its current unit + release of its serving.json record — so the apply
  may place a different family there; refuses the orchestrator node, a draining
  backend, an active media job store, and a family left with no ANSWERING unit)
- `hscc cluster <status|hosts|monitor|jobs|info|stop|down|up>`
- `hscc orch inject <profile> "<message>" [--mode auto|plain|queue|steer] [--pane PANE] [--dry-run] [--json]`

## Orchestrator-to-orchestrator messaging

Two surfaces, one engine: a CLI verb for a human at the terminal and a tool for
an orchestrator profile, both reaching the same pane-delivery module. Neither
one re-implements pane logic — `hscc-api/repl_inject.py` owns discovery, the
exactly-one-pane rule, the busy read and the mode→verb table, and this plugin
never runs `tmux` itself.

### The CLI verb (`cmd_orch_inject` in `hscc.py`)

```
hscc orch inject <profile> "<message>" \
    [--mode auto|plain|queue|steer] [--pane PANE] [--dry-run] [--json]
```

It is a thin wrapper over `repl_inject.inject`: `--mode` goes straight through
(vocabulary `auto | plain | queue | steer`, plus the accepted legacy alias
`interrupt` == `plain`; `auto` = `/queue` while the target is busy, a plain
send when idle), and the CLI derives no prefix and reads no screen of its own —
so a dry run cannot disagree with a real send.

| Flag | Effect |
|------|--------|
| `--mode` | `auto` (default) / `plain` / `queue` / `steer`; passed straight to `repl_inject`. |
| `--pane` | Pin the target to a specific tmux pane id/target instead of resolving by profile. |
| `--dry-run` | Resolve + report the plan (target, busy, verb) and send **nothing**; adds the one-line `line` from `format_plan`. |
| `--json` | Machine path — the raw receipt dump (rendering stays in the entry point). |

Receipt keys: `pane`, `target`, `profile`, `busy`, `mode`, `verb`,
`interrupts`, `chars`, plus `text` on a dry run and `sent_text` on a real send.
A refusal **raises** — `InjectError` (`no_panes` / `ambiguous` / `tmux` /
`empty`) or `ValueError` for bad argv — and the dispatching entry point renders
it (raw JSON with `--json`, one reported line otherwise, exit 1). `hscc orch …`
routes through the unified CLI's `orch` group branch (`hscc_daemon/hscc.py`,
the sibling of `cluster`/`template`), which loads this engine and owns only
rendering + exit codes; the engine also registers the verb in its own
`COMMANDS` (`orch` group, `orch-inject`, `inject`) for the standalone entry.
Needs `hscc-api` deployed next to `hscc-cluster`, since `repl_inject` lives
there.

### The tool (`orch_message` in `orch_message.py`)

Registered in `__init__.py` into the `hscc-cluster` toolset as
`orch_message(to, message, ref_card=None)` — an orchestrator-to-orchestrator
**nudge**, not a general messaging API. Every rule is enforced in code:

1. **Both ends are orchestrators.** The sender is the *running* profile's
   identity (`HERMES_PROFILE`, falling back to the `profiles/<name>` leaf of
   `HERMES_HOME`, else `default`) — never an argument, so a sender cannot sign
   as someone else. Each end must be a `*-orch` profile **or** the configured
   main orchestrator (the name `hscc-roles/main_orch.py` resolves — the same
   source `hscc main status` reads, so a renamed main needs no edit here);
   worker profiles and `default` are refused even if a config names `default`
   as the main, as is `to == sender`. If the resolver is unreachable the tool
   falls back to the `*-orch` rule alone rather than guessing a name.
2. **Queue-only.** Delivery always asks `repl_inject` for `mode="auto"`, so a
   nudge queues behind a running turn; `steer` is never chosen by this tool.
3. **Auto-signed.** `[from <sender-orch>] ` always, plus `re: t_xxxx ` when
   `ref_card` names a kanban task (`t_` + hex).
4. **Rate + loop guards.** At most `max_per_hour` messages per `(sender, to)`
   pair — **default 6** — and a turn whose inbound text already starts with
   `[from ` may not be answered with another `orch_message` (the reply-loop
   guard, fed by the `user_task` context kwarg; without it the guard is a
   documented no-op).
5. **Audit.** Every call — sent *and* refused — appends one JSONL line to
   `~/.hscc/state/orch_messages.jsonl`: `ts`, `from`, `to`, `ref_card`, `chars`,
   `delivered`, `verb`, `reason`, `pane`, `body_preview` (first 200 chars; the
   full body is never stored) and `session_id` when the caller supplied one.
   `HSCC_DIR` relocates the base dir.

That log is the rate limiter's **only** state, so the tool is fail-closed: when
the audit log cannot be appended, the nudge is refused *before* a pane is
touched (an uncountable nudge is exactly what the guard exists to stop).

**Rate-cap config knob** (precedence: file → env → default 6; a non-integer or
a value below 1 falls through rather than disabling the channel or making it
unlimited):

```json
{ "orch_message": { "max_per_hour": 6 } }
```

…in `<hscc-dir>/cluster.json` (default `~/.hscc/cluster.json`), or
`HSCC_ORCH_MSG_MAX_PER_HOUR=6` in the environment.

Refusals are machine-readable `reason` values: `bad_args`, `empty_message`,
`bad_ref_card`, `sender_not_orch`, `target_not_orch`, `self_message`,
`loop_guard`, `rate_limited`, `no_pane`, `ambiguous_pane`, `transport_error`,
`repl_inject_missing`, `audit_unwritable` (`sent` on success). A refusal never
touches a pane.

The matching policy line is generated, not prose in this file: rule 11 of the
`## How you manage work` block in `hscc-roles/generator.py` puts it into every
`<project>-orch` SOUL — `orch_message` is the nudge ("look at t_xxx on <board>,
it's done/needs you"), never the work order; work itself always goes on a card
on the right board.

## Tests

`tests/` — run: `python -m pytest tests/ -q`. Integration tests assert
generated files / real git, not mocks.
