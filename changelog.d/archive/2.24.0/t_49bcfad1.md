kind: Fixed
task: t_49bcfad1

- **`memori_byodb_compact` could never run against the real store
  (1057-F4).** The 2000-fact pairwise cap was enforced as a
  whole-store veto, but the fleet's single real entity holds 47k+
  facts, so every meaningful sweep was permanently "over cap" and
  refused. Ruling: **bounded windows per run** — `max_facts` now
  bounds ONE window, not the store. `compact_facts` takes an
  `after_id` cursor, processes the first `max_facts` facts past it in
  id order, and reports `scanned`/`has_more`/`next_cursor`; the
  `memori_byodb_compact` tool schema gains `after_id` so callers
  page a full sweep in bounded calls. Windowed passes do NOT compare
  pairs across a window boundary — a named, test-pinned limit.
  Synthetic fixtures only; the live store is never opened by a test.
---
kind: Verified
task: t_49bcfad1

- Red-first: 5 window-law cases (rewritten over-cap refusal + fresh
  paging/apply/boundary/glue pins) failed at the pre-fix tree, then
  `memori_byodb` leg: 108 passed.
---
