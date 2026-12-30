---
kind: Changed
task: t_6ef54e2b

- **`scripts/release_check.py` row 6 could read a HEALTHY doctor row as a
  clear stop.** One of its `RUNTIME_PIN_STOP_PATTERNS` was the loose
  `"carrier patch"`, and the GREEN runtime-pin detail —
  `carries all N carrier patch(es) above <tag>` — contains exactly that.
  A bootstrap log with a healthy pin row therefore handed row 6 a
  "stop line" no stop produced: the coupling blindness t_782a7562 fixed
  in one direction, still live in the other. The carrier patterns are now
  the two RED phrases verbatim — `carrier patch(es) missing` and
  `are not carrier patches` — and the tuple carries five entries for the
  product's five red faces, the unreadable manifest included.
- The coupling is now pinned by a test, not by reading:
  `scripts/tests/test_runtime_pin_stop_coupling_t_6ef54e2b.py` calls
  `check_runtime_pin` over real throwaway git checkouts and asserts every
  red detail matches a stop pattern, NO green detail matches one, and no
  pattern is dead — the green face went red on the first run, which is
  the bug above.
