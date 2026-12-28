# Hermes plugin internals — what stops at v1.3.0 (HERMES FEATURES 02, STEP 1)

**Scope.** Every import of a Hermes *internal* module (`agent.*`,
`hermes_cli.*`) in the plugins this repo ships, verified against the Hermes
**v1.1.1** tag (the first release carrying the public `hermes_sdk`, Python API
`0.1.0-beta`). Internal import paths are scheduled to stop resolving at
**v1.3.0**; `hermes_sdk` is the only surface guaranteed to keep working.

**Method.** Static scan of the plugin trees (`install/hscc-plugins`,
`hscc-cluster`, `hscc-commands`, `sparkrun-hermes`, `memori_byodb`,
`kanban_seal.py`, `spawn_guard.py`) for imports outside our own packages,
then a live import probe of every hit — and every candidate `hermes_sdk`
replacement — executed against a clean v1.1.1 checkout in a throwaway venv
(Python 3.12, only Hermes' own third-party deps installed). Every row's
"v1.1.1" column is that probe's result, not a guess.

**Verdict vocabulary.**
* *stays* — no change needed; the import is not a Hermes-internal path, or no
  port is warranted.
* *replacement exists* — a `hermes_sdk` symbol verified importable at v1.1.1
  covers the use (semantics noted).
* *none exists* — the needed capability has no public surface at v1.1.1; the
  port needs a Hermes-side addition (or a deliberate pin) first.

---

## Table 1 — Hermes-internal imports, plugin by plugin

### hscc-cluster

| Site | Import | v1.1.1 | hermes_sdk v1.1.1 replacement | Action |
|---|---|---|---|---|
| `orch_message.py:268` | `from hermes_cli.profiles import current_profile_name` | resolves | `Services.profile` (str) / `Services.profiles` → `Profiles.active` — both importable | **replacement exists** |
| `workflow.py:605` | `from hermes_cli.profiles import get_active_profile_name` | resolves | same as above | **replacement exists** |
| `workflow.py:206,375` | `from hermes_cli import kanban_db as _kb` → `_kb.get_task`, `_kb.add_comment` | resolves | **none exists** — `hermes_sdk.hooks.kanban` emits events only (dispatch tick, task claimed/completed/blocked/updated, worker spawned/exited); there is no public kanban row read *or* comment-write service at v1.1.1 | port needs an upstream kanban service, or route through `hermes kanban` CLI via subprocess |
| `workflow.py:215,380` | `from hermes_cli import kanban_db_connect as _kbc` → `_kbc.connect` | resolves | **none exists** (same reason) | keep the two-step binding it already has — see probe finding 2 below |
| `hscc-cluster/__init__.py` (0021 carrier, NESTED 05) | `from hermes_cli.kanban_dispatch_gate import register_dispatch_gate` | resolves only with patch 0021 applied (our carrier) | **none exists** — a pre-dispatch veto hook is the upstream ask (Table 2's 0019 class of ask, narrowed to a registered callable) | stays a patch-pair (carrier + 0021); pin the module name, propose a pre-dispatch gate hook upstream — see proposed card 8 |
| `hscc-cluster/dispatch_gate.py` (0021 carrier) | `from hermes_cli import kanban_dispatch_gate` (patch-provided module; re-export guard) | resolves only with 0021 | **none exists** (same ask) | stays with the carrier above |

Both profiles imports already sit in `try/except ImportError` fallbacks, so
they degrade rather than crash — but a silent "no resolver" is still a lost
signal at v1.3.0. The kanban rows are the real risk: they are the plugin's
resume-note writer, and the failure mode is losing the resume comment.

**Probe finding 1.** All four internal sites still import cleanly at v1.1.1 —
nothing is broken *today*; this is purely the v1.3.0 pre-emption.

**Probe finding 2 (measured at v1.1.1).** The old compat shim
`from hermes_cli.kanban_db import connect` **already fails** at v1.1.1
(`ImportError: cannot import name 'connect'`; `connect` is no longer in
`hermes_cli.kanban_db.__dict__`). The live module is
`hermes_cli.kanban_db_connect` — exactly the fallback `workflow.py` prefers.
A Hermes runtime upgrade past v1.1.1 without the fallback would have silently
disabled the resume-note path; the current code shape is load-bearing and
must keep both branches until the SDK grows a kanban service.

### install/hscc-plugins/video_gen/openai_compat (the video plugin)

| Site | Import | v1.1.1 | hermes_sdk v1.1.1 replacement | Action |
|---|---|---|---|---|
| `__init__.py:38` | `from agent.video_gen_provider import` `VideoGenProvider`, `error_response`, `success_response`, `save_url_video`, `save_bytes_video`, `COMMON_ASPECT_RATIOS` | all six resolve | **partial** — `hermes_sdk.providers` exports `VideoGenProvider`, `save_url_video`, `video_error` (= video `error_response`), `video_result` (= `success_response`) — probe: importable. The bare `error_response` *is* importable but binds a **different function** (`agent.image_gen_provider.error_response`) — do not port video code to it. `save_bytes_video`, `COMMON_ASPECT_RATIOS` are **not** exported at v1.1.1 (probe: `NOATTR`) | port the four covered symbols to their public names (`video_error`/`video_result` carry the video semantics); request only `save_bytes_video` + `COMMON_ASPECT_RATIOS` as upstream exports |
| `__init__.py:46` | `from agent.secret_scope import get_secret_str` | resolves | `SecretsReader.get` / `SecretsService` — importable — **but semantics differ**: the SDK only exposes secrets *declared* by the plugin (`requires_env`/`optional_env` in `plugin.yaml`) of the active profile | **replacement exists** once the plugin declares its env names |
| `__init__.py:88,154` | `from hermes_cli.config import load_config_readonly` | resolves | `SettingsService.get` — importable — scoped to the plugin's own settings section instead of the whole config tree | **replacement exists** via a `config_schema`-declared settings block (the plugin reads only its own `video_gen.openai_compat` section anyway) |
| `__init__.py:256` | `from agent.process_bootstrap import build_keepalive_http_client` | resolves | **partial, different model** — `HttpService.request` (importable) sends requests *for* the plugin under the profile network policy, but there is no public factory that hands back a keep-alive client to give to the OpenAI SDK | either adopt `HttpService` end-to-end (bigger rewrite of the call path) or pin the internal with the existing best-effort try/except — it already degrades to a plain SDK client |

**Probe finding 3 (measured at v1.1.1, review round 1).** The SDK's public
names are *not* a mirror of the internal ones — `hermes_sdk/providers.py`
lazy-forwards through a private `_exports()` table, so a symbol can be public
under a different name and an importable name can forward elsewhere. Rerun
output at v1.1.1 (alias probes added after the review):

```
sdk      OK       hermes_sdk.providers.VideoGenProvider
sdk      OK       hermes_sdk.providers.error_response     # -> agent.image_gen_provider (NOT video semantics)
sdk      OK       hermes_sdk.providers.save_url_video
sdk      NOATTR   hermes_sdk.providers.COMMON_ASPECT_RATIOS
sdk      NOATTR   hermes_sdk.providers.save_bytes_video
sdk      NOATTR   hermes_sdk.providers.success_response   # public name is video_result
sdk      OK       hermes_sdk.providers.video_error        # -> agent.video_gen_provider.error_response
sdk      OK       hermes_sdk.providers.video_result       # -> agent.video_gen_provider.success_response
```

### hscc-commands, sparkrun-hermes, memori_byodb, kanban_seal.py, spawn_guard.py

| Plugin | Hermes-internal imports | Action |
|---|---|---|
| `hscc-commands` (`cmdlib.py`) | **none** — drives the Hermes CLI through subprocess only | stays |
| `sparkrun-hermes` (`execlib.py`) | **none** — subprocess only | stays |
| `memori_byodb` (`_client.py`, `_config.py`, …) | **none** — its own SQLAlchemy/memori stack; comments name hermes internals but nothing imports them | stays |
| `kanban_seal.py` | **none** — but it *mirrors* Hermes' internal board-path resolution rules (file-header comments cite `hermes_cli.kanban_db` internals) rather than importing them | stays; pin the mirror — see proposed card 6 |
| `spawn_guard.py` | **none** | stays |

Note: the plugins reach shared fleet logic through our own `hscc_daemon`
package (`daemon_path.py` sibling loader), which has its own Hermes-internal
port lane outside this card's scope.

---

## Table 2 — which of our Hermes patches could become a plugin

All 14 patches under `patches/hermes/` are kanban-dispatcher internals. The
v1.1.1 plugin API (hooks are **observational** — they receive events; no hook
can veto or transform dispatcher state, and there is no public board
read/write service) settles each one:

| Patch | Changes dispatcher state? | Could be a v1.1.1 plugin? |
|---|---|---|
| 0001 unknown-create-assignee → default | yes (task write) | no |
| 0002 pure-review pairing transform | yes (task write) | no |
| 0003 auto_review config-policy reader | yes (dispatch decision) | **partly** — a plugin could *react* to `kanban.task.completed`/`blocked` hooks and request review via the CLI; a pre-decision policy gate needs an upstream hook |
| 0010 caps-resolve-live test patch | test-only | n/a — stays a test patch |
| 0011 reset `started_at` on reclaim | yes (task write) | no |
| 0012 configurable out-of-tree worktree root | yes (dispatch config) | no — needs a public config surface first |
| 0013 active-PR guard resolves merged PR | yes (completion gate) | no |
| 0014 worker-startup-fatal named reason | yes (books write) | no |
| 0015 workspace fallback → owning repo | yes (workspace resolution) | no |
| 0016 bind active-PR completion to the card | yes (completion gate) | no |
| 0017 worker killed in gateway restart → requeue | yes (requeue decision) | **partly** — `kanban.worker.exited` + `gateway` hooks could *observe and re-drive* via CLI; the native requeue stays a patch |
| 0018 dispatch caps fallback to root home | yes (caps resolution) | no |
| 0019 refuse new worker starts under disk floor | yes (pre-spawn veto) | **partly** — needs a pre-spawn veto hook upstream (today `kanban.worker.spawned` fires only *after*); a plugin could otherwise poll + block cards via CLI |
| 0020 decomposer skips block-loop triage cards | yes (decomposer) | no |

**Reading.** 11 of 14 must stay patches at this API version. 0003, 0017, 0019
are the plugin-conversion candidates *if* Hermes adds, respectively, a
pre-dispatch policy hook, a worker-exit requeue hand-off, and a pre-spawn
veto hook — the smallest upstream asks that would retire them.

---

## Proposed cards (one per plugin)

1. **hscc-cluster — port the two profiles resolvers to `hermes_sdk`.**
   Replace `hermes_cli.profiles.current_profile_name` /
   `get_active_profile_name` with the SDK's `Services.profile` /
   `Services.profiles.active` (verified importable at v1.1.1), keeping the
   internal path as a fallback for runtimes older than v1.1.1.
2. **hscc-cluster — pin the kanban row access, file the upstream ask.**
   No public kanban service exists at v1.1.1 (hooks emit, never read/write).
   Pin `hermes_cli.kanban_db` (get_task/add_comment) + `kanban_db_connect`
   with a version floor, keep the two-step `connect` binding (the old shim is
   *already gone* at v1.1.1 — probe finding 2), and propose an upstream
   plugin-facing kanban service (read task, add comment) as the smallest
   addition that retires both rows of Table 1.
3. **video_gen/openai_compat — move to `hermes_sdk.providers` + declared
   settings/secrets.** Adopt the four public names now — `VideoGenProvider`,
   `save_url_video`, `video_error`, `video_result` (the bare SDK
   `error_response` is the *image*-gen function — never route video code to
   it); file the upstream export ask for only the two genuinely missing
   symbols, `save_bytes_video` and `COMMON_ASPECT_RATIOS`; declare
   `requires_env` + a `config_schema` so `SecretsService`/`SettingsService`
   replace `get_secret_str` and `load_config_readonly`; decide
   HttpService-vs-pin for the keep-alive client as an explicit follow-up.
4. **hscc-commands — confirm the subprocess-only posture, keep it.**
   Zero internal imports today; the CLI seam is the SDK-agnostic path. Card:
   add the import-scan pin (card 7's test) coverage note; change nothing.
5. **sparkrun-hermes — same as card 4.** Subprocess-only, stays.
6. **kanban_seal + spawn_guard — pin the mirrored resolvers.**
   The files mirror Hermes' internal path-resolution rules by comment/
   constant. A v1.3.0 upgrade that changes board-path layout would silently
   break the mirror. Card: a probe against the v1.1.1 tree that asserts the
   mirrored rules still match, re-runnable at each Hermes pin bump.
7. **(cross-cutting, requested by this card's DELIVER)** the guard test
   below ships with this doc — no separate card needed.

## Guard test

`hscc_daemon/tests/test_plugin_internals_register.py` — walks the same seven
plugin paths and asserts the exact set of Hermes-internal imports equals the
register pinned in this doc. A new internal import reddens CI with the
plugin name and site; a vanished one says so too, so the table cannot drift.

8. **0021 carrier — the pre-dispatch gate hook, filed as the upstream ask.**
   `hscc-cluster/__init__.py` + `dispatch_gate.py` import
   `hermes_cli.kanban_dispatch_gate` — a module that exists ONLY with our
   patch 0021. It is the narrowest pre-dispatch veto surface we know
   (register one callable, answer a hold reason or None). The v1.3.0-proof
   endgame is a Hermes-side hook of exactly this shape; until then the two
   carrier imports are pinned to the patch pair, never to be treated as
   portable.
