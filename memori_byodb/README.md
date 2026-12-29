# memori_byodb

Bring-your-own-DB memory provider — the variant HSCC runs. Hermes selects it
via its `memory.provider` config; the plugin registers through the Hermes
plugin API — `register(ctx)` calls
`ctx.register_memory_provider(MemoriBYODBMProvider())`
(`memori_byodb/__init__.py:486`).

## What it is

- **Local SQLite store, no API key, no cloud** (module docstring
  `__init__.py:1-3`; `plugin.yaml` pip dep `sqlalchemy>=2.0.0`). The store
  defaults to `~/.hermes/memori_byodb.db` and is **shared across Hermes
  profiles**: one global `~/.hermes/memori_byodb.json` + one DB, with a
  fallback to that shared config for profile-scoped homes
  (`__init__.py::_load_config`).
- **Offline local-LLM augmentation** (`local_augmentation.py`): memory
  summarisation calls a local OpenAI-compatible endpoint instead of a cloud
  API — env `HSCC_MEMORI_AUGMENT_URL` (default: the local worker proxy
  `:4000`, not a single node's vLLM port) and `HSCC_MEMORI_AUGMENT_MODEL`
  (default: `worker-model`, the role alias every serving unit advertises).
- Captures completed turns on the `on_session_end` hook (`plugin.yaml`).
- Exposes the `memori_byodb_*` agent tools (`__init__.py::TOOL_SCHEMAS`):
  `memori_byodb_recall`, `memori_byodb_recall_summary`,
  `memori_byodb_feedback`, `memori_byodb_compaction`, and the curation
  family — `memori_byodb_list`, `memori_byodb_forget`, `memori_byodb_edit`,
  `memori_byodb_compact` (`curation.py`). The mutating curation tools are
  dry-run by default where meaningful and snapshot the DB to a verified
  timestamped `<db>.bak-<stamp>` sibling (sqlite3 online `backup()` API,
  gated on `PRAGMA integrity_check` of the backup) BEFORE any write.
  `memori_byodb_compact`'s pairwise scan is pure Python, bounded to
  `max_facts` facts per run WINDOW (default 2000) — no vector-index
  dependency. A larger store is swept in `after_id`-paginated windows
  (1057-F4): a run reports `has_more` + `next_cursor` instead of refusing.

## Configuration

`~/.hermes/memori_byodb.json` (written by `save_config`; camelCase on disk —
`_config.py::MemoriConfig.from_dict` accepts both cases):

| Key | Required | Meaning |
|---|---|---|
| `entityId` | yes | stable end-user / workspace identifier |
| `projectId` | no | recall/summary scope (else derived from the agent context) |
| `processId` | no | process/agent identifier |
| `dbPath` | no | SQLite file path (default `~/.hermes/memori_byodb.db`) |

Hermes env (e.g. the gateway launchd plist) selects the provider:
`memory.provider: memori_byodb` plus the `HSCC_MEMORI_AUGMENT_*` env vars.

Optional settings, read on every call:

| Setting | Default | What it does |
|---|---|---|
| `HSCC_MEMORI_PREFETCH_QUERY_WINDOW` | 2000 | Longest question sent to recall, in characters. A longer turn keeps its start and its end. 0 sends all of it. |
| `HSCC_MEMORI_PREFETCH_SANITIZE` | 1 | Removes the fixed text around a card, a routed message or a waker message before recall. 0 sends the turn as it is. |
| `HSCC_MEMORI_SYNC_WORKERS` | 2 | How many turns are saved to memory at the same time. |
| `HSCC_MEMORI_SYNC_QUEUE` | 32 | How many turns may wait to be saved. When it is full, a turn is not saved, and the log says so. |

The two `SYNC` settings also apply to the `memori_cloud` plugin.

Before a curation tool changes the database it keeps a snapshot beside it. The
newest 10 of these are kept; a snapshot you named yourself is never removed.

## Sibling

`memori_cloud/` is the Memori **Cloud** variant (API key + hosted service);
this package is the fully-local alternative. The cloud dir is deliberately not
named `memori`: that package name would shadow the installed `memori` SDK for
any process with the repo root or plugins dir on `sys.path` (t_2ab0eda1).
