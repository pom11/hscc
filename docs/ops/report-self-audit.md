# Reporting self-audit (`hscc status`)

RT-1 (t_b6345dfc, REPORTING-TRUTH family): **a check that cannot see must
never be read as a clean result.** `hscc status` runs a self-audit over
every daemon stream — every name in
`hscc_daemon/daemon_ops.PERIODIC_INTERVALS`, which is wider than the
table it displays — and any row that stays blind gets NAMED.

## What counts as blind

| Posture | Meaning |
|---|---|
| `UNCHECKED` | no stamp has ever been written (or the stamp carries no readable timestamp) |
| `STALE` | stamp older than the stream's limit — verify's per-stream rule, `max(600, 2*interval + 90)` |
| `UNVERIFIABLE` | the check ran and reported `ok: null` — it could not tell |
| `UNKNOWN` | `ok` is neither `true`, `false`, nor `null` — not a verdict |

A row with `ok: false` is NOT blind: the check saw a failure — that is a
real red, surfaced the normal way, not a self-audit finding.

## The N knob

A blind pass is noise until it persists. After **N consecutive blind
passes** a row becomes a named line on `hscc status`:

```
! row nas has not verified anything since 2026-06-09T12:00:00: stamp is 16837143s old (limit 1890s)
```

N is `threshold_runs` in `~/.hscc/report-audit.json`:

```json
{"threshold_runs": 1}
```

Default **3**, floor **1** (`1` = name it on the very first blind pass);
an absent/unreadable/junk file resolves to the default. The count
resets the moment the row verifies anything (reset-on-verify), so a row
that flickers blind-verified-blind never matures a finding.

## What counts as ONE pass (RT-1c count law)

A pass is a NEW blind observation, not a call to `hscc status`. A blind
row advances its counter only when:

- its observed **stamp changes** — the daemon ran again and stayed
  blind, i.e. a real cycle happened; or
- a full **cadence cycle** (the stream's interval, 600 s floor for rows
  without one) has elapsed since its last advance — the arm for rows
  whose identity can never move (never-stamped; stale with a frozen
  stamp).

So three quick reads of the SAME blind state are ONE count — reading
speed never manufactures a finding — while an unwatched blind daemon
still matures one, one cycle at a time. Each advance persists the
last-counted `stamp` and `last_counted` time in the ledger entry;
rendering is decoupled from counting: once a row sits at N, its finding
shows on EVERY render, advanced or not — an unread status cannot hide
one.

## Files

- `~/.hscc/report-audit-counters.json` — the per-row blind-run counters,
  written by `hscc status` at every render (atomic tmp+replace). A
  surface record, deliberately NOT under `state/` (which
  `verify.check_daemon_streams` sweeps as streams).
- `~/.hscc/report-audit.json` — the operator's N config (read-only to
  the audit).

A self-audit that cannot run says so — `! self-audit unavailable:
<reason>` — because a silent self-audit is the exact defect this family
exists to kill.

Fleet-check/doctor-row wiring of the same core (`report_audit.
rows_from_checks`) is tracked as a follow-up card.
