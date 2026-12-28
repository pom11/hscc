# Managed-env re-sync vs. the memori package set — verdict + smallest upstream proposal (C1)

Card: t_2ce24614 (C1). Measured against `NousResearch/hermes-agent`
`origin/main = 02ab9d952e4d39236f5c7d88e04b5b64df03b294` (checked 2026-12-24,
detached-read in `~/dev/hermes-gwrequeue-t_6078833f`; every citation re-verified
against that ref, not against the dirty `~/.hermes/hermes-agent` fork).

## Verdict

**There is no carrier seam.** No existing upstream code path can carry
`memori / faiss-cpu / grpcio / pyfiglet / orchpad` across a managed-env
generation, and none of the three existing persistence mechanisms can be
reused from the hscc side without changing hermes. A fix therefore has to be a
real hermes change (upstream PR or a new carrier patch), not a re-derivation
hscc can do today. The three existing mechanisms, and why each fails:

1. **Plugin-declared workspace members** — the only inputs a generation
   carries. `Venv.expected_stamp` unions `members_stamp(plugin_dirs)` into the
   stamp (`pm/packages.py:925-946`), and `Venv.apply` builds the generation
   from exactly those members via `lock_and_sync`
   (`pm/packages.py:948-1017`, `pm/workspace.py:1131-1180`). Unusable here:
   a member is resolved by uv, and memori 3.3.6 pins `protobuf<6` while
   Hermes' Google libraries need `protobuf>=6.33.5` — a resolver build refuses
   the whole environment. This is why `ensure_memori_sdk.py` installs the set
   with `--no-deps` in the first place (its own module docstring records the
   conflict). Anything that goes through the resolver is dead on arrival.
2. **Repair "replay"** (`pm/packages.py:969-985`) reuses the *previous*
   generation's recorded workspace + `uv.lock` — it replays build inputs, not
   the venv's site-packages. A hand-installed package is not in the recorded
   lock, so it does not replay.
3. **Extras carry** (`pm/install.py:_target_selection`, the `_carried` call)
   carries *extras names*, i.e. references into the project's own dependency
   graph — not out-of-tree packages.

The silence is structural, not accidental: every generation is a
`uv sync --frozen --all-packages` into a brand-new tree
(`pm/environment.py:637-660` builds the command; uv's default prunes anything
extraneous), so the five packages are not "forgotten" by the re-sync, they are
*required to be absent* by it. That is also why the parent forensic found three
generations and no receipt/warning: nothing ever looked at them.

**Closest existing prior art** (found while writing this, and the reason the
proposal below is a shape rather than a invention): upstream already carries a
first-generation package set *that the resolver cannot build* —
`pm/carried_extras.py` — but it does so only for **extras names** (keys into
the project's own graph): a carried extra that fails to build is left out,
recorded (`record_left_out`, `BUILD_VERDICTS = (ResolutionConflict,
BuildFailure)`), and reported with the command that re-adds it. There is no
equivalent for an **out-of-tree package installed outside the resolver** —
which is exactly what `--no-deps` memori is. The proposal is that missing
materialisation, not a new pipeline.

## Trigger chain (for reference, from parent t_7a628dc5 + re-verified)

`gateway/run.py:4143` — `(1, "Plugin update check",
profile_scoped_chore(runner, _housekeeping_plugin_update_check))` (the parent
quoted :4177; the registration is at :4143 on today's main) →
`hermes_cli/plugins_cadence.maybe_run_gateway_check` (`hermes_cli/plugins_cadence.py:406`)
→ `run_scheduled_check` → unattended apply gated by
`auto_apply_enabled()` (`hermes_cli/plugins_cadence.py:122-131`,
`plugins.auto_apply`, **unset = ON**) →
`hermes_cli/plugins_auto_update.apply_unattended` (`:103`) →
`hermes_cli/plugins_cmd_update.update_one(..., unattended=True)` →
`pm/plugin_eviction.py` (`:266`, `:417`, `:450`) /
`_commit_selection` (`pm/install.py:943-969`) → `Venv.apply` +
`facts.record_state("venv", ...)`, which is the SHARED facts.json publication
(`facts` is passed in from the runtime facts path, not a per-profile one).

The stamp changes because each updated plugin bumps a member hash
(`pm/workspace.py:53 members_stamp`), so the expected stamp no longer matches
the recorded one and a new generation is built.

## Smallest upstream proposal

**A named "carried packages" seam at the point a generation is finished** —
the `carried_extras` idea extended to materialise outside the resolver.

- One new module, `pm/carry.py`, with two public functions:
  - `write_preserved_packages(home, entries)` — atomically writes
    `<hermes-home>/pm/preserved-packages.json`, a list of
    `{name, pin, no_deps: true}`;
  - `apply_preserved(environment, home, log)` — installs those entries into
    the finished candidate venv with `uv pip install --no-deps
    --python <candidate>`, best-effort: each failure is ONE named log line,
    never an `InstallError` (a carried package must not fail a generation that
    is otherwise correct — same fail-open posture as `Venv.check`'s tolerance
    of lock-override mismatches).
- One call-site edit: at the end of `Venv.apply`, after `environment.check(...)`
  succeeds and **before** `mark_generation(generation, complete=True)`
  (`pm/packages.py:999-1002`), invoke
  `apply_preserved(environment, install_state_dir(project), log)`.
  Placement matters: a generation is only ever selected once
  `complete` is set, so a carry that ran after the mark could be skipped by a
  concurrent selection; running it before the mark keeps the "complete"
  promise = "runnable as-is" intact.
- Deliberately out of scope (say so upstream): keeping carried packages in
  `expected_stamp`. The carry is *outside* the resolver by design (that is the
  whole point of `--no-deps`), so it must not perturb the stamp — but then a
  pure carry-change of hscc's does not force a rebuild, which is fine: the
  carry lands on the next generation, and hscc's repair path re-installs into
  the live one.

Why this is the smallest honest shape: it is one new module + one call line,
it reuses pm's own uv runner (`environment._run`) rather than a new pip path,
and it makes hscc the *writer* of the preserved list through a public function,
so hscc never has to hand-craft `<home>/pm/...` files (today
`ensure_memori_sdk.py` shells `pip install` into a venv it resolves itself —
the launcher-law skill's standing complaint).

## Carrier-patch gate decision (for the 2.23.0 pin card)

**Do not add a `patches/hermes/00NN` for C1.** Per the above there is no
3-way-applicable small edit that preserves packages today; a carrier patch
would have to *introduce* the seam (new module + call site), i.e. an upstream
change carried as a patch — which is the 2.23.0 patch-gate's own red flag.
Recommended routing: upstream PR against `origin/main`; the pin-card's patch
gate should expect **no new hermes patch from C1**, and instead expect
`ensure_memori_sdk.py` to switch from "pip install into a venv hscc resolved"
to "carry-write through hermes" once the seam exists.

Fork ownership / numbering (measured at claim, 2026-12-24):
`pom11/hermes-agent` accepts PRs (PR #5 open). In `pom11/hscc`,
`patches/hermes/` on `origin/main` tops out at 0015; open PR 1102
(`wt/t_6078833f`) already carries **0016** (gateway-restart requeue). Next
free MANIFEST number is therefore **0017** — reserved for C2 if the reviewer
chooses to carry it rather than upstream it.

## Findings — C2 (unattended auto-apply)

Delivered hermes-side at `pom11/hermes-agent` branch
`fix/memori-unattended-gate-t_2ce24614`, commit `7612705e5f0` (base
`5abc6e4a311`): the named switch `plugins.auto_apply` keeps its name, surfaces and
scan/consent pipeline, but its DEFAULT flips **on → off** (`config_defaults.py`,
`auto_apply_enabled`'s unset default). An unset tick checks (read-only), logs ONE
actionable line, and never reaches `Venv.apply`. Red-first: two `t_2ce24614` tests in
`tests/hermes_cli/test_plugins_cadence.py` measured red on base, green at the tip;
`scripts/check --base <merge-base>`: 21 checks ok.

## Findings — C3 (re-sync visibility alert)

Delivered hscc-side on this branch: new daemon stream `env_republish`
(`hscc_daemon/env_republish.py`, registered in `daemon_ops` PERIODIC_INTERVALS/CHECKS,
60 s). On a selection transition it publishes ONE named alert (`HSCC
Managed-Env Republish`) naming old -> new generation, the facts.json publication
timestamp, and the survival probe (`import memori.embeddings` + `import orchpad`);
a DEAD verdict names `ensure_memori_sdk.py --apply` — the hook the repair lane
(t_5c2b05c9) consumes. Latched per (old, new) transition + a 6 h re-alert cooldown on
the exact-lost-stamp retry; baseline silent; unreadable selection is a named fault
stamp, never a raise. 9 hermetic tests + the stream-registry suites green.
