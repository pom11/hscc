# hscc-bootstrap

The installer. A fresh `git clone ~/dev/hscc && hscc-bootstrap/bootstrap.sh`
turns an official Hermes + sparkrun machine into a fully-wired HSCC node.

## What it does (stages, in order)
1. **Prerequisites (doctor)** — `doctor.py` checks python / PyYAML / sparkrun +
   cluster / Hermes / NAS / disk and explains failures in plain language; a fatal
   miss hard-stops.
2. **Detect + Configure** — reads the cluster from `sparkrun cluster list`; picks
   orchestrator + recipe (defaults under `--yes`), asks the ONE main
   orchestrator name (`Main orchestrator name [general]:`, stored once in
   `~/.hscc/main-orchestrator.json` and never changed by a re-run); suggests a
   node-count template.
3. **Install: plugin files** — copies the plugin tree into `~/.hermes/plugins/`
   (backup-then-overwrite; `--no-backup` to overwrite in place). Drift is
   measured against an install record the pass itself writes per destination
   (`.hscc-install-record.json` at the plugins root): a deployed file that
   differs from what the installer LAST wrote is an operator patch — preserved
   to `plugins-backups/<entry>.drifted.bak-<ts>/` and flagged loudly with a
   per-file places count, never silently overwritten, never auto-merged. A
   plain version bump over an unedited tree is therefore SILENT. The first
   upgrade that finds no record keeps differing files, prints one plain
   "first upgrade" line naming the real folders, and exits 0 — nothing is
   lost, nothing is blamed. `--force` opts in to a silent overwrite
   (GAP-E-1, record law t_f1b0abf8). The repo is the
   source of truth; the runtime is a copy. Hard-stops on copy failure.
3b. **Install: hscc CLI entry point** — installs `hscc-cli` INTO the Hermes venv
   (`install_cli.py`) so the console script's shebang points at the Hermes venv
   BY CONSTRUCTION. The `hscc` CLI reads `hermes_cli`/`hermes_state` (Hermes-venv
   only) and needs the venv's Local Network (TCC) grant, so a p313 shebang
   silently degrades `project chat/sessions` and `hscc check`. Idempotent:
   verifies the shebang each run and force-repairs on drift; reports what it
   changed. `--skip-cli` to opt out. Hard-stops on failure.
3c. **Install: git hooks (public-repo address guard)** — `install_hooks.py`
   points `core.hooksPath` at the repo's committed `.githooks/` so the address
   guard runs at **commit time**, not only under pytest (plain `.git/hooks` is
   not cloned, so it cannot be the mechanism). Writes to the COMMON git config,
   so every linked worktree — the dispatcher's worker worktrees included — is
   armed by ONE install. Idempotent (`verified` on re-run; repairs a missing exec
   bit; `skipped`, never faked, for a non-checkout or a hookless revision).
   Non-fatal: a skipped/failed stage warns that the guard is INACTIVE.
4. **Install: skills / role profiles / ~/.hscc + serving.json**.
4a. **Install: main orchestrator board** — creates the board named by the
   stored main-orchestrator identity (default `general`) and makes it the
   kanban **current** board, so cards created without an explicit `board=` land
   there instead of on whichever project board was switched to last.
   `hermes kanban boards create` is idempotent and the switch is the same
   pointer write the CLI makes; the legacy `default` board keeps its cards.
   The doctor row kanban current board (main orchestrator) warns (never
   fatal) on drift with the one-line `hermes kanban boards switch <name>` fix.
4a1. **Install: orchpad package in Hermes environments** —
   `ensure_orchpad.py --apply` ships the pinned orchpad (`--no-deps`) to every
   live Hermes interpreter: the environment the launcher runs, each other managed
   `$HERMES_HOME/installs/*/environments/*/venv` (Hermes's own test installs
   are skipped) and the runtime venv. The
   gateway and the chats load orchpad from those environments, not from the
   command-line venv, so an environment **older than the pin is upgraded to
   it** — a pin bump reaches the chats on the next bootstrap (never a
   downgrade, never a user's local/editable checkout, and an environment
   whose version cannot be read is only reported, never installed over). The
   line names what happened (`N/M environment(s) current; K updated from
   <version>`); after an update it adds that running chats pick up the new
   version on the next gateway restart — nothing is restarted here.
   Non-fatal: a failed install warns, same posture as the memori stage.
4a2. **Install: orchpad (orchestrator pads)** — `install_orchpad.py --apply`
   installs the pinned orchpad into the Hermes venv, runs its `orchpad-hermes`
   plugin installer on the main orchestrator and every `<project>-orch`
   profile, and appends `orchpad` to each of those profiles' own
   `plugins.enabled`. **A user may have installed orchpad before hscc** and
   this stage must not break that: a standalone install (pipx, `uv tool`,
   another venv) is never touched; in the Hermes venv a version at or above the
   pin is left as it is (no downgrade), a local/editable checkout is left alone
   whatever its version (`user-managed`), and only a missing or older regular
   install is installed/upgraded to the pin. Existing `plugins.enabled` entries
   and the user's pads are kept. `--skip-orchpad-package` never pip-installs
   (the venv is shared and real; the isolated-install tests use it) and
   reports the profiles `skipped` when no orchpad is there. Non-fatal.
4b. **Install: snap firmware-notifier mask (log-churn quarantine)** —
   `install_notifier_mask.py` masks snap firmware-updater's crash-looping desktop
   notifier **and the timer that starts it** for the desktop user on every
   **cluster node** — the hosts `sparkrun cluster list` resolves, whatever that
   list is today; HSCC keeps no host inventory of its own and never touches a
   node outside the resolved cluster. MASK, not disable: the unit is `static`
   (no `[Install]` section), so `disable` cannot affect it, while a mask
   symlinks the unit to `/dev/null` and survives snap refreshes and reboots.
   Unprivileged by construction — the mask lives in the user's own
   `~/.config/systemd/user/` and there is no `sudo` in the module or the
   generated script. Idempotent (already-masked → no-op, zero new `systemctl`
   calls), the default is a read-only plan (`--dry-run` names it explicitly),
   only `--apply` writes, and every mask is confirmed by reading the state back
   from the node. **The firmware-updater snap itself is
   untouched** — `fwupd` updates stay wanted and operator-run. Non-fatal
   (`--skip-node-recovery` to opt out of the node-recovery stages;
   `node_recovery: {firmware_notifier_mask: false}` in `~/.hscc/cluster.json`
   opts out of this one). The bootstrap doctor (`doctor.py`) has its own check
   (`snap firmware-notifier mask (node-recovery)`) that reads the mask back per
   node and goes red if it is gone, so a vanished mask cannot masquerade as
   protection.
4c. **Install: GPU clock cap** — `install_gpu_clock_cap.py` installs a systemd
   oneshot unit (`/etc/systemd/system/hscc-gpu-clock-cap.service`) on every node
   that runs `nvidia-smi -lgc 0,<cap>` at boot (default **2200 MHz**; undo
   `nvidia-smi -rgc`). Applies live, no model restart. A two-Spark sweep
   measured 99.6 % overall throughput (decode 100 %, uncached prefill 95 %) for
   -32 % GPU power and ~-5 C. `sudo -n` on the node, sparkrun transport,
   read-back verified (unit present with the wanted value + enabled + active +
   SM clock at or under the cap). Set the value with
   `node_recovery: {gpu_clock_cap_mhz: 1900}` or turn it off with `false` in
   `~/.hscc/cluster.json` (off does not remove an installed cap — run
   `install_gpu_clock_cap.py --uninstall --apply --hosts ...`). The default is
   a read-only plan; only `--apply` writes. Doctor check:
   `GPU clock cap (node-recovery)`.
4d. **Install: node clock guard** — `install_node_clock_guard.py` applies
   ONLY on nodes whose GPU name (`nvidia-smi`) contains **GB10**; any other
   name, or no GPU name at all, reports `not needed` and is left completely
   untouched (the gate is the node script's own first step in every mutating
   mode). On a GB10 node it keeps the node clock source deterministic:
   **chrony owns system time** (installed,
   enabled, active), `systemd-timesyncd` is **disabled and masked** (a merely
   disabled timesyncd is D-Bus-activatable), and **no active `rtcsync`
   directive survives** in the chrony conf — on GB10 a kernel write to the
   hardware clock may hang the power controller and leave the GPU stuck at
   500-850 MHz (NVIDIA has not published the cause). Detection is a scan of
   the effective conf, not a byte-compare
   against our files: a node guarded **by hand** scans clean and is a
   zero-write, zero-mutation no-op (that is the fleet's current state). The
   managed drop-in `/etc/chrony/conf.d/99-hscc-clock-guard.conf` (comment-only,
   states the `# rtcsync` opt-out and why) lands only when the pass actually
   changes something. `sudo -n` on the node, sparkrun transport, read-back
   verified. Default is a read-only plan; only `--apply` writes. Opt-out
   `node_recovery: {clock_guard: false}` in `~/.hscc/cluster.json` (off does
   NOT undo an applied guard). **Rollback**: `install_node_clock_guard.py
   --uninstall --apply --hosts ...` — removes the drop-in, unmasks and
   re-enables timesyncd, disables chrony; rtcsync comment lines stay
   commented by design (a stopped chrony never reads them). Doctor check:
   `node clock guard (node-recovery)`.
4e. **Install: gateway launchd plist invariants** — `ensure_gateway_plist.py`
   re-checks the three things HSCC depends on in the gateway's launchd job
   definition: the unscoped `ai.hermes.gateway` Label that every supervisor
   transport and restart hint names, a runtime-venv `ProgramArguments`, and the
   HSCC `EnvironmentVariables` block the gateway's children inherit. Hermes
   reports this job's service definition stale, and its fix hint is a regen —
   measured to damage all three surfaces
   (`docs/RELEASE-PLAN-hermes-1.0-deps.md` §7(e)) — so the invariants are
   re-checked on every bootstrap instead of living in one operator's memory.
   **This stage is read-only**: it reports drift and writes nothing. The repair
   needs an explicit `python3 hscc-bootstrap/ensure_gateway_plist.py --apply`
   by hand, and even then a plist edit only reaches the running job on an
   operator reload — the module never touches the service manager. An absent
   memori-augment value is reported, never invented: it is a routing decision.
5. **Install: hermes/sparkrun patches** — reapplies the curated upstream patches
   (`apply_patches.py`) so the kanban review + resume hooks land on official
   hermes. `--check`-gated + non-fatal; `--skip-patches` to opt out.
6. **Install: enable plugins + toolsets** — `enable_plugins.py` wires
   `plugins.enabled`, `toolsets`, kanban routing (`default_assignee`,
   `auto_review` reviewer pairing, `failure_limit=3`), delegation → the worker
   proxy `:4000`, compaction → `:4000` (off the orchestrator), and a fallback
   provider. Idempotent: fills empty fields, preserves operator choices.
7. **Install: SOUL + ops personality** — `install_soul.py` writes the topology-free
   HSCC identity + doc-driven/review-gate guidance (sentinel-managed blocks).
8. **Install: daemon** — launchd (macOS) / systemd --user (Linux); resolves a
   real python (venv-preferred), so it won't respawn-loop on Homebrew-only hosts.
   Then **restarts** the daemon via `restart_daemon.sh` so freshly-installed code
   is ALWAYS loaded (the setup script leaves an already-running daemon alone).
   With the service loaded that restart goes through the supervisor — `launchctl
   kickstart -k` on macOS, `systemctl --user restart` on Linux — the only restart
   that keeps the service's interpreter and supervisor, and the PID is verified
   from the supervisor itself; a failed restart warns, never aborts. The daemon
   also owns the main orchestrator's four default wake-ups (health / sweep /
   memory / settings), delivered through `hscc orch inject --mode auto` into the
   same running session; list and edit them with `hscc main wakeups`.

## Files
| File | Role |
|------|------|
| `bootstrap.sh` | the installer script |
| `doctor.py` | preflight checks; the feature rows it runs come from its `FEATURE_CHECK_ROWS` registry (one entry per row), not from code in `run_doctor()` |
| `doctor_rows.py` | the machinery behind that registry: a `FeatureCheckRow` record (key, seam keyword, the hooks that build its verdict, the per-row context it reads), the shared five-field `Check` adapter, and `render_rows()` which resolves each hook on the doctor module **per call** so the row suites can patch them. Adding a doctor row = one entry in `doctor.py::FEATURE_CHECK_ROWS`; see `docs/design/doctor-row-registry-t_32a06db9.md` |
| `doctor_node_recovery.py` | the doctor's per-node node-recovery check (watchdog armed + panic sysctls in sync), read-only over sparkrun ssh; reuses `hscc-cluster/node_recovery.py` + `install_autoreboot.py` as its single source of truth |
| `doctor_role_soul.py` | the doctor's role-SOUL identity check (each worker SOUL's `## Role:` header vs its profile dir name and its spec, any heading `compose_soul()` cannot emit, and — since t_5b362400 — the CONTENT loss list: live lines a positional compose-vs-live diff shows `generate` would delete, with sandbox identifiers masked). Bridge only — the audit lives in `hscc-roles/role_soul_check.py`, which owns `PROFILES_DIR`/`ROLES_DIR`/`compose_soul`; read-only, WARNING-severity, honest ERROR when the hscc-roles sibling is absent |
| `doctor_hermes_runtime.py` | the doctor's runtime check group (t_ca46414d, three registry rows): the runtime checkout sits on the `runtime-versions.json` pinned tag with every `patches/hermes/` carrier subject above it; `import memori.embeddings` probed in EVERY managed env **and** the runtime `hermes-agent/venv` (the gap `ensure_memori_sdk`'s glob leaves); the gateway launchd plist still carries the HSCC env block (caps + memori augment pair). Read-only; every default target is operator state, so each check refuses under pytest unless its probes are injected |
| `detect.py` | parse `sparkrun cluster list` |
| `install_payload.py` | copy repo → runtime (backup/drift-guard/exclude tests); drift = a deployed file differing from the install record (`.hscc-install-record.json`), so a plain upgrade is silent; operator edits are preserved to `plugins-backups/*.drifted.bak-*` + flagged once per file with a places count (`--report-drift` renders the text), `--force` overwrites silently |
| `install_cli.py` | durable `hscc` CLI entry-point install (into Hermes venv) — shebang correct by construction, verify/repair on drift |
| `enable_plugins.py` | idempotent config wiring |
| `install_soul.py` | SOUL + ops personality (sentinel blocks) |
| `serving_gen.py` | build serving.json from the detected cluster |
| `suggest_template.py` | suggest a node-count template |
| `apply_patches.py` | reapply the WS8 upstream patch set (see `../patches/`) |
| `restart_daemon.sh` | restart the daemon the supervised way — `launchctl kickstart -k` (macOS) / `systemctl --user restart` (Linux) when the service is loaded (PID verified from the supervisor, never the pid file), `hscc stop`/`hscc start` only when no service is loaded — and refuse to start a second loop beside an unsupervised daemon |

## Flags
`--yes` non-interactive · `--dry-run` print every planned write, perform none ·
`--force` regenerate serving.json AND overwrite operator-drifted plugin files
without the preserve-and-flag ceremony (GAP-E-1) · `--no-backup` ·
`--skip-skills|--skip-roles|--skip-daemon|--skip-patches|--skip-cli` ·
`--skip-node-recovery` · `--skip-orchpad-package` (never pip-install orchpad
into the shared Hermes venv).

## Running from a brew libexec tree (t_bc5a3fee, real layout pinned t_0f5616fd)

The homebrew-hscc tap installs the release tree at the version-STABLE path
`<prefix>/Cellar/hscc/<ver>/libexec/hscc/` and puts `hscc` on PATH through brew
itself. `bootstrap.sh` is location-relative (`BOOT_DIR`/`REPO_ROOT` from
`BASH_SOURCE`), so the payload stages work unchanged from that tree. Two
behaviours differ there:

* **CLI shim stage is skipped.** `install_cli.py` would write a second `hscc`
  console script into the Hermes venv, shadowing (or being shadowed by) the
  brew-owned one — surprising and invisible to `brew`. The skip prints why.
* **Detection** is a marker file `.hscc-brew-libexec` at the extracted tree
  root when one exists, with a path-shape fallback (`*/Cellar/*` or
  `*/libexec/hscc-*`) for taps that ship without it. The SHIPPED formula drops
  no marker and its payload dir is not named `hscc-*`, so on a real keg the skip
  rests on `*/Cellar/*` — pinned by the shipped-keg cases in
  `tests/test_bootstrap_dry_run.py`.

`hscc bootstrap [flags]` reaches the same script from any layout: the verb
resolves `bootstrap.sh` as a sibling of the resolved package dir (repo
checkout / in-tree copy), else under `$HERMES_HOME/plugins`, else by walking
ancestors for `libexec/hscc/` (the shipped tap) or `libexec/hscc-*/` (a
versioned tree; the brew venv case). `HSCC_BOOTSTRAP_SH`
overrides the lookup outright.

## Tests
`tests/` — 467 tests collected (verified 2026-10-23 against this tree; re-count
with `python -m pytest tests/ --collect-only -q`) incl. an end-to-end
stage-sequence test, the daemon-restart helper tests, and
`tests/test_bootstrap_dry_run.py` — fabricated brew-libexec trees proving `--dry-run`
writes nothing and the brew shim-skip fires (marker + path heuristic).
`python -m pytest tests/ -q`.
