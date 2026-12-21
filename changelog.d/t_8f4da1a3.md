kind: Fixed
task: t_8f4da1a3

- **Every profile creation/rename logged
  `AttributeError: 'MemoriBYODBMProvider' object has no attribute
  'on_profile_created'` in the gateway error log.** hermes fires the
  memory-provider lifecycle hooks positionally on a freshly loaded,
  uninitialized provider (`hermes_cli/profiles.py:1422` create,
  `:2280` rename, both via `notify_memory_provider`), and
  `MemoriBYODBMProvider` is duck-typed — it does not subclass
  `agent.memory_provider.MemoryProvider`, so the no-op stubs the base
  class would supply were simply absent. The exception was swallowed by
  `notify_memory_provider`'s best-effort except, so no create/rename
  ever broke; it just poisoned `gateway.error.log` once per event and
  silently opted the provider out of the lifecycle surface. The
  provider is fleet-shared by design (one global `memori_byodb.json`,
  one DB, the profile-home fallback in `_load_config` doing the
  routing; nothing keyed per profile/peer/host), so the correct hook
  body IS a no-op — both hooks now exist as explicit no-ops carrying
  that WHY, pinned by `tests/test_profile_lifecycle_hooks.py` at the
  call sites' exact shapes.
---
kind: Verified
order: 1
task: t_8f4da1a3

- Red-before-green executed for
  `memori_byodb/tests/test_profile_lifecycle_hooks.py`: with only the
  `__init__.py` fix stashed, 3 of 4 tests fail (both hook-call tests on
  the exact production `AttributeError`, the signature test on the
  missing attribute); with the fix, the full memori_byodb leg passes
  (`HSCC_TEST_LEGS=memori_byodb bash scripts/run_tests.sh` → ALL GREEN,
  75 passed). Tests are hermetic (no config, no DB, no SDK, live DB
  untouched — read-only rule held trivially since no recall is
  performed) and pin sys.path hygiene: `~/.hermes/plugins` is asserted
  absent from `sys.path` and the provider is asserted resolved from the
  repo copy, because the plugins root's `google/` sibling is a REGULAR
  package that shadows the `google` namespace (and with it
  `google.protobuf`) whenever that dir lands on the path.
