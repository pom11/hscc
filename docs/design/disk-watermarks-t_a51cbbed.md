# Disk watermarks — daemon WARN + dispatcher refuse (t_a51cbbed)

## Incident

The data volume hit 178 MiB free at worst. ~7 workers died mid-run and the
mandatory replay gate could not run — nothing on any surface said WHY. The
failure surfaced as puzzle-shaped worker deaths (SQLite write failures,
worktree checkouts dying, ENOSPC inside tool subprocesses) with no named
condition anywhere.

## Two clauses, two enforcement points, one measurement

| watermark | value | who enforces | what it does |
|---|---|---|---|
| WARN | 15 GB free | hscc daemon, `disk` stream | named WARN condition, once per episode, recovers cleanly; stamp carries the measured free bytes |
| REFUSE | 5 GB free | hermes kanban dispatcher (carrier 0019) | refuses to START new cards — named refusal, cards stay `ready`, nothing half-started |

A doomed spawn costs an attempt (the failure_limit budget burns, the card
accumulates a doomed run); a refused start costs nothing. That asymmetry is
why the REFUSE gate lives in the dispatcher's spawn gate itself, next to the
memory-pressure guard (`_memory_pressure_level`, critical -> spawn nothing,
"deferred, not dropped"), and not in a watcher that reacts after the spawn.

## Measurement — read-only, statvfs, fail-visible

`os.statvfs(path)` → `f_bavail * f_frsize` (bytes actually available to
non-privileged writers — not `f_bfree`). Default path is the HOME volume:
worker homes, `~/.hermes` kanban DBs, worktrees and scratch all live there.
NO delete, NO cleanup, NO reclamation anywhere in either lane — this entire
feature is a measurement and two thresholds.

A failed read is `watermark="unknown"`, never `"ok"` — "could not read it"
must not read as "fine" (same rule as hermes' `gateway/disk_status.py`).

## hscc lane: `hscc_daemon/disk_pressure.py`

- `WARN_FREE_BYTES = 15 * 1024**3`, `REFUSE_FREE_BYTES = 5 * 1024**3` — the
  named constants, one home, imported by the status surface and pinned by the
  carrier-gate test (below).
- Stream `disk` at 60 s (the dispatch-critical class: dgx/gateway/proxy),
  registered in `PERIODIC_INTERVALS` + `CHECKS` like every other stream;
  verify's per-stream staleness rule then covers it automatically.
- Tick ladder: `refuse` (< REFUSE) → `warn` (< WARN) → `ok`; stamp always
  carries `free_bytes` (measured), both thresholds, the probe path, and
  `watermark_since` for the episode.
- Episode latch: the WARN log line fires on the edge INTO a low state (and on
  escalation warn→refuse), once; the edge OUT (recover) logs a clean recovery
  and re-arms the latch. Steady-state low ticks only stamp, they never log.
- `hscc status`: `disk` joins `_STATUS_STREAMS`; its row detail always prints
  the current free GB plus BOTH watermarks (visible even when green, so the
  operator sees the trip points before they bite).

## hermes lane: carrier 0019

In `hermes_cli/kanban_db_dispatch.py`'s spawn gate, after the memory guard:

```python
DISK_REFUSE_FREE_BYTES = 5 * 1024 ** 3   # mirrors hscc REFUSE_FREE_BYTES

def _disk_free_bytes(path=None) -> Optional[int]:
    # os.statvfs on the hermes-home volume; None when unreadable
```

`None` fails OPEN (a broken probe must never brick dispatch); a real reading
under `DISK_REFUSE_FREE_BYTES` returns `(False, None)` from the gate BEFORE
any claim/lock/spawn — cards stay `ready`, `DispatchResult` carries the named
refusal, and the log line names the measured bytes. Stubbed capacity source:
the gate reads free bytes through the module-level indirection, exactly like
`_system_memory_sample` — hermes' own conftest patches these seams.

The two 5 GB constants live one per repo (no cross-repo import at dispatch
time); the hscc-bootstrap gate test pins `hscc REFUSE_FREE_BYTES == 0019's
DISK_REFUSE_FREE_BYTES` so they cannot drift silently.

## Proofs (DoD)

1. Red-first tests for the ladder, the latch (once per episode), the clean
   recovery, unknown-never-ok, and the status rendering — stubbed
   `free_bytes_fn`.
2. hermes: seeded ready card + stubbed 4 GB → `dispatch_once` spawns nothing,
   the card stays `ready`, `claim_lock` NULL, nothing half-started; 6 GB stub
   → spawns. Red before the patch, green after.
3. 0019 applies CLEAN to pristine v1.0.8; 0001..0019 replay green; with
   sibling 0017/0018 branches applied on top, tree-convergence both orders.
4. `hscc status` shows the `disk` row with both watermarks at any reading.
