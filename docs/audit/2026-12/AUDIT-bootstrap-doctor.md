# AUDIT — bootstrap stage ordering/idempotence · apply_patches coverage · doctor row truth

Card: t_e154cfd7 (HSCC-AUDIT-2026-12 child) · Auditor: backend-engineer · Date: 2026-12-21
Baseline: `origin/main` @ fae6889184 · READ-ONLY: no fixes shipped in this PR.

## Scope & known-defect boundary

Three surfaces, each with a KNOWN defect that this audit must NOT re-report as new:

1. **Bootstrap stage ordering + idempotence** — `hscc-bootstrap/bootstrap.sh`.
2. **apply_patches coverage** — the "0014 class" (write-once apply: a
   once-patched checkout failed `git apply --check` on 0001, bootstrap read
   `ok:false` as "upstream drifted", the whole set was skipped, and a NEW
   carrier patch could never land). Owned by **RT-6 (t_d5c598c1)** — the
   `_already_applied` subject-skip now in `apply_patches.py:99-195`.
3. **Doctor row truth** — items 2-4 of REPORTING-TRUTH (RT-2 doctor CLI
   wiring, RT-3 gpu-clock-cap hosts=[], RT-4) are the known defects. This
   audit goes **beyond** them.

Also out of scope as new findings (previously reported):
- `apply_patches --check` hermes-agent ROOT resolver (fixed via homes ladder,
  module docstring; `docs/audit/hermes-home-joins.md` #2).
- Missing patch dir = ok:true quiet success (`docs/bootstrap-audit-1` F1;
  now fails loud at `apply_patches.py:143-150`).

## Method

What I read, what I ran, and what each finding's evidence is. Repro tests live
under this repo's `tests/` tree per the 13:1x audit-law directive, run with
`HSCC_STATE_DIR` sealed to a throwaway tmp dir and every real-subprocess path
stubbed + stub-call-asserted.

## Findings

### BD-1 — bootstrap's sparkrun patch-apply branch is a guaranteed WARN on every machine that has `~/sparkrun` — MEDIUM — CONFIRMED

- `hscc-bootstrap/bootstrap.sh:815-816` | `hscc-bootstrap/apply_patches.py:139-150` | `patches/MANIFEST.md:77-79`
- **What should happen:** a patch set documented as intentionally empty
  (`patches/MANIFEST.md:77-79` — "sparkrun/ — … **Empty — all sparkrun patches
  landed upstream**") must apply as a no-op. `apply_patches.py:152-154` codifies
  exactly that doctrine ("Intentionally empty patch set (patches landed
  upstream) — quiet success") — but that branch is unreachable from a git
  checkout: **git does not track empty directories**, so an intentionally-empty
  set always presents as a MISSING directory, which the branch above it
  (`:143-150`, the F1 fix) deliberately fails as an environment fault.
- **Business logic:** a per-set apply must not report "reported issues" for a
  state the repo documents as correct.
- **Mechanism:** `bootstrap.sh:815` runs
  `apply_patches.py --target "$HOME/sparkrun" --set sparkrun` whenever
  `~/sparkrun` exists. `apply_set` returns
  `{"ok": false, "error": "patch directory not found: …/patches/sparkrun"}` →
  exit 1 → `bootstrap.sh:816` prints
  `⚠ sparkrun patch apply reported issues` — on EVERY bootstrap run, on every
  machine with a sparkrun checkout, with nothing wrong anywhere.
- **Repro (reproduced):** `hscc-bootstrap/tests/test_audit_bootstrap_doctor_t_e154cfd7.py::test_bd1_sparkrun_set_apply_is_guaranteed_error`
  — `apply_set("sparkrun", tmp)` and `main(["--target", …, "--set", "sparkrun"])`
  both fail with the named error; plus the tracked-tree fact
  (`git ls-files patches/sparkrun` = 0 rows) proving the dir cannot exist in
  any checkout of this repo.

### BD-2 — the bare `apply_patches.py --check` "all sets" mode can never exit 0 — MEDIUM — CONFIRMED

- `hscc-bootstrap/apply_patches.py:9` (advertised usage "dry-run all sets")
  and `:289-310` (implementation)
- **What should happen:** either every set passes, or a documented-empty set
  cannot make the fleet-wide dry-run red. As written, both branches of the
  sparkrun leg are red: `~/sparkrun` absent → `{"ok": false, "error":
  "…/sparkrun not found"}` (`:306`); present → the BD-1 missing-dir error.
  `return 0 if all(v.get("ok") …)` can therefore never see a green sparkrun
  leg on any machine.
- **Business logic:** a fleet-wide check whose red is structural is never
  acted on — it trains the operator to greenlight a red gate. (The
  RELEASE-PLAN §2.0 pre-window gate escapes this only because it spells the
  per-set form `--check --target … --set hermes`; the bare form the script's
  own usage advertises is the broken one.)
- **Repro (reproduced):** `…::test_bd2_bare_check_never_exits_zero` — both
  branches driven with `SPARKRUN_DIR` relocated under tmp: rc==1 with
  "not found" when absent, rc==1 with "patch directory not found" when
  present-with-`.git`.

### BD-3 — "hermes patches applied" prints even when zero patches were applied — LOW — CONFIRMED

- `hscc-bootstrap/bootstrap.sh:813-814` discards the apply JSON
  (`>/dev/null 2>&1`) and renders ok purely from exit code. After the RT-6
  fix, a fully-patched checkout returns `ok:true, applied_count:0` (every
  patch `"skipped": "already in history"`, `apply_patches.py:181-182`) — and
  the stage still prints `✓ hermes patches applied`.
- **What should happen:** the line should distinguish `applied N` from
  `already applied (skipped)`, the same event/label discipline the
  REPORTING-TRUTH family applies everywhere else; a re-install that applies
  nothing printing "applied" erases the only visible signal that the carrier
  was ALREADY there (which is exactly the state the 0014 incident hid behind).
- **Repro (reproduced):** `…::test_bd3_reapply_is_ok_with_zero_applied` —
  hermetic synthetic one-patch set (tmp repos only): first apply
  `applied_count:1`, second apply `ok:true, applied_count:0` — i.e. the exact
  dict whose exit code line 814 renders as "applied".

### BD-4 — `hermes runtime pin` row accepts any tag that string-prefixes the pin — MEDIUM — CONFIRMED (reproduced with stub runner)

- `hscc-bootstrap/doctor_hermes_runtime.py:174` —
  `if not described.startswith(tag): return fail(...)`.
- **What should happen:** the row's whole meaning is "the runtime sits ON the
  pinned tag"; the matcher must be a tag match, not a string prefix. A
  checkout on tag `v1.0.20` (or any future tag beginning `v1.0.2`) describes
  as `v1.0.20-…`, which passes the pin `v1.0.2`: a row that should name a
  drifted runtime renders green.
- **Repro (reproduced):** `…::test_bd4_describe_prefix_collision_passes_pin` —
  `check_runtime_pin(_runner=stub)` with the stub returning
  `git describe` → `v1.0.20-3-g1234567` and a history containing every
  carrier subject: the row returns `ok:true`. No real subprocess is reached —
  the stub asserts every argv it received (no argv escapes to a binary).
- Today's pin (`runtime-versions.json`: `v1.0.2`) has no colliding
  upstream tag yet, so severity is about the matcher's latent class, not a
  live false green.

### BD-5 — a fresh carrier apply never reloads the running gateway, and no line says one is needed — MEDIUM — CONFIRMED (code trace, full-tree)

- `hscc-bootstrap/bootstrap.sh:809-820` applies commits into the LIVE hermes
  checkout, and the run's only restart is `restart_daemon.sh`
  (`bootstrap.sh:1099`) — which restarts **`com.hermes.hscc_daemon` only**
  (`restart_daemon.sh`: `HSCC_LAUNCHD_LABEL` default, no other label anywhere
  in the file). A running `ai.hermes.gateway` keeps executing
  pre-`git am` code — including `gateway/session_kanban.py`, which is
  precisely what carrier 0014 changes.
- **What should happen:** the daemon stage already states the law for
  HSCC's own code — "Restart the daemon so freshly-installed code is ALWAYS
  loaded… (observed live: an 8-day-old process running while the
  freshly-installed autodown loop sat unloaded — cost real debugging time
  twice)" (`bootstrap.sh:1092-1098`). The same law applies to the hermes
  runtime, which is patched by the `Install: hermes/sparkrun patches` stage;
  at minimum a fresh `applied_count>0` must print a named reload-required
  line. Nothing after line 814 mentions reloading anything
  (`grep -n 'gateway' bootstrap.sh` shows no reload in that stage).
- Severity MEDIUM, not critical: no data loss; the fleet runs the
  pre-patch carrier until the gateway next turns over (and the
  `hermes runtime pin` row goes green on subjects while the running process
  still lacks them — the row reads history, not the live process).

### BD-6 — the plist stage's reload instruction names a tool that cannot perform it — MEDIUM — CONFIRMED (code trace)

- `hscc-bootstrap/bootstrap.sh:888`:
  `✓ gateway plist HSCC env: RE-ASSERTED — reload the supervised gateway
  (restart_daemon.sh) to load it`.
- `restart_daemon.sh` handles exactly one job —
  `com.hermes.hscc_daemon` (`HSCC_LAUNCHD_LABEL` default; its launchd/systemd
  paths never name `ai.hermes.gateway`). An operator who follows the printed
  instruction restarts the wrong service and has every reason to believe the
  gateway reloaded its caps / memori-augment env.
- **What should happen:** name the verb that works — the doctor's row for the
  same artifact has it right: `launchctl kickstart -k gui/$UID/ai.hermes.gateway`
  (`doctor_hermes_runtime.py:325-327`, `GATEWAY_LAUNCHD_LABEL` `:65`).
- Also at `bootstrap.sh:876` ("asks for the supervised-gateway reload that
  restart_daemon.sh owns") — same misattribution.

### BD-7 — no-plist verdicts disagree between the stage and the row — LOW — UNVERIFIED (intent)

- `bootstrap.sh:886` renders a missing gateway plist as
  `✓ gateway plist: none installed (left absent)` (ok);
  `doctor_hermes_runtime.py:303-307` renders the same artifact
  `ok:false — no gateway plist at …`. One of the two is wrong; most likely
  the row is right for the fleet's supervised posture and the stage's ok-line
  is wrong for any machine the doctor covers. Not reproduced as a failure —
  flagged as an unresolved business-logic question: is an unsupervised
  gateway a supported posture? If yes, both must print ok; if no,
  bootstrap must not print ok.

## Verified-clean (what was read and found correct)

- **Stage ordering:** plugin-payload-first (`bootstrap.sh:274-317`, hard-dies
  on failure — "later stages depend on $PLUGINS"); review-skill fan-out after
  both profile-provisioning stages (`:597-603`, B1 law honoured — verified by
  line order 437/453 < 608); main-board after roles with the fail-closed
  hermes-not-started deferral (`:558-587`); venv-ladder before any `$PYBIN`
  use (`:33-53`); patches stage after the ladder; daemon last (`:1074-1105`).
- **Dry-run honesty:** every writing stage (all 27 verified) has an explicit
  `DRY_RUN` branch emitting `plan`; no write path was found without one.
- **Idempotence:** main-orchestrator name stored-never-overwritten
  (`:95,104-107`); serving.json kept unless `--force` (`:645-646`); autonomy
  / autodown seeded once (`:625,632`); triggers idempotent by rule id
  (`:943-951`); carrier re-apply skip-by-subject law (RT-6 fix) pinned by
  `test_apply_patches.py::test_check_green_when_set_already_applied`.
- **RT-3 sibling classes are closed:** `install_gpu_clock_cap.py:450-455`
  resolves empty hosts then fails named; `doctor_notifier_mask.py:224-226`
  and `doctor_node_recovery.py:414-417` fail loud on empty hosts; notifier
  ok-law counts ERRORs red (`doctor_notifier_mask.py:286`).
- **Writer/verifier derivation:** `_already_applied` (writer) and
  `check_runtime_pin` (verifier) share ONE subject derivation
  (`apply_patches.py:47-83`, `doctor_hermes_runtime.py:104-114`) — the
  drift-temptation they document is genuinely closed.

## Repro harness

`hscc-bootstrap/tests/test_audit_bootstrap_doctor_t_e154cfd7.py` (4 tests) —
this card's repros, per the 13:1x directive: inside the repo's tests tree in
this worktree; an autouse guard fails any test whose argv is not hermetic
git-over-tmp (`git ls-files` over this worktree is the one allowed
read-only exception), and the BD-4 row repro runs on a recording `_runner`
stub whose received argvs the test asserts. Nothing reaches
sparkrun/`:4000`/`~/.hscc`/launchctl/the live checkout. Run:

```bash
HSCC_STATE_DIR=$(mktemp -d) uv run --with pytest --with pyyaml \
  python -m pytest hscc-bootstrap/tests/test_audit_bootstrap_doctor_t_e154cfd7.py -q
# 4 passed in 0.21s
```

