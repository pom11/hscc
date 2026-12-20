kind: Fixed
task: t_e97a0f2e

Two review defects closed on the gateway-leak guard (PR 1033), plus one
defect its own live dry-run caught. (1) An EMPTY board is no longer
mistaken for UNKNOWN: the running-worker count now asks
`kanban_pause.list_cards_ok` — `ok=True, []` is 0 running (the drain
completes), `ok=False` is a read error (UNKNOWN, never "drained") — and
a board store that cannot be enumerated poisons the count to UNKNOWN
instead of reading as "no boards". Every drain against an empty board
used to burn the full 600 s bound. (2) Drain holds are crash-durable:
the plan `{board: [card-ids]}` + the exact hold reason are persisted to
`gateway-leak-state.json` BEFORE the first block, the entry is cleared
only after a clean release, and a daemon start replays any recorded
entry — unblocking ONLY cards still blocked with the guard's own
`DRAIN gateway-leak restart …` reason, keeping anything a third party
blocked, and leaving undecidable cards alone. A daemon that dies
mid-drain no longer leaves cards blocked forever on a reason that
promises "resumes automatically". (3) Live read proof against the real
gateway caught the footprint parser of this host's `footprint -p`
shape (`Footprint: 3933 MB` — mid-line label, two-letter units,
space): it returned UNKNOWN forever, a blind footprint eye; the
parser now anchors the measured header and both unit families.
