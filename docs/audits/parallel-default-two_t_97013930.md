# `HSCC_TEST_PARALLEL`: the default moves 1 → 2, and what that contract change cost

Card: t_97013930. Parent: t_4fc35c1f (PR #780, stacked on #776 / t_6c2123f9).
Tree under measurement: `wt/t_97013930-v3` — the six commits of this card replayed
onto `4f3d4d48` (main, 2026-12-10). All four clocks below ran at `54e194e9`, the
head of that branch; the only later commit is the one writing these numbers into
this file. An earlier wave of clocks (11-25, at the pre-rebase tree) is kept below
**labelled as historical** — it predates #791, which moved the scheduling posture
out from under it.

Host: Mac Studio, 14 cores, macOS. No run here carries a `taskpolicy` prefix:
#791 dropped the merge-queue gate's `utility` clamp and the daemon's launchd job
emits `ProcessType => Standard`, so a plain shell is the queue's posture now
(`merge_queue.py` carries the 2×2 measurement that motivated dropping it).
Nothing here set `HSCC_TEST_PARALLEL`: every row is the **default** posture.

## 1. What the card claimed it needed, and what was actually missing

The precondition (a green full-roster concurrent run) was met and measured by the
parent: 12/12 at `p=2`, 713 s wall against 1396 s of summed leg work = **1.96×**,
load 3.5 (`docs/audits/packed-roster-reds_t_4fc35c1f.md` §4). Three things were
still missing, and all three are contract, not green:

1. a *measured* wall clock for the full roster at the new default and for the
   narrowed `hscc_daemon scripts` gate at it — the `579 s → ~340 s` in the parent
   audit is explicitly derived from per-leg durations and had never been run;
2. two consecutive green full-roster runs, not one;
3. the `WHY THE DEFAULT IS 1 AND NOT 2` header rewritten against the new posture.

All three are done: §3 for the clocks, §3 for the pair, and the runner header
(`scripts/run_tests.sh`, `WHY THE DEFAULT IS 2 — WHAT MOVED IT, AND WHAT WOULD MOVE
IT BACK`) for the prose.

A fourth requirement arrived mid-card from two directions (review round 2, and
#791 itself): **re-time after the throttle changes, and say plainly whether the
flip is still needed at all.** §3 answers it — the win shrank from the throttled-era
numbers but stays a clear margin, and the serial 2-leg gate alone already sits at
~10 min, so the flip is an optimisation of a working gate, not the thing that makes
it usable.

## 2. The two readers the flip is not allowed to surprise

The header's claim was that the serial stream is what two readers were measured
against. Both were checked before the flip, and both pins now run at the DEFAULT
posture as well as an asked-for width.

**`during suite: $CURRENT_SUITE` (SIGTERM forensics, t_6bb29d46).** With a pack it
names the SET of legs in flight. Checked for parsers, not argued: `grep -rn
"during suite"` lands the writer (`scripts/run_tests.sh`, the reaper banner), the
pin itself (`scripts/tests/test_run_tests_leg_parallelism.py`),
`scripts/audits/rc143_guard_selftest.sh` (its own echo of the shape, for the
self-test), and the prose recipe in
`docs/audits/rc143-suite-reaper-t_6bb29d46.md` — **no code path parses the line**.
The recipe is a human forensics procedure and reads the line as a clue, not a
field, so a set is as readable as a single name; what would have been a real break
is the default naming one arbitrary suite while two are burning, and
`test_sigterm_names_the_live_legs_and_leaves_none_behind` now asserts the SET at
unset as well as at an explicit 2 (and that no leg survives the kill).

**merge_queue's digest anchors (`^✗ <leg>`, `^FAILED <path>::<test>`).** This is
the one that reads the stream, and it reads it *at the default*: the queue's gate
command is `HSCC_TEST_LEGS="…" bash scripts/run_tests.sh`
(`merge_queue._selected_leg_gate`) — it sets legs, never a width. Per-repo
processing is serialised under `flock` (`merge_queue._repo_lock`) and gates run one
after another (`for command in gates`), so the queue runs ONE `run_tests.sh` at a
time and the default of 2 cannot fan out into 2 × N legs from the queue's side.
`test_red_leg_digest_matches_the_serial_shape` compares the packed digest to the
serial digest through the real `merge_queue._failure_lines`, and is now
parametrised `asked-for-3` / `the-default`, i.e. the posture the queue actually
runs is the one under test.

## 3. Measured wall clocks (not derived) — 2026-12-10, at the queue's posture

Four runs, sequential, drain-verified (no foreign suite on the host when the chain
started), unset posture unless the row says otherwise, no `taskpolicy` anywhere.
The sentinel stamps load at every DONE line.

| what | posture | wall | summed leg work | result |
|---|---|---|---|---|
| narrowed `hscc_daemon scripts` gate, **serial reference** | `HSCC_TEST_PARALLEL=1`, load 1.45 | **623 s** | 409 + 214 = 623 s (serial by construction) | `ALL GREEN`, `✓ hscc_daemon (409s)`, `✓ scripts (214s)` |
| narrowed gate, **packed**, immediately after | unset → 2, load 2.42 | **412 s** | 412 + 204 → **1.51×** vs the serial wall | `ALL GREEN`; wall = longest leg to the second |
| full roster, run 1 | unset → 2, load 1.71 | **747 s** | 1445 s (**1.93×**) | `ALL GREEN`, 12/12 `rc=0` |
| full roster, run 2, immediately after | unset → 2, load 3.16 | **753 s** | 1456 s (**1.93×**) | `ALL GREEN`, 12/12 `rc=0` |

**The gate ratio is measured on both sides now — no derivation at all.** The
serial side is no longer arithmetic on another run's per-leg durations (which is
all review round 1 could be given): it is a *timed* serial gate at the same tree
six minutes before the packed one. 623 s vs 412 s → **1.51×**.

**What #791 did to the story, stated plainly.** The 11-25 wave of this audit
measured 330 s packed / 598 s same-sample (1.81×) and a 708/712 s roster pair
(1.96×/1.95×) — every one of those walls came from a shell wrapped in
`taskpolicy -c utility` while the deployed daemon still ran `ProcessType =>
Background`, a posture no user-space tool could lift. Those numbers are the
**throttled era** and this PR no longer quotes them as current. Post-#791, these
four walls ARE the queue's walls modulo nothing but shell-vs-daemon (same
Standard class). The ratio shrank — 1.51× vs 1.81× on the gate — because the
throttle had not taxed packed and serial equally. Whether the flip is still
needed: the serial 2-leg gate now costs 623 s ≈ 10.4 min, inside the <30 min
target by itself, so the flip buys ~211 s back **per gate run** (34% of the
gate) rather than rescuing the gate at all. Keep the default at 2 for that, and
keep rollback trigger (b) §5 live: at 1.51× the margin is a clear-but-narrow one,
and two legs drifting toward equal length erodes it without any code change.

**Why the gate lands exactly on its longest leg, and why that is the whole win.**
In the 412 s packed gate, `scripts` (204 s) disappeared entirely inside
`hscc_daemon` (412 s) — the wall equals the longer leg to the second. So a two-leg
gate at 2 buys "the shorter leg is free", and no further width can buy anything at
all: with two legs and two slots, a third slot has nothing to hold. That is the
measured form of §4's argument, and it is also the rollback trigger (b) in §5 made
concrete — if `hscc_daemon` ever stops being the leg that carries the others, the
gate's speedup shrinks toward 1.0× on its own.

**The 11-25 wave, for the record.** `gate-packed 330 s / 598 s → 1.81×`, roster
pair 708/708 s summed 1385 s and 712/1391 s, all `ALL GREEN`, at
`taskpolicy -c utility` from a shell. Useful only as a second sample of the pack
mechanism, under a scheduling posture #791 removed.

## 4. Why 2 and not 3

1.93× measured twice at 2 on 14 cores, and the headroom for a third slot is
unmeasured. The roster's two long legs (`hscc-api` 452/455 s, `hscc_daemon`
416/404 s across the two runs) set the makespan floor: with 12 legs and one ~455 s
leg, a third slot shortens the queue, not the floor. Measured again on this card's
runs: pack 1 ended at 747 s with `hscc-api` finishing at `pack=688s` and pack 2 at
753 s with it at `pack=714s` — the pack's makespan is that leg plus the tail, and
a third slot would have to shorten *it* to matter. This host also runs the fleet
control plane (daemon, gateway, dispatcher), so a wider default buys an unmeasured
speedup with control-plane latency. Raise it by measuring per leg count and per
host.

**The speedup is recycling, not just concurrency** — and the trace is the proof,
because the parent's pre-recycling loop measured 1.0× for the same roster. From
run 1: `sparkrun-hermes elapsed=4s rc=0 pack=235s` — launched into the slot
`hscc-bootstrap` (230 s) vacated, done 5 s later, 512 s before the pack ended;
`memori_byodb elapsed=4s pack=497s`, six seconds after `hscc_daemon` vacated at
`pack=491s`; `hscc-project elapsed=7s pack=75s`, one slot-gap behind
`hscc-cluster` (67 s). A leg's `pack=` is how long it sat in the pack overall
while its own `elapsed=` was its work: the gap is a recycled slot. Same shape in
run 2 (`sparkrun-hermes` 4 s at `pack=259s` after `hscc-bootstrap` 254 s;
`memori_byodb` 4 s at `pack=484s`).

## 5. What would move it back to 1

Written into the runner's header too, so the next reader does not have to find this
file. One red leg is not the trigger — a packed red needs the same root-cause work a
serial red needs and t_4fc35c1f is the precedent (three reds, none of them the
pack). The triggers are: (a) a failure that reproduces serial and not packed; (b)
the narrowed gate's measured wall clock no longer beating serial by a clear margin
— see §3's longest-leg note, this trigger can arrive by the legs drifting, with no
code change (and at the measured 1.51× it is nearer than the throttled era's 1.81×
suggested); (c) a stream reader that breaks on a packed shape and cannot be fixed
at its own end — after re-reading the digest pin, because that pin is what makes
(c) hard to reach. Reverting is a one-line default plus the pins.

## 6. The `scripts` open item

The parent's run reported `scripts` `1 failed of 702` whose failure line was never
captured, and it did not reproduce in two of the parent's packed runs. Samples
since, at the new default, all green and none carrying a `FAILED` line:

* 11-25 wave (pre-#791 tree, 705 items): in the gate at 267.88 s, run C at
  261.55 s, run D at 259.60 s — three samples, `705 passed, 4 skipped` each.
* 12-10 wave (this tree, 838 items after main's pins landed): in the serial gate
  at 213.87 s, in the packed gate at 204.08 s, in roster 1 at 210.31 s, in roster
  2 at 210.63 s — four samples, `838 passed, 4 skipped` each.

Seven packed-side samples plus one serial, no reproduction, and still no failure
line to reason about.

Verdict, stated as what it is: **unresolved, not absorbed** — same as the parent
left it. The count moved 702 → 705 → 838 because cards kept adding pins to the
leg; the item that failed in the parent's run is unidentified, so nothing here
proves it was a flake. If it recurs, the `FAILED path::test` line is now
recoverable (t_4fc35c1f fixed the path-named leg log that made the `.github/scripts`
leg unseeable), and it goes here verbatim.

## 7. Pins added or re-argued (this card)

* `test_the_default_is_a_pack_of_two_and_is_the_explicit_two_stream_exactly` — the
  re-argument: unset, empty and explicit `2` emit the same stream (per-run nonces
  folded by `_fold_stream`, narrowly and anchored per line).
* `test_the_serial_posture_is_one_line_away_and_adds_nothing_else` — `1` and `0`
  keep peak 1, interleaved banner+output, no tmp dir, exactly one self-reporting
  line.
* `test_a_single_leg_selection_stays_serial_and_silent_at_the_default` — CI's
  one-leg-per-job shape stays serial AND silent, which is why no workflow change is
  needed and none was made.
* digest + SIGTERM pins parametrised to cover the default posture.
* **and the one the roster caught** (`3050b88a`): the identity pin above compared
  the whole log, including the live `parallel: done leg=… elapsed=… rc=… pack=…`
  lines, whose ORDER is the scheduler's, not the stream's — so it reddened the real
  `scripts` leg on the 11-25 run A (`718 s`, 11/12 green) while the pack itself was
  fine. The fold now reduces those lines to one token each (count preserved, so a
  lost line still fails) and compares what they mean separately through
  `_completions`, `(leg, rc)` pairs sorted. Live progress and the reader-facing
  digest are different objects; a byte-identity pin has to know which one it is
  pinning.
* **the two the rebase onto 2026-12-10 main caught** (`1000711f`, replayed as
  `be694b81` + `54e194e9`): main's own new pins used `"parallel:" not in log` as
  the marker of a serial run and compared two runs' streams byte-for-byte across
  the sweep line and the Summary seconds. With UNSET now packed, an unset run is
  no longer a serial run — those two pins now *ask for* `parallel=1` (marker:
  exactly one self-reporting line, naming the serial path), and the identity fold
  absorbs the sweep count and Summary-seconds flips while still failing on any
  mark, name, count, or `(leg, rc)` change.
* **dropped, superseded**: this card's round-2 hygiene fix (`STUB_TAG` survivor
  scan) was dropped at rebase — main's t_34c5a3ed rewrite of
  `test_the_per_leg_logs_do_not_pile_up_in_tmp` is strictly better (two runs
  attributing only to the dir they themselves name, an owned-namespace emptiness
  check, and a source-count assert on `mktemp` sites), and no global-`/tmp`
  set-equality exists on this tree anymore.

## 8. Mutation probe: does the digest pin still bite?

Run against `wt/t_97013930` in a scratch worktree, only the `-k digest` selection.

* `cat "${P_LOG[$P_I]}"` → `grep -v "^FAILED" < "${P_LOG[$P_I]}"` (the class that
  matters: a `FAILED` line that never reaches the digest — the interleaved-dots
  shape in miniature): **`2 failed, 1 passed`** — both `asked-for-3` and
  `the-default` redden. The pin bites.
* `cat` → `sed "s/^FAILED/ FAILED/"` (indentation only): **`3 passed`** — survives,
  correctly: `merge_queue._failure_lines` strips leading indentation before
  matching, so it is not a reader-visible difference. A pin that reddened on that
  would be pinning pytest's formatting, not the contract.
