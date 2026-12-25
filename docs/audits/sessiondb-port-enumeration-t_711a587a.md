# SessionDB port enumeration (t_711a587a)

Measured 2026-12-25 on the reference runtime `~/.hermes/hermes-agent` @
`929eeefd902` (v1.0.8 + carrier). The card's DeprecationWarning face
("removed in v1.3.0; use `persistence_assembly.open_persistence(profile_scope())`,
or `open_persistence_reader(...)` for read_only") is `hermes_state._REPLACEMENTS["SessionDB"]`;
that checkout still prints its own `_REMOVAL_RELEASE` (`v0.27.0` — the module
docstring has named that release all along). Either way the whole module is
removal-scheduled and NOTHING in this repo may keep a real `hermes_state`
import past this lane.

Per the port-audit law: the unit is the VERB, not the import. Measured map
(`hermes_state.py` forwarders → public repositories, 2026-12-25):

| old shim verb | public target |
| --- | --- |
| (open, write) | `persistence_assembly.open_persistence(profile_scope(home=<profile dir>))` — process-shared, `.close()` |
| (open, read) | `persistence_assembly.open_persistence_reader(state.db path / home / profile)` — a `@contextmanager`; enter it, never return it raw |
| `create_session(id, source, **kw)` | `store.sessions.create(NewSession(session_id=…, source=…, model=…, profile_name=…))` |
| `set_session_title(id, title)` | `store.sessions.set_title(id, title)` |
| `resolve_session_by_title(t)` | `store.sessions.resolve_by_title(t)` |
| `get_session(id)` | `store.sessions.get(id)` → `.as_session_row()` |
| `append_message(id, role, **kw)` | `store.messages.append(id, NewMessage.from_live(msg))` — every `_MESSAGE_KEYS` key of `db_seed.py` is a `from_live` key |
| `get_messages(id)` | `store.messages.read_transcript(id, TranscriptRead(view=…))` → `.as_wire_row()` |
| `message_count(id)` | `store.messages.display_count(id)` (store-wide: `count_all()`) |

## Production modules — ZERO real imports remain (measured)

`grep -rn "from hermes_state import|import hermes_state" hscc-*` over
non-test `.py` returns NO hits; every production mention of
`hermes_state`/`SessionDB` is a docstring naming what was retired. The session
door is already the public one:

- `hscc-project/flightdeck/core/project_lifecycle.py` — `SessionDBHandle`
  (in-process, `persistence_assembly` doors) + `RemoteSessionHandle`
  (remote-ops duck type). This is the sanctioned door; do NOT add verbs to it
  just to serve a test.
- `hscc-api/state_store.py` — `ApiSessionStore(SessionDBHandle)`.
- `hscc_daemon/kanban_live.py`, `board_pin.py`, `cards_live.py`,
  `autodown.py` — kanban reads use direct read-only sqlite connections
  specifically because they must NOT import `hermes_state` (brew-venv
  `ModuleNotFoundError`, t_a594ce03).

## Test modules — the real remaining surface (13 files)

hscc-api/tests (leg `api`): `hermes_gap.py` (capability-1 probe IS
`from hermes_state import SessionDB`), `state_db_seam.py`
(`SessionDB(db_path=…)` write door), `db_seed.py` (loops
`db.append_message` on that handle), `test_routes_sessions_real_storage.py`,
`test_gateway_store_tail.py`, `test_gateway_backfill.py`,
`test_gateway_degraded_tail.py`, `test_session_resolver.py`,
`test_routes_activity.py`, `test_hermes_gap_single_posture.py` (fence —
detection predicate is "imports `hermes_state`").
hscc-project/tests: `test_session_discovery.py` (real
`SessionDB(read_only=True)`, private `_require_hermes_state` — itself the
shape the api-leg fence forbids, policed per-leg),
`test_project_hermes_surface.py` (probe "the probe IS the import").
hscc-api/tests_gateway/ (`diag_state.py`, `smoke_cli.py`) are operator
diagnostic scripts, not collected by the legs.

In-memory `FakeSessionDB` stand-ins (`test_project.py`,
`test_project_lifecycle.py`, …) import no Hermes name — untouched, per the
fence's own "correctly absent rather than exempted" posture.

## Decisions this lane owns

1. **Seam port target**: the test write door becomes the public door itself —
   `open_persistence(profile_scope(home=<parent of state.db>), eager=True)` +
   the repository verbs above, in `state_db_seam.py` / `db_seed.py`, the ONE
   place rows are written. Full-field seeding goes through
   `NewMessage.from_live` verbatim; `_MESSAGE_KEYS` validation stays.
2. **Capability 1 re-probes the door, not a module**: it must ATTEMPT A REAL
   EAGER OPEN of a throwaway profile, because a pure import of
   `persistence_assembly` can succeed on the thin sibling while the open
   still fails (provider/config reads happen at call time) — under-gating is
   exactly the "RED on the sibling" drift the fence exists to prevent.
   Renamed `store_assembly_import_error` / `require_store_assembly`;
   capability 3 (`persistence_doors_import_error`, read request types) stays.
3. **Fence re-arms on the new predicate**: "touches a real store" becomes
   "imports `persistence_assembly` / `persistence.conversation` write names"
   → must carry the owner gate; `OWNER_PROBES`/`CAPABILITY_REASONS`/
   `GATED_FILES` updated so the antecedent keeps referents
   (`test_the_sweep_sweeps_the_owner_and_the_gated_files` pattern).
4. **Gate posture**: every hermes-touching test's first executable statement
   stays a `require_*()` call (AST guard, unchanged).
5. `hermes_gap` capability 2 (`hermes_cli.profiles`) is NOT this lane —
   `hermes_cli` is not removal-scheduled.

## Gate

Interpreter `${HSCC_TEST_PY:-~/.hermes/hermes-agent/venv/bin/python}`; legs
touched: `api` (+ its thin-sibling stamp via p313: gated cases must SKIP with
the door's own error, never FAIL), `project`, and both
`test_hermes_gap_single_posture.py` fences.
