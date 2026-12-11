# `board_pin.py` off Hermes internals — measured **already sanctioned**, no port (t_d768a8bb)

**Verdict: no code change.** Card t_d768a8bb asks for a port of
`hscc_daemon/board_pin.py` off `hermes_state`/`SessionDB` internals onto the
public storage interface, and states a "'Already sanctioned' close valid with
evidence" path. This audit is that evidence: the file's runtime surface into
Hermes is two public functions of `hermes_cli` plus one env var it only removes
from its own process, it imports no Hermes module and names no
`hermes_state`/`SessionDB` symbol at runtime, and the 1.0.2 runtime reads
green on a temp-state probe (§4).

Measured at this branch's base commit against the 1.0.2 runtime
(`~/.hermes/hermes-agent`, branch `hscc-v1.0.2`, commit `c1abcb28c1`,
interpreter 3.14.10), a throwaway `HERMES_KANBAN_HOME` only — no live board was
opened by anything in this audit, and no live env var was left modified (every
scrub in the probe ran inside a one-shot process).

## 1. What the card's phrase scopes

`hermes_state`/`SessionDB` internals = the 1.0.2 breakage class: every
non-guide `SessionDB` attribute raises `AttributeError("… use the storage
interface instead")`, and the private modules (`hermes_state`,
`hermes_state_wal`, `agent.delegation_context` as a *direct* hscc-side import)
have no sanctioned stand-in. The `persistence` assembly
(`persistence_assembly.open_persistence_reader` + public repository verbs) is
the public interface **for the session store**.

The kanban boards are a different store: there is no persistence-assembly
surface for a `kanban.db`. Hermes' own read paths use
`hermes_cli.kanban_db_connect.connect_closing` (e.g. `hermes_cli/kanban.py:313,
321, 363, 402, 423, 480, 575` — a read-heavy CLI) and the public read helpers
in `hermes_cli/kanban_db.py` (`get_task:1366`, `list_tasks:1386`). "Ported to
the public storage interface" for a kanban reader therefore means: touch no
Hermes private, call only functions hermes itself calls, keep reads on the
read-shape door. That is what the file already does — §2–§3.

## 2. Static: zero Hermes imports (the whole grep surface)

`board_pin.py` imports only `__future__`, `contextlib`, `os` at module level,
plus lazily `hscc_daemon.daemon_ops.log`, `sqlite3`, `sys`. It never imports
`hermes_cli`, `hermes_state`, `SessionDB` or anything else Hermes-side — the
kanban library is an **injected parameter** (`kanban_db=`) on every public
function, exactly like the sibling seam `autodown._load_kanban_db_or_default`
feeds it.

`grep -n "hermes_state\|SessionDB" hscc_daemon/board_pin.py` → lines 338, 341,
344, all inside the `open_board_ro` docstring, all naming `hermes_state` as the
thing that door *avoids*. There is no runtime use to port.

## 3. The 1.0.2 surface, one by one (with 1.0.2 line anchors)

| board_pin call | 1.0.2 definition | hermes' own use |
| --- | --- | --- |
| `kanban_db.kanban_db_path(board=…)` (`pin_conflict`, `resolve_board_db_path`) | `hermes_cli/kanban_db.py:564` | `kanban_db_connect.py:741` (`connect()` itself), `:832` (`init_db`) |
| `kanban_db.connect_closing(board=…)` (`open_board`) | `hermes_cli/kanban_db_connect.py:812` | `hermes_cli/kanban.py:313`+ — hermes' read paths use this door |
| `sqlite3.connect("file:<path>?mode=ro", uri=True)` + `sqlite3.Row` (`open_board_ro`) | n/a — stdlib open of the path hermes resolved | the same shape hermes uses for its own ro reads: fenced branch `kanban_db_connect.py:749-751`, `kanban_db_notify.py:246`, `kanban_db_workspace.py:150` |
| env surface | `HERMES_KANBAN_DB` + the two fence vars, read-only, removed/restored in-process only | n/a |

Three consequences:

* **The detection design survives 1.0.2 unchanged.** `pin_conflict` asks
  hermes' resolver twice (pin visible / scrubbed) and compares hermes' two
  answers — the "hscc never re-derives a path" contract holds by
  construction, so a 1.0.2 precedence change could not make the guard lie.
  1.0.2's `_board_path` (`kanban_db.py:540-562`) keeps the pin-over-explicit
  precedence under `_explicit_board_intent_pinned()`; §4 reproduces the
  behavior on that runtime.
* **The 1.0.2 relocation of the door is owned where it must be.**
  `connect`/`connect_closing` moved from `hermes_cli.kanban_db` to
  `hermes_cli.kanban_db_connect`; `autodown._load_kanban_db_or_default` binds
  the canonical callables onto the module object board_pin receives (its own
  comment documents exactly this). board_pin never reaches for a moved name —
  which is why no port is needed when one moves again.
* **Known doc drift, recorded not "fixed":** board_pin's docstrings cite
  pre-1.0.2 line numbers (`kanban_db.py:540-555`, `:522`,
  `kanban_db_connect.py:713-727`) and a preflight that "imports
  `hermes_state`"; on 1.0.2 the equivalents are `_board_path:540-562`, the
  fence branch `kanban_db_connect.py:745-751` and
  `sqlite_support.preflight_db_writability:981` (the preflight moved to
  `sqlite_support.py`, so the brew-venv `No module named 'hermes_state'`
  failure it describes no longer exists on 1.0.2 — the ro door stays
  correct, it just has one fewer reason). Refreshing those citations is a
  text change with no failing test behind it; per this repo's
  fix-without-a-red rule it is left to a card that owns prose.

## 4. Measured on the 1.0.2 runtime — temp state, read-only, non-vacuous

One-shot probe (`probe_board_pin_102.py`, throwaway `HERMES_KANBAN_HOME`, two
temp boards seeded via the public resolver + explicit-path `init_db`, the
`tests/test_board_pin._seed_board` shape; guard warning route captured
in-process so no daemon.log was written):

| observation | value |
| --- | --- |
| raw `connect_closing(board="beta")` under pin→alpha | titles `{on-alpha}` — **the bug shape is still real on 1.0.2** (non-vacuity) |
| `board_pin.open_board(kb, "beta")` | `{on-beta}` |
| `board_pin.open_board_ro(kb, "beta")` | `{on-beta}`; `PRAGMA database_list` names the **beta** `kanban.db` |
| `board_pin.resolve_board_db_path(kb, "beta")` | the beta path (no re-derivation: equals hermes' own `kanban_db_path(board="beta")` under scrub) |
| `pin_conflict` with pin=alpha, board=beta | `PinConflict` (detected) |
| `pin_conflict` with pin=beta, board=beta (aligned) | `None` — silent, the ordinary worker case |
| `guard_board(…, mode="write")` under conflict | raises `BoardPinConflict` **before** any write (no row touched) |
| warnings emitted | exactly 1, naming the pin value and `beta` |

**Import audit** (`sys.addaudithook` over the same run):

* `hermes_state` / `hermes_state_wal` / `SessionDB` attributes: **0 imports,
  0 attribute reads, 0 exceptions** — the 1.0.2 breakage class never appears
  in a board_pin-guarded read.
* 15 `persistence.*` modules do load during a full run — attributable, hook
  traced, entirely to **hermes' own** import graph during the module-import
  phase (chain via top-level `storage_errors.py:10`); nothing loads during a
  board_pin *call*. hscc imports none of them by name (§2 is statically
  greppable). `persistence` is the public storage interface itself — its
  presence in a process is not the violation; SessionDB private access and
  direct private-module imports are, and both count zero.

## 5. Gates

* `HSCC_TEST_LEGS="scripts hscc_daemon" HSCC_TEST_PARALLEL=1 bash
  scripts/run_tests.sh` — serial legs, this run:
  * `hscc_daemon` — **green: 5627 passed, 1 skipped, 9 deselected** in
    424.41 s (both `real_hermes*` board_pin cases included — they run, not
    skip, on this host).
  * `scripts` — first pass 1 failed / 862 passed / 4 skipped: the single
    finding was `DOC-UNLISTED` against THIS file (`docs/audits/
    board-pin-storage-t_d768a8bb.md` tracked under `docs/` with no
    `docs/README.md` entry — the index-floor rule catching exactly the decay
    it exists for). Fixed by the index entry added with this commit;
    re-run: **863 passed, 4 skipped, green**.
* The two real-1.0.2 cases `test_real_hermes_pin_outranks_board_and_the_guard_reads_the_named_one`
  and `test_real_hermes_monitor_pass_reports_every_board_not_the_pinned_one`
  are members of the `hscc_daemon` leg above (temp `HERMES_KANBAN_HOME`
  fixture — they were the repo's own temp-state tests for this guard before
  1.0.2, and this leg is their 1.0.2 green).
* `ai_name_guard` + `address_guard` rc 0 (commit message + PR title/body).
* No changelog fragment: pure record doc (precedent `4386af1b`).
