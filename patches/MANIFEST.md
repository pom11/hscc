# HSCC upstream patch set

HSCC runs **official** hermes + sparkrun. The local edits we depend on are
captured here as `git format-patch` artifacts and reapplied onto a fresh
upstream checkout by `apply_patches.py`. This replaces maintaining long-lived
forks (the "painful updates" problem): pull the upstream release, reapply the
small curated delta, done.

## hermes/ — applies onto NousResearch/hermes-agent

**Re-based onto v0.23.0.** The kanban review-flow feature that powered
HSCC's WS4 autonomous-review gate was absorbed upstream — upstream now ships
`kanban_request_review` / `request_review` / `claim_review_task` /
`request_changes` + KANBAN_GUIDANCE coverage (strict superset of the fork's
`kanban_submit_review`), so the old 0006 patch is **dropped** (documented
below). What remains carried is the unabsorbed delta:

| Patch | What |
|-------|------|
| 0001 | fix(kanban): rewrite unknown create-assignee to default_assignee (`tools/kanban_tools.py`) |
| 0002 | feat(kanban): pure review-pairing transform for decompose (`hermes_cli/kanban_decompose.py` + `tests/test_kanban_review_pairing.py`) |
| 0003 | feat(kanban): auto_review config policy reader (`hermes_cli/kanban_decompose.py`) |
| 0010 | test(kanban): prove caps resolve live each tick (`tests/gateway/test_kanban_caps_live_reload.py`) |
| 0011 | fix(kanban): reset started_at on reclaim and set fresh on each claim (`hermes_cli/kanban_db.py`) |
| 0012 | feat(kanban): configurable out-of-tree worktree root for compiler-root repos (`hermes_cli/kanban_db_workspace.py` + `tests/hermes_cli/test_kanban_worktree_isolation.py`) |
| 0013 | fix(kanban): resolve a card whose `active_pr` PR is already MERGED; terminal `active_pr_resolved` hold, cached merge-state probe, deduped guarded event (`hermes_cli/kanban_pr_acceptance.py` + `hermes_cli/kanban_db_dispatch.py` + `hermes_cli/kanban_db_respawn_guard.py` + `tests/hermes_cli/test_kanban_active_pr_merge_resolve.py`) |
| 0014 | fix(kanban): a worker startup fatal books its named reason on the card (`gateway/session_kanban.py` + `hermes_cli/kanban_worker_client.py` + `tests/gateway/test_kanban_result_exit.py`) — pending upstream as DRAFT PR 172674; applies clean onto v1.0.2 pristine and onto the 0001..0013 carrier stack |
| 0015 | fix(kanban): workspace fallback resolves the owning repo via git-common-dir and refuses a branch mismatch by name — never reuses another task's worktree (`hermes_cli/kanban_db_workspace.py` + `tests/hermes_cli/test_kanban_worktree_fallback_ownership.py`); applies clean onto v1.0.2 pristine and onto the 0001..0014 carrier stack |
| 0016 | fix(kanban): an `active_pr` completion is bound to the card's OWN published PR — repo + number from `completion_contract` (exact PR URL), or repo + `branch_name`-vs-head-ref (`OWNER/REPO` contract); a merged URL from any other repo/branch/number is refused with a named reason and left `blocked needs_input`, never `done` (`hermes_cli/kanban_pr_acceptance.py` + `hermes_cli/kanban_db_dispatch.py` + `tests/hermes_cli/test_kanban_active_pr_merge_resolve.py`) — hardens 0013 (security review 12-24); applies clean onto v1.0.8 pristine and onto the 0001..0015 carrier stack |
| 0017 | fix(kanban): a worker killed while a gateway restart marker is fresh books as a `gateway_restart` requeue — source phase restored, named reason, `consecutive_failures` never charged, `gave_up` structurally impossible; new persistent `.gateway-restart.json` marker written beside every planned stop (reader-side TTL only) (`gateway/status.py` + `hermes_cli/kanban_db_dispatch.py` + `tests/hermes_cli/test_kanban_gateway_restart_requeue.py`); applies clean onto the 0001..0015 carrier stack (measured at 929eeefd902) and onto the v1.1.0 trial tree (measured at 9c140d2ef66) |
| 0018 | fix(kanban): `resolve_dispatch_caps` falls back to the ROOT home's DECLARED caps when the profile home declares none — caps bound the HOST but every home read only its own config, so a manual dispatch from a cap-less profile resolved None while root declared one (2026-12-25 overload entry; #1107's propagation + doctor row is the primary close, this is the defense-in-depth). An explicit home value always wins (incl. `max_spawn: 0` paused); the root read is the EFFECTIVE layer only — a `DEFAULT_CONFIG` value is not a declaration — via `ConfigStore.root()`, and an unreadable/guarded root resolves `{}` = exactly today's behavior (fail-safe, 0009's law). `default_assignee` is routing, not a cap — stays a per-home island (`hermes_cli/kanban_db_dispatch.py` + `tests/hermes_cli/test_kanban_caps_root_fallback.py`); applies clean onto v1.0.8 pristine and onto the 0001..0016 carrier stack, and is order-independent with 0017 (PR 1102, which edits the same file) in BOTH merge orders |
| 0019 | fix(kanban): refuse new worker starts while the data volume is under 5 GB — `DISK_REFUSE_FREE_BYTES` (pinned to hscc `disk_pressure.REFUSE_FREE_BYTES` by `hscc-bootstrap/tests/test_disk_refuse_gate.py`), refused-not-dropped at the spawn gate before any claim/lock/run-row, `DispatchResult.disk_free_bytes` carries the measurement, read-only statvfs fail-open; pairs with the daemon `disk` WARN stream (t_a51cbbed, incident: 178 MiB free silently killed ~7 workers) (`hermes_cli/kanban_db_dispatch.py` + `tests/hermes_cli/test_kanban_disk_guard.py` + `tests/conftest.py` neutralization); numbers 0017/0018 are claimed by open PRs #1102/#1109; applies clean onto v1.0.8 pristine and onto the 0001..0016 carrier stack |
| 0020 | fix(kanban): the decomposer SKIPS block-loop cards — a triage task whose `block_recurrences` sit at the loop-breaker limit (`block_loop_detected` provenance) is refused at the `decompose_task` entry BEFORE the auxiliary LLM call: no invented children from the block text, no title/body promotion, no assignee rewrite; the card stays byte-identical in triage for a human/orchestrator (guard keys on provenance, not the column — plain rough-idea triage intake still decomposes). Live incident 12-25 21:05: a card blocked twice for a LEGIT gate was fanned into phantom children from its refusal text and re-assigned — nearly built from a forbidden commit (`hermes_cli/kanban_decompose.py` + `tests/hermes_cli/test_kanban_decompose_block_loop_skip.py`, red-first on the carrier tip); numbers 0017/0018/0019 are claimed by the open replay lanes (#1102 / P2 dispatch-caps / disk-watermark pair) — 0020 skips ahead by design, file-disjoint from all three; applies clean onto v1.1.0 pristine and onto the 0001..0016 carrier tip `9c140d2ef66` (both `git apply --check`-measured 12-25, t_fe69119f); hermes branch `hscc/carrier-0020-decompose-block-loop-skip` @ `99d3727e9b9` on the fork remote; standalone green on v1.1.0+0020 (10 tests incl. the plain-intake control) |
| 0021 | feat(kanban): a GENERIC dispatch gate — the veto hook before claim. New module `hermes_cli/kanban_dispatch_gate.py` (`register_dispatch_gate` / `get_registered_dispatch_gate` / `dispatch_gate_registered` / `check_dispatch_gate`), consulted in `_dispatch_lane_task` right before the claim on **both lanes**: a registered hook `kanban_dispatch_gate(task, board, dry_run=False) -> reason \| None` returning a non-empty reason holds the card in its lane — refused, not dropped — (`ready`, or `review`: a review card held by the gate stays `review`, the reviewer starting through this same hook per PR 1149 `f4daee86c3`), booked as a deduped `dispatch_gated` event, once per reason CHANGE, never per tick, plus a `DispatchResult.dispatch_gated` bucket next to `respawn_guarded`. **Dry-run propagation** (NESTED 05b hole 6): a `--dry-run` tick calls `check_dispatch_gate(task, board, dry_run=True)` so the hscc `Gate.check` decides without booking; back-compat is resolved once per call via `inspect.signature`, NOT TypeError sniffing — a 2-arg hook stays callable with its verdict path unchanged. Fail-closed: a hook that raises arrives as a hold naming the error; `check_dispatch_gate` itself never raises; the hook returns None early for cards outside its remit, so a partially broken gate can only hold what it claims to police. With nothing registered the hook is never invoked — zero behaviour change (the nested-projects pin). Synchronous, documented fast: no network, no subprocess (nested-projects design 2026-12-24; the hook NESTED 05/06's resource/wait gates register onto). `tests/hermes_cli/test_kanban_dispatch_gate.py`: 24 hermetic tests red-first on the carrier tip (collection ImportError), the three dry-run propagation laws additionally red on the pre-propagation content, dry ticks book NO `dispatch_gated` event, review-lane holds stay `review` and book once per change. Applies clean onto v1.1.1 pristine AND onto the 0001..0020 carrier tip (both `git apply --check`-measured 12-28, t_980589bb: v1.1.1 = `4f19896848c`, 0020 tip = `e5b5f1d5527`) |
| 0022 | fix(kanban): the disk-refuse floor is a SETTING — `HSCC_DISK_REFUSE_FREE_BYTES` (bytes; default unchanged at 5 GB, shipped as `DISK_REFUSE_DEFAULT_BYTES`; non-numeric, non-positive or non-finite text keeps the default; read once at import like the constant it replaces) — the dispatch gate reads the SAME name the hscc daemon surface `disk_pressure.REFUSE_FREE_BYTES` reads, so one knob retunes both readers together and a half-wired rename fails the hscc pin instead of surfacing on a full volume (audit 2026-12-28 finding 9; the pin moves from one frozen number to name + default equality, `hscc-bootstrap/tests/test_disk_refuse_gate.py`) (`hermes_cli/kanban_db_dispatch.py` + `tests/hermes_cli/test_kanban_disk_guard.py`, 2 new tests, 7 green on the 0021 carrier tip); applies clean onto the 0019..0021 carrier tip (`git apply --check`-measured at `17251823a6d`) |

Notes on the re-base:

- **0004/0005 dropped**: these wired review-pairing into decompose then removed
  that wiring (net-zero churn). Under the acceptance gate each patch must apply
  independently to pristine, which a removal-only patch cannot. The net intent
  (helpers present, auto-pairing OFF) is preserved by 0002+0003 alone.
- **0006 dropped (absorbed)**: upstream v0.23.0 already implements the
  review flow natively as `kanban_request_review` (see above).
- **0007 dropped (absorbed)**: v0.22.0 moved the holographic memory provider out
  of core into the external plugin catalog, so `plugins/memory/holographic/` no
  longer exists upstream and the removal patch is obsolete.
- **0008 dropped (absorbed)**: v0.23.0's `_board_path` honours an explicit
  `board=` outside fenced workers via `_explicit_board_slug` /
  `_explicit_board_intent_pinned`, so the board-precedence fix is upstream; the
  remaining delta is only the worker/subagent fence, which we accept.
- **c873decc80 absorbed**: the carried `deterministic session-end flush`
  (c873decc80) touched both `cli.py` and `kanban_db.py`. Upstream already
  finalizes the single-query worker session deterministically and flushes the
  session-store before the kanban `os._exit(0)` signal path, and its board
  precedence now matches 0008's intent (dropped above), so no part remains.
- **0009 dropped (absorbed, v1.0.2)**: upstream v1.0.2 re-reads the dispatch
  caps natively every tick — `_KanbanDispatcher.refresh_caps` / `_live_caps`,
  called per tick by `_kanban_dispatcher_watcher`
  (`gateway/kanban_watchers.py`) — and an untrusted config read fails CLOSED
  (`_UntrustedCapRead` keeps the last-good caps), stricter than 0009's
  degrade-to-None. Proof (t_34b1c40d): a throwaway v1.0.2 worktree
  (750c82d8c6) + {0001, 0002, 0003} + the re-rolled 0010 ran
  `tests/gateway/test_kanban_caps_live_reload.py` 4/4 green with 0009 absent
  (upstream's own `test_kanban_dispatcher_live_caps.py` 4/4 green on the same
  tree; mutation probe with `refresh_caps` no-op'd turns the behavioural test
  red). The original proof method — old 0010 green without 0009 — was
  mechanically impossible: 0010 imported `_resolve_dispatch_limits`, a symbol
  only 0009's body added (collection ImportError on 1.0.2), so the old pin
  passes in no configuration on v1.0.2.
- **0010 re-rolled (v1.0.2)**: regenerated against the native seam — same
  behavioural claim (a caps edit applies on the next tick, no restart),
  driving the real loader against a real config.yaml, plus a pin of the
  fail-closed delta (`max_spawn: many` is rejected and the current caps keep
  serving; 0009 passed it through raw).
- Spread across 5 modules + tests; the decompose review-pairing helpers
  (0002/0003) are dormant — `_apply_fanout` does NOT call them; review is
  handled by the native built-in review-status path.

Excluded from the curated set (not HSCC-essential): the holographic-memory
plugin removal (0007) is dropped because upstream removed the plugin from core;
the Jun-3 autostash recovery commit was local cleanup, not a feature HSCC needs
to carry forward.

## sparkrun/ — applies onto spark-arena/sparkrun

**Empty — all sparkrun patches landed upstream.**

- `0001` (restart policy → `unless-stopped`) merged upstream as `9e4513f`.
- `0002` (OpenClaw 2026.5.19 compat) merged upstream as `37a7bdb`.

The patch directory exists but contains zero `.patch` files — it is kept in the
tree by its `sparkrun/.gitkeep` marker (git does not track empty directories,
and a directory git does not track is MISSING, which `apply_patches.py` fails
as an environment fault). `apply_patches.py` returns `ok: true` for empty sets
so bootstrap stays quiet (AUDIT t_e154cfd7 BD-1).

## Recipes (not patches)

Recipe edits stay as the `~/.sparkrun-local/recipes/local-fixed/` overlay (the
sanctioned no-edit-official pattern) — sparkrun reads local recipes by path, so
they need no upstream patching.

## Updating

```
# dry-run: check the patches still apply onto current upstream
hscc-bootstrap/apply_patches.py --check

# apply onto a target checkout
hscc-bootstrap/apply_patches.py --target ~/.hermes/hermes-agent --set hermes
hscc-bootstrap/apply_patches.py --target ~/sparkrun --set sparkrun
```

When a patch fails to apply (upstream moved the code), the script reports the
conflicting patch + file so it can be regenerated from the rebased branch.