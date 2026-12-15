kind: Fixed
task: t_e9ad0ee4

- **The daily 08:00 `hscc-dep-watcher` lane was dead: the cron shim
  runpy's `scripts/dep_pr_watcher.py` with no repo root on
  `sys.path`.** The shim (`~/.hermes/scripts/hscc-dep-watcher.py`)
  mirrors `python <script>` — `sys.path.insert(0, dirname(TARGET))` —
  so under the gateway interpreter only the scripts dir is visible;
  `ensure_cards`' deliberate, non-optional `from hscc_daemon import
  board_pin` guard (the one that stops cards being written to a board
  other than the named one) raised `ModuleNotFoundError: No module
  named 'hscc_daemon'` 3 consecutive passes (root-home job
  1787cffc117a). The script now self-locates its package root
  (`__file__`'s parent-of-parent, inserted before any use, only when
  it actually contains `hscc_daemon/` — the same guard-then-insert
  idiom as the `_HERMES` block above it), so the import works however
  the script is launched: cron shim, launchd, or bare python3.
---
kind: Verified
order: 1
task: t_e9ad0ee4

- Red-before-green executed for
  `scripts/tests/test_dep_pr_watcher.py::test_cron_context_script_imports_hscc_daemon`:
  with only the fix stashed the guard fails on the exact production
  error (`ModuleNotFoundError: No module named 'hscc_daemon'`), with
  it in place it passes. The guard replays the cron execution
  context — `sys.executable`, `cwd=/`, worker pin/fence env vars and
  `PYTHONPATH` scrubbed, a runner mirroring the shim's
  `sys.path.insert(0, dirname(TARGET))` + `runpy.run_path` — and
  calls `ensure_cards([], _kb=<fake kanban_db>)`, the crash line
  itself, with no gh calls and no card writes. Non-vacuity is pinned
  inside the probe: `hscc_daemon` must be unresolvable BEFORE the
  script's own insert, or the guard prints GUARD-VACUOUS and fails.
