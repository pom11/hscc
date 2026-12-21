# MT-3: why two orch turns got a byte-identical recall block (measured)

Card: t_7f3acbcb. Method: read-only. All recall ran against
`sqlite3 ".backup"` copies of the shared BYODB store; the live DB was never
written. Turn texts came from `hermes sessions export --format jsonl` of the
orch session (public-safe: ids abbreviated).

## STEP 1 result: the suspected query-path collapse does NOT hold

The card suspected a prefix, a fixed template, or truncation collapsing
distinct turns into one query. Direct replay refutes it:

- The two measured turns' **full persisted user messages** — the 06:5x
  gateway-leak report (1237 chars) and the 07:1x REPORTING-TRUTH operator
  request (2375 chars) — were fed through the exact plugin path
  (`MemoriBYODBMProvider.prefetch()` against a copy of the live store).
  They produce **distinct, topically correct blocks**.
- Hermes' query construction is a no-op on these turns:
  `agent/turn_context.py::_memory_turn_start_and_prefetch` passes
  `flatten_message_text(original_user_message)` verbatim;
  `memory_manager.prefetch_all` only strips skill scaffolding and redacts.
  No truncation, no caching across turns (`ext_prefetch_cache` is per-turn).

## What IS real, measured

**Law A — engine truncation at the query edge.** Two query pairs that are
identical up to char 2000 / 4150 and differ only in a distinct tail return
byte-identical top-5 *including rank_score digits* per pair. Query content
beyond ~2000 chars is invisible to the recall engine (likely the 512-token
model input limit). Long turns (4–6 KB kanban card injections) are queried
only by their first ~2000 chars — which for card turns is mostly template.

**Law B — template dominance.** Two queries sharing a ~200-char template
prefix and differing tails converge to the same top-3. Card-shaped turns of
one profile therefore drift toward the template's recall, not the ask's.

**Law C — dated-invisible cluster collision explains the incident.** The
rendered block is marker + five `- <content>` lines: **no date, no score**.
Two turns whose queries touch the same 5-entry fact cluster render
byte-identical blocks even though their queries and rank_scores differ.
At 06:5x/07:1x the gateway-leak and REPORTING-TRUTH facts did not yet exist
(they were extracted from those very turns); the only green/report-adjacent
content in the store was the fleet health-check family — written fresh every
~20 minutes as "health check HH:MM all green"-style facts, dozens of
near-duplicates, no recency penalty. Both turns' queries land on that
cluster → identical rendered block. Still visible today: a plain
`health check 04:23 all green` query returns five stale near-duplicates
(04:23, 10:23, 02:15, 02:23 + one PR row) with the 04:23 one top.

## Fix shipped with this diagnosis

1. **Date on every recalled entry** (`[YYYY-MM-DD HH:MM]` prefix from
   `date_created`): stale facts become visibly stale — a REPORTING-TRUTH
   alignment; a 04:23 "all green" now reads as a timestamp instead of
   silently tying with a fresh fact's block.
2. **Recency-weighted re-rank** (mild: `score * (1 + 0.25·e^(−age/3d))` over
   a 3×-candidate window): fresh facts beat stale ones at near-equal
   relevance; a far-more-relevant stale fact still wins. Knob
   `HSCC_MEMORI_PREFETCH_RECENCY=0` restores engine order.
3. **Query excerpt logged at INFO** on every prefetch (len + sha8 + head/
   tail excerpt): the incident was un-diagnosable after the fact because
   nothing recorded what reached `prefetch()`.
4. **Pinned:** distinct queries get distinct blocks through the plugin path
   (no collapse, verbatim query to the recall call), date rendering,
   recency re-rank both faces, candidate window, and the plugins-root
   sys.path hygiene pin (the deployed `~/.hermes/plugins/google` package
   shadows `google.protobuf` when that root is on `sys.path`).

Not done (deliberately): engine-side truncation (Laws A/B) lives in the
vendored Rust core — the plugin cannot fix it; the log line makes the
exposure measurable in the field.
