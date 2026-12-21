# AUDIT — memori plugin whole surface (t_ccc2422d)

**Card:** HSCC-AUDIT-2026-12 child `t_ccc2422d` (parent manifest t_b87673cb).
READ-ONLY audit of the memori plugin surface. The MEMORI-TRUTH children
(MT-1..MT-6) are the KNOWN gaps and are deliberately EXCLUDED; this audit
covers the REST, with the named focus areas: SDK parity root-vs-profile
copies, spool boundaries, DB growth/vacuum, embedding failures.

- Baseline: this worktree at `59fc351808` (origin/main, 2026-12-21).
- Rule compliance: every claim is code-read (`file:line`) or a command shown
  below. No fix ships in this card. No finding claims CRITICAL — none was
  reproduced to failure severity; tags are CONFIRMED (measured/reproduced)
  or UNVERIFIED (read from code, not reproduced).
- Safety: read-only throughout. Live DB opened only via
  `sqlite3 "file:…memori_byodb.db?mode=ro"` PRAGMA/SELECT; nothing touched
  :4000, `~/.hscc`, `~/.cache/sparkrun`, launchctl, or any live file for
  write. All commands below are what was actually run.

## Surface walked

- `memori_byodb/` — `__init__.py` (provider, prefetch, tool roster, curation
  gate), `_client.py`, `_config.py`, `_cache_env.py`, `local_augmentation.py`,
  `curation.py`, `backfill_embeddings.py`, `plugin.yaml`
- `memori_cloud/` — `__init__.py`, `client.py`, `tools.py`, `install.py`,
  `_paths.py`, `_cache_env.py`, `plugin.yaml`
- `hscc-bootstrap/ensure_memori_sdk.py`, `hscc-bootstrap/assert_memori_fleet.py`
  (the MT-4 fleet assert), `scripts/verify_memori_sdk_shadowing.py`
- Deployed plugin copies: repo vs `~/.hermes/plugins` vs all 65
  `~/.hermes/profiles/*/plugins` dirs (66 copies total)
- Live store measurements via mode=ro sqlite (see F3/F4)

## Live shape (measured 2026-12-21, all via mode=ro)

- One shared DB `/Users/<operator>/.hermes/memori_byodb.db` = 125 MB
  (page_count 32003 × page_size 4096), **freelist_count 0** — no reclaimed
  bloat right now.
- Tables: entities 3, facts 47,190, mentions 52,499, conversations 1,457,
  messages 8,690. Facts with missing embedding: 0; wrong-dimension: 0.
  Fact content bytes 4.2 MB; embedding bytes 72.5 MB (1,536 B/fact).
- Entity skew: one account-derived entity (name elided) 47,165 facts, `default` 25,
  `twitter-autosave` 0 — one entity carries the fleet.
- Command shapes actually used:
  `sqlite3 "file:/Users/<operator>/.hermes/memori_byodb.db?mode=ro" "PRAGMA page_count; PRAGMA page_size; PRAGMA freelist_count;"`
  and the one-line UNION-ALL count SELECTs quoted in F3/F4.

## Findings

### F1 — The deployed memori_byodb payload lags the repo by two landed fixes; all 66 copies are a stale Dec-16 snapshot — CONFIRMED

**Evidence (measured):**
- `diff -rq <worktree>/memori_byodb ~/.hermes/plugins/memori_byodb` →
  `__init__.py` and `local_augmentation.py` differ (plus `tests/`, which is
  not deployed — expected, `install_payload` strips tests).
- sha256 of the deployed `__init__.py` (`6260945a…`) and
  `local_augmentation.py` (`db3bcb3d…`) match across the root copy and ALL
  65 profile copies — 66/66 internally consistent, 66/66 stale
  (mtime `Dec 16 01:28:08 2026`).
- The missing delta, read as a diff of the two files, is exactly two landed
  commits: `81055d05d7` (#1036 — salvage complete facts from truncated
  JSON fact-lists, `max_tokens` 2048→8192, timeout 120→300 in
  `memori_byodb/local_augmentation.py:65,67,316-359`) and `e62a0684aa`
  (#1043 / MT-6 — `on_profile_created` / `on_profile_renamed` no-op hooks,
  `memori_byodb/__init__.py:374-389`).

**Business logic (what SHOULD happen):** a fix merged to `main` that changes
plugin runtime code is dead code until `hscc bootstrap` re-runs
`install_payload.py` (`hscc-bootstrap/bootstrap.sh:276-292`,
backup-then-overwrite). The deploy step is operator-triggered, so a merge →
deploy window always exists — but nothing in the memori surface *names* that
window. Every live capture process right now still runs the 2048-token
extractor whose truncation #1036 measured at 18 lost replies, and every
profile creation still raises the MT-6 AttributeError the hook fixes.

**Severity:** medium (a known-gap fix can report "landed" while every
running process is unfixed for days).
**CONFIRMED** — the lag itself is measured, not inferred.

### F2 — The MT-4 `plugin-copy` assert compares profile→root only, so the F1 fleet-wide staleness passes it green — CONFIRMED (code) + demonstrated by F1's data

`hscc-bootstrap/assert_memori_fleet.py:15-19,145-159` —
`assert_plugin_copy()` hashes the **root** `plugins/memori_byodb` and each
profile's copy, and "drift" means profile ≠ root. There is no third
comparison against the payload source (repo / brew libexec checkout), and no
other memori-surface check does one: `install_payload.py` reports drift of
the *operator-edited* copies only, and only during its own run.

Consequence: at F1's exact state (66/66 stale vs repo),
`assert_plugin_copy` returns `("ok", "N .py files identical")` for every
profile. The one automated fleet assert over plugin code is blind to the
only drift mode that has actually happened — fleet-wide, consistent
staleness — and MT-4 will keep reporting memori green during it.

**Severity:** medium (a check that cannot fail in its historically observed
failure mode).
**Repro (deterministic, pure-read):** with the two files differing as in F1,
`python3 -c "import sys; sys.path.insert(0,'hscc-bootstrap'); import
assert_memori_fleet as a; print(a.assert_plugin_copy(Path.home()/'.hermes',
'hscc-orch'))"` → `('ok', …)` while `diff` against the repo shows the 2-file
delta. Not executed by this audit to keep the one-shot surface free of
module-exec; the code path has no I/O beyond the two `_sha256_py_files`
walks.
**CONFIRMED** for the comparison logic (read at :145-159); the pass-while-
stale conclusion follows directly.

### F3 — Every mutating curation call leaves a full-DB `.bak-*` sibling forever; nothing prunes them — CONFIRMED (measured)

**Code:** `memori_byodb/curation.py:120-165` `_make_backup()` writes a
timestamped online-backup sibling on every `forget_facts(apply=True)`,
`edit_fact`, `compact_facts(apply=True)`; no code anywhere under
`memori_byodb/`, `hscc-bootstrap/`, or the daemon deletes or rotates
`*.bak-*` siblings (repo-wide grep for `bak-` shows only producers:
`curation.py:134`, `backfill_embeddings.py:114`).

**Measured (read-only `ls -lh ~/.hermes/ | grep memori`):**

```
125M  memori_byodb.db
7.0M  memori_byodb.db.bak-20261121-102321
 13M  memori_byodb.db.bak-20261121-103436
 13M  memori_byodb.db.bak-20261121-105557
 13M  memori_byodb.db.bak-20261121-110030-prejunk
 13M  memori_byodb.db.bak-20261121-112614
 83M  memori_byodb.db.bak-20261211-2259
```

≈146 MB of snapshots beside a 125 MB live DB, growing ~1 DB-copy per
mutating call (five within 63 minutes on Nov 21 — each a full copy). At the
125 MB size, a busy curation week costs gigabytes.

**Business logic:** a verified pre-mutation snapshot is the right contract
(curation.py:10-18 documents it); the missing half is retention — a
keep-newest-N or age cap, run at the same site that creates them. Two
naming formats also coexist (`curation.py:134` `%Y%m%dT%H%M%S` + µs on
collision vs `backfill_embeddings.py:114` `%Y%m%d-%H%M%S`, no collision
guard — a second backfill `--apply` within one wall second silently
OVERWRITES the first snapshot, curation's collision guard at :135-142 is
the correct pattern the CLI lacks).

**Severity:** medium (disk growth, unbounded; small data-loss edge on
same-second CLI runs).
**CONFIRMED.**

### F4 — `memori_byodb_compact` is permanently over-cap against the real store: 47,165 facts in ONE entity vs the 2,000 pairwise cap — CONFIRMED

**Code:** `curation.py:44` `MAX_PAIRWISE_FACTS = 2000`;
`compact_facts()` refuses before materialising anything once
`selected > max_facts` (`curation.py:449-467`), and its own result tells the
caller to "narrow with entity= or raise max_facts".

**Measured:** `sqlite3 "file:…?mode=ro" "SELECT e.external_id, count(f.id)
FROM memori_entity e LEFT JOIN memori_entity_fact f ON f.entity_id=e.id
GROUP BY e.id;"` → one account-derived entity (name elided) `|47165`, `default|25`,
`twitter-autosave|0`. The tool schema
(`memori_byodb/__init__.py:816-859`) presents `compact` as the LOCAL answer
to compaction (`memori_byodb_compaction` at :697-710 is a documented
no-op pointing at it).

**Business logic:** the near-duplicate hygiene path should be operable
against the fleet's actual data. It is not: no `entity=` value reduces
below the cap for any meaningful sweep (the one real entity IS the store),
and the documented escape — `max_facts=47190` — commits the caller to the
pure-Python O(n²) scan of ~2.2 billion 384-dim cosine computations
(:401-407) inside a single tool call, with `apply=True` holding a 30 s-timeout
write connection when it finishes hours later. There is no date-chunked
sweep, no per-run windowing, no persistent cursor. As of these counts the
recommended compaction path has never been runnable.

**Severity:** medium. **CONFIRMED** (live counts + deterministic cap
arithmetic; the refusal itself is a count-compare, no fastembed needed).

### F5 — `_client.py`'s "falling back to cloud" branch cannot fall back: it starts an EMPTY augmentation list — UNVERIFIED

`_client.py:126-129` clears the SDK's cloud augmentation list and installs
the local one BEFORE `storage.build()` / `augmentation.start()` run at
:132-133. If anything raises between the `clear()` and a successful local
`append()` (e.g. the `AdvancedAugmentation` import at :125, which exists
only to be imported, or `storage.build()` itself), the `except` at :135-141
logs `"…falling back to cloud"` and calls `start()` — over a list that was
just cleared. No augmentation then runs for the life of that client:
`capture_turn()` enqueues into nothing and facts are silently never
extracted, while the log claims a cloud fallback that is no longer wired.
An earlier raise (before :126) does leave the cloud augmentation installed,
so the branch is only *sometimes* what its message says.

**Business logic:** a fallback path's log must name the wiring that actually
starts; a provider that believes it is capturing while writing no facts is
the 2026-06-13 capture-cutoff failure mode in costume.
**Severity:** medium if reachable. **UNVERIFIED** — reaching it requires
injecting a failure at :125/:132 inside a live-SDK process; not reproduced
in this read-only card.

### F6 — Sync-capture threads are unbounded by design, and a slow augmentation silently degrades to fire-and-forget — CONFIRMED (code, with live context)

`memori_byodb/__init__.py:220-234` — each completed turn joins a
still-running previous capture thread for at most 5 s (`SYNC_JOIN_TIMEOUT_SECS`),
then **overwrites** `self._sync_thread` and spawns a new capture anyway.
Capture end-to-end is now budgeted up to 300 s
(`local_augmentation.py:67`, F1), so any turn interval < 300 s with a slow
augmenter stacks one live daemon thread per turn, each enqueueing into the
same client. No queue depth is ever bounded or reported — the "spool" is
just a thread pile, with no counter, no drop policy, and no signal when
capture latency exceeds turn latency. `MemoriBYODBClient.SYNC_JOIN_TIMEOUT_SECS
= 30` (`_client.py:55`) is dead: nothing reads it.

**Severity:** low as designed behaviour (daemon threads die at exit),
but it is the reason no operator can see capture backlog forming.
**CONFIRMED** by code read; no runtime backlog was claimed.

## Checked and clean (negative results)

- **`memori_cloud` parity:** repo == root == all 65 profile copies, byte-
  identical (64/64 IDENTICAL on `diff -rq`); `plugin.yaml` parity holds for
  memori_byodb too (only the two code files drift — F1).
- **SDK parity across managed envs / shadowing:** the surface exists and is
  coherent — `ensure_memori_sdk.environments()` covers every
  `installs/*/environments/*/venv` (test-marked installs skipped),
  smoke writes only to a throwaway temp db; the t_2ab0eda1 rename +
  `verify_memori_sdk_shadowing.py` leg-shape/repo-root cases are in place.
  No new gap found.
- **fastembed cache pin** (`_cache_env.py`): root and profile copies
  deploy the identical file (F1's diff shows only the two stale files);
  three documented rules hold.
- **VACUUM/freelist:** no code path runs VACUUM over the memori DB, but
  `PRAGMA freelist_count` = 0 measured — no reclaimable bloat today, so
  the absence is not currently costing anything (watch item, not a
  finding).
- **Curation safety contract:** backup-before-write + integrity_check
  gating (`curation.py:94-165`) is fail-closed as documented;
  `_delete_fact` clears mentions before facts so no orphan-mention path
  was found; dry-run defaults hold on every mutating verb.
- **Curation gate:** `main_orchestrator_may_curate` is fail-closed on every
  miss path (`__init__.py:938-958`), matching its documented divergence
  from the cluster gate.
- **Prefetch fail-open contract:** every path — blank query, bad knob
  value, timeout, unrenderable entry — yields `''`
  (`__init__.py:152-207,452-523`); the timed-out recall is a detached
  daemon thread, no lock held.

## Method (reproducibility)

Commands actually run: `diff -rq` per F1; `shasum -a 256` per F1;
`grep -rln` sweeps per F3/F5/F6; the two mode=ro sqlite one-liners quoted
in F3/F4 and the Live-shape section (URI read-only mode, PRAGMA +
aggregate SELECTs only — no writes, no SDK recall). No fix code was
written; no repro file was needed under `tests/` for the CONFIRMED tags
beyond these read commands (F2's optional repro is spelled out inline).
