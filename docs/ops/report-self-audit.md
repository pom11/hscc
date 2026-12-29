# Reporting self-audit (`hscc status`, `hscc verify`)

RT-1 (t_b6345dfc, REPORTING-TRUTH family): **a check that cannot see must
never be read as a clean result.** `hscc status` runs a self-audit over
every daemon stream — every name in
`hscc_daemon/daemon_ops.PERIODIC_INTERVALS`, which is wider than the
table it displays — and any row that stays blind gets NAMED. Since
RT-1b (t_7c31ea22) the fleet-check surface `hscc verify` audits **its
own checks** with the same core, one shared ledger (see the
fleet-check section below).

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
still matures one, one cycle at a time. Each DAEMON-cycle advance
persists the last-counted `stamp` and `last_counted` time in the ledger
entry (observer renders advance the same law in memory only — 1061);
rendering is decoupled from counting: once a row sits at N, its finding
shows on EVERY render, advanced or not — an unread status cannot hide
one.

## Files

- `~/.hscc/report-audit-counters.json` — the per-row blind-run counters.
  Its ONLY writer is `report_audit.persist_pass`, run by the daemon at
  heartbeat cadence (atomic tmp+replace) — SEND-BACK 1061, RT-1c taken
  to its logical end: an observer's read must not mutate the audit
  ledger, so `hscc status` and `hscc verify` render from it, advancing
  counts in memory only. A surface record, deliberately NOT under
  `state/` (which `verify.check_daemon_streams` sweeps as streams).
- `~/.hscc/report-audit.json` — the operator's N config (read-only to
  the audit).

A self-audit that cannot run says so — `! self-audit unavailable:
<reason>` — because a silent self-audit is the exact defect this family
exists to kill.

## The fleet-check surface (`hscc verify`, RT-1b t_7c31ea22)

`hscc verify` runs the battery once and feeds its native per-check
dicts (`{name, ok, detail}`) through the SAME core — no re-run, no
extra latency, exit code unchanged (a blind check stays a warn line,
never a new red). Surface rules:

- Rows are namespaced `verify/<check>` in the shared ledger, so a
  verify check named like a daemon stream (e.g. `proxy`) can never
  share that stream's blind-run budget.
- `ok: false` is VERIFIED there (a seen failure is not blind);
  `ok: null` is the UNVERIFIABLE feed — verify's own documented
  vocabulary.
- Findings render after the overall line on the human view. `--json`
  stdout stays an exact raw dump — the audit never touches it; a
  broken audit still names itself, on stderr only.
- A battery run advances counts IN MEMORY only and never writes the
  ledger (1061): a fresh blind pass NAMES a finding only when the
  threshold is 1, or when a prior WRITER left the row below N — the
  sealed-home promise is that `hscc verify` touches nothing in `$HOME`.
