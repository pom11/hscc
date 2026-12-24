# Nested projects: one tree, one writer, one brief

Status: approved 2026-12-24. Target: 2.24.0, after the Hermes v1.1.0 bump (2.23.0).

## Why

Real work crosses repositories. One feature can need a backend repo, an app repo
and a shared test environment. Today each repo is a separate registry entry with
its own board, so a person has to carry the brief between orchestrators, stop
two cards from writing to the same environment, and add up several boards to
answer "is it done?".

**Goals:** answer that question with one command; make collisions impossible
instead of discouraged; state rules and decisions once.

**Non-goals:** a new scheduler, a second kanban, moving or renaming boards,
changes to how a stand-alone project works.

**Failure looks like:** a card held forever with no visible reason, or a project
without a parent behaving differently from today.

## Model

The hscc registry owns the tree. Three kinds of entry:

| kind | what it is | needs |
|---|---|---|
| `repo` (default) | today's entry | `repo` |
| `umbrella` | groups entries | nothing |
| `effort` | work with an end that spans repos | `uses` |

```yaml
- name: shop
  kind: umbrella
  resources:
    - {name: staging, mode: one-writer}
    - {name: production, mode: operator-only}
- name: shop-api
  repo: ~/dev/shop-api
  parent: shop
- name: checkout
  kind: effort
  parent: shop
  uses: [shop-api, shop-app]
  brief: ~/briefs/checkout.md
```

`parent` is one name; `uses` is a list of `repo` entries. Unknown names, a parent
that is a `repo` or `effort`, and cycles are refused when the registry loads,
like `depends_on` today. Resources are inherited from ancestors; the nearest
definition wins. A registry without new fields loads and saves byte-identically.

## Card lines

Orchestrators create cards with the native tools, so the facts live in the card
body, one per line, at the start of a line:

```
Effort: checkout
Uses: staging (write)
Waits for: shop-api/t_1234abcd
```

`Effort:` may be left out when the board belongs to exactly one effort. An
unknown effort, resource or card is a lint error and holds the card with that
reason. It is never ignored.

## The six parts

1. **Tree and status.** `hscc project tree`, `hscc project link CHILD PARENT`,
   `hscc project status NAME`. Status of an effort: goal, cards per board and
   state, what is held and why, open pull requests, decisions, and what waits
   for the operator. `--json` has the same content. A board that cannot be read
   is shown as unknown, never as zero.
2. **One writer.** A ready card with `Uses: X (write)` starts only when no other
   running card, on any board, writes to X. Reads do not hold. `operator-only`
   always holds. `hscc project hold X "reason"` / `release X` lets a person take
   the resource. State is DERIVED from the cards that are running now, so there
   is no lease to leak when a worker dies.
3. **Waits across boards.** `Waits for:` holds a ready card until the named card
   is done. A waited-for card that is archived or missing holds with that
   reason. Wait cycles are reported by lint and by status.
4. **Brief on every card.** When a card enters an effort, hscc adds ONE comment
   with the brief path, a digest of the brief and the effort's decisions. If the
   brief changes before the card starts, the comment is refreshed. Running cards
   are not touched.
5. **Shared decisions.** `hscc project decide EFFORT "text"` appends a dated
   decision. Attached orchestrators get the list at session start, cards get it
   through part 4. Explicit and ordered, not left to semantic recall. Not copied
   into project memory of unrelated projects.
6. **Hermes projects.** `hscc project sync` writes repo entries to the shared
   Hermes store: folders plus attached orchestrator profiles. It never sets a
   board on a Hermes project: that turns scratch cards into worktrees under
   `<repo>/.worktrees/`, a path that bypasses the configured out-of-tree root.
   Board links wait until a test proves that root is honoured.

## Where it hooks in

Parts 2 and 3 need a veto before a card is claimed. Hermes kanban hooks are
observers and cannot veto, so this takes one new patch in `patches/hermes/`: a
generic hook, `kanban_dispatch_gate(task, board) -> reason | None`, called in the
dispatcher inside the claim path. With nothing registered the behaviour is
unchanged. The hscc plugin registers the gate. Check and claim happen under one
host-wide lock, because two boards can tick at the same time.

**Fail direction:** if the gate raises or times out, a card that has `Uses:` or
`Waits for:` lines is held with the error as the reason. A card without them
starts as today. The gate must be fast: no network, no subprocess.

A held card stays `ready`. The reason is shown in `hscc status`, `hscc kanban
blocked` and the effort status, and is logged once per change, not on each tick.
A card held for more than 6 hours raises one alert.

## Approaches considered

- **Hermes projects as they are.** Quick, but there is no nesting, gate or
  shared brief.
- **Leases in a database.** Works, but a crashed worker leaves a lease behind.
  Deriving from running cards does not.
- **Telling orchestrators to serialise.** This is today's method, and it has
  failed in practice.

## Build order

Each task is one card and one draft PR, with a test that fails first.

1. Registry fields, validation, byte-identical round trip.
2. `tree`, `link`, `unlink`.
3. Card-line parser and lint.
4. Hermes patch: `kanban_dispatch_gate`, plus a test that no hook = no change.
5. Gate: one writer, hold/release, host-wide lock.
6. Gate: cross-board waits.
7. Hold reasons in status, `kanban blocked` and the alert.
8. Effort status, text and JSON.
9. Decisions store and `decide`.
10. Brief comment on cards.
11. Decisions at orchestrator session start.
12. `sync` to the shared Hermes store.
13. Docs, and a migration note for existing registries.

## Acceptance

- Two ready cards on two boards both write to one resource, both boards tick at
  once, 100 rounds: never two running.
- Kill a worker that holds the resource: the next card starts without cleanup.
- A card without the new lines behaves the same with and without the plugin.
- Gate raises: declared cards are held with the reason, others start.
- An effort over two boards, one unreadable: status says unknown for it.
- Sync twice: no duplicate projects, no board set, foreign projects untouched.
