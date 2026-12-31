#!/bin/bash
# HSCC Bootstrap — preflight-gated, topology-detecting installer.
#   1. Prereq gate: sparkrun cluster configured + Hermes present (hard stop).
#   2. Detect cluster (nodes/user/NAS) from sparkrun.
#   3. Minimal interview (orchestrator node, recipe) — defaults + --yes.
#   4. Install: skills, role profiles, ~/.hscc + serving.json, daemon.
# No vLLM model provisioning. Idempotent.
# Works from ANY source root: a git checkout, the deployed plugins copy, or a
# brew libexec tree (the homebrew-hscc tap installs it at
# <prefix>/Cellar/hscc/<ver>/libexec/hscc — version-stable, no marker file).
# From a brew tree the CLI-shim stage is SKIPPED (brew owns `hscc` on PATH);
# `--dry-run` prints every planned write and performs none. Reachable as
# `hscc bootstrap [flags]` — flags pass through (t_bc5a3fee).
set -uo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HSCC_DIR="${HSCC_DIR:-$HOME/.hscc}"
PLUGINS="$HERMES_HOME/plugins"
RECIPES_DIR="${RECIPES_DIR:-$HOME/.sparkrun-local/recipes}"
BOOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$BOOT_DIR/.." && pwd)"
# ── the Hermes venv python (t_314eb13c) ─────────────────────────────────────
# HERMES_HOME is NOT the Hermes root: Hermes exports it as <root>/profiles/<name>
# for every profile session, and `hermes-agent` (where the venv lives) sits at
# the ROOT. The old one-line join `$HERMES_HOME/hermes-agent/venv/bin/python`
# therefore resolved a nonexistent path from any profile session and fell
# through to a brew `python3` — after which the CLI-shim stage below ran
# `install_cli.py "$PYBIN"` and installed the `hscc` shim into BREW python
# instead of the Hermes venv. Same bug class the API launchd unit had.
# Ladder: exported home → profiles-grandparent root → ~/.hermes → PATH.
# $PLUGINS deliberately KEEPS the raw (possibly profile-scoped) HERMES_HOME:
# Hermes scans get_hermes_home()/plugins, i.e. the profile's own plugins dir.
PYBIN=""
for _cand in "${HERMES_HOME:-}" "$HOME/.hermes"; do
  [ -n "$_cand" ] || continue
  for _py in "$_cand/hermes-agent/venv/bin/python3" "$_cand/hermes-agent/venv/bin/python"; do
    [ -x "$_py" ] || continue
    PYBIN="$_py"; break 2
  done
  [ -n "$PYBIN" ] && break
  # walk a profile-scoped home up to its root before trying the default
  _parent="$(basename "$(dirname "$_cand")" 2>/dev/null)"
  if [ "$_parent" = "profiles" ]; then
    _root="$(dirname "$(dirname "$_cand")")"
    for _py in "$_root/hermes-agent/venv/bin/python3" "$_root/hermes-agent/venv/bin/python"; do
      [ -x "$_py" ] || continue
      PYBIN="$_py"; break 2
    done
  fi
  [ -n "$PYBIN" ] && break
done
unset _cand _py _parent _root 2>/dev/null || true
[ -n "$PYBIN" ] || PYBIN="$(command -v python3 || echo python3)"

ASSUME_YES=false; FORCE=false; NO_BACKUP=false; DRY_RUN=false
SKIP_SKILLS=false; SKIP_ROLES=false; SKIP_DAEMON=false; SKIP_PATCHES=false; SKIP_CLI=false
SKIP_ORCHPAD_PACKAGE=false
SKIP_NODE_RECOVERY=false
for a in "$@"; do case "$a" in
  --yes|-y) ASSUME_YES=true ;;
  --dry-run) DRY_RUN=true ;;
  --force) FORCE=true ;;
  --no-backup) NO_BACKUP=true ;;
  --skip-skills) SKIP_SKILLS=true ;;
  --skip-roles) SKIP_ROLES=true ;;
  --skip-daemon) SKIP_DAEMON=true ;;
  --skip-patches) SKIP_PATCHES=true ;;
  --skip-cli) SKIP_CLI=true ;;
  --skip-node-recovery) SKIP_NODE_RECOVERY=true ;;
  --skip-orchpad-package) SKIP_ORCHPAD_PACKAGE=true ;;
  --help|-h) echo "Usage: hscc-bootstrap [--yes] [--dry-run] [--force] [--no-backup] [--skip-skills|--skip-roles|--skip-daemon|--skip-patches|--skip-cli|--skip-node-recovery|--skip-orchpad-package]"; echo "  --dry-run: print every planned write (skills, role profiles, main orchestrator board, ~/.hscc state + serving.json, plugins payload, node hardware watchdog, daemon, CLI shim) and perform NONE."; echo "  --skip-node-recovery: do not touch ANY fleet node (panic-to-reboot sysctls, hardware watchdog; the isolated-install tests use it; the fleet apply is an operator/orchestrator action)."; echo "  --skip-orchpad-package: never pip-install orchpad into the Hermes venv (shared, real); the plugin step still runs from an orchpad already there. Exports HSCC_ORCHPAD_NO_PACKAGE=1 for the whole run so in-process stages refuse venv writes too. The isolated-install tests use it."; exit 0 ;;
  *) echo "Unknown option: $a" >&2; exit 1 ;;
esac; done

# Run-level no-package marker (t_30054776): #997's queue gate proved the CLI
# flag alone does NOT reach the pip-install that leaked — the
# `hscc.py orch-all` stage below provisions orchestrators IN PROCESS
# (orchestrators.ensure_orchestrator -> _ensure_orchpad ->
# install_orchpad.ensure_profile), and that path never saw the flag, so it
# pip-installed the new PIN into the shared venv mid-test. Exporting the
# decision to the whole run is the one seam every current and future
# in-process child inherits; install_orchpad.py refuses to pip-install while
# it is set and the target venv resolves outside this run's HERMES_HOME.
if $SKIP_ORCHPAD_PACKAGE; then export HSCC_ORCHPAD_NO_PACKAGE=1; fi

say()  { echo "  $1"; }
ok()   { echo "  ✓ $1"; }
warn() { echo "  ⚠ $1"; }
die()  { echo "  ✗ $1" >&2; exit 1; }
hdr()  { echo; echo "━━━ $1 ━━━"; }
plan() { echo "  → plan: $1"; }

# ── main orchestrator name (t_c6eccd49) ─────────────────────────────────────
# ONE name, stored once in ~/.hscc/main-orchestrator.json and resolved by
# hscc-roles/main_orch.py everywhere. Re-running bootstrap NEVER changes a
# stored name; the question is asked only when none is stored. Tests extract
# this function verbatim (keep it self-contained: BOOT_DIR, PYBIN, HSCC_DIR,
# HERMES_HOME, ASSUME_YES, DRY_RUN, say/ok/warn/plan/die).
ask_main_orch_name() {
  local _helper _stored _name _in _why
  _helper="$BOOT_DIR/../hscc-roles/main_orch.py"
  _stored="$(HSCC_DIR="$HSCC_DIR" HERMES_HOME="${HERMES_HOME:-}" \
    "$PYBIN" "$_helper" stored 2>/dev/null || true)"
  if [ -n "$_stored" ]; then
    MAIN_ORCH_NAME="$_stored"
    ok "main orchestrator: $MAIN_ORCH_NAME (stored)"
    return 0
  fi
  _name="general"
  if ! $ASSUME_YES; then
    while :; do
      read -rp "  Main orchestrator name [general]: " _in || _in=""
      [ -n "${_in:-}" ] && _name="$_in"
      if _why="$(HSCC_DIR="$HSCC_DIR" HERMES_HOME="${HERMES_HOME:-}" \
          "$PYBIN" "$_helper" validate "$_name" 2>&1)"; then
        break
      fi
      warn "invalid main orchestrator name: $_why"
      _name="general"
    done
  fi
  _why="$(HSCC_DIR="$HSCC_DIR" HERMES_HOME="${HERMES_HOME:-}" \
    "$PYBIN" "$_helper" validate "$_name" 2>&1)" \
    || die "invalid main orchestrator name: $_why"
  MAIN_ORCH_NAME="$_name"
  if $DRY_RUN; then
    plan "write $HSCC_DIR/main-orchestrator.json (main orchestrator name=$MAIN_ORCH_NAME)"
  else
    _stored="$(HSCC_DIR="$HSCC_DIR" HERMES_HOME="${HERMES_HOME:-}" \
      "$PYBIN" "$_helper" store "$MAIN_ORCH_NAME" 2>&1)" \
      || die "could not store main orchestrator name: $_stored"
    ok "main orchestrator: $MAIN_ORCH_NAME"
  fi
}

# ── main orchestrator pane (M4, t_d6dee427) ────────────────────────────────
# `hscc main start` ensures exactly one tmux pane runs the main orchestrator's
# REPL (window named after the profile; a running pane is reused; no other
# pane/window is ever killed). Bootstrap never starts a tmux server itself: with
# no server it prints how to start the pane later. Self-contained for tests
# (PYBIN, PLUGINS, HSCC_DIR, HERMES_HOME, DRY_RUN, SKIP_ROLES, MAIN_ORCH_NAME,
# say/ok/warn/plan).
start_main_orchestrator() {
  local _name _hscc _out _rc
  _name="${MAIN_ORCH_NAME:-general}"
  if $SKIP_ROLES; then
    warn "main orchestrator pane: skipped (--skip-roles)"
    return 0
  fi
  if $DRY_RUN; then
    plan "main orchestrator pane: hscc main start (one tmux pane; window named $_name; reuses a running pane)"
    return 0
  fi
  if ! command -v tmux >/dev/null 2>&1 || ! tmux list-sessions >/dev/null 2>&1; then
    warn "main orchestrator pane: no tmux server — start it later: hscc main start"
    say "  (hscc main start creates a detached tmux session named $_name)"
    return 0
  fi
  _hscc="$(dirname "$PYBIN")/hscc"
  if [ -x "$_hscc" ]; then
    _out=$(HERMES_HOME="${HERMES_HOME:-}" HSCC_DIR="$HSCC_DIR" \
      "$_hscc" main start 2>&1)
  elif command -v hscc >/dev/null 2>&1; then
    _out=$(HERMES_HOME="${HERMES_HOME:-}" HSCC_DIR="$HSCC_DIR" \
      hscc main start 2>&1)
  else
    _out=$(PYTHONPATH="$PLUGINS${PYTHONPATH:+:$PYTHONPATH}" \
      HERMES_HOME="${HERMES_HOME:-}" HSCC_DIR="$HSCC_DIR" \
      "$PYBIN" -m hscc_daemon.hscc main start 2>&1)
  fi
  _rc=$?
  if [ $_rc -eq 0 ]; then
    ok "main orchestrator pane: $_out"
  else
    warn "main orchestrator pane not started: $_out"
    warn "  fix: hscc main start"
  fi
}

# ── brew libexec detection (t_bc5a3fee) ─────────────────────────────────────
# The brew tap (homebrew-hscc) extracts the release tarball under
# <prefix>/libexec/hscc-<ver>/ and puts `hscc` on PATH through brew itself.
# Primary signal: the marker file the tap writes at the extracted tree root
# (explicit, survives any prefix relocation). Fallback: the path shapes the
# tap uses (Cellar/…, or a libexec/hscc-* dir) for taps that ship without
# the marker. Effect: the CLI-shim stage below is SKIPPED — brew already
# owns `hscc` on PATH, and writing a shim into the Hermes venv would shadow
# it with a second, surprising entry point. Non-brew trees are unaffected.
HSCC_BREW_LIBEXEC=""
if [ -f "$REPO_ROOT/.hscc-brew-libexec" ]; then
  HSCC_BREW_LIBEXEC="$REPO_ROOT"
else
  case "$REPO_ROOT" in
    */Cellar/*|*/libexec/hscc-*) HSCC_BREW_LIBEXEC="$REPO_ROOT" ;;
  esac
fi

if $DRY_RUN; then
  echo "DRY RUN — every planned write is printed with a '→ plan:' marker; NONE is performed."
  [ -n "$HSCC_BREW_LIBEXEC" ] && say "brew libexec tree detected: $HSCC_BREW_LIBEXEC (CLI shim stage will be skipped)"
fi

# ── Stage 1: prerequisites (preflight doctor, hard gate) ────────────────────
hdr "Prerequisites (doctor)"
# The doctor checks python/pyyaml/sparkrun/cluster/Hermes/disk/gateway and
# explains any failure in plain language. It exits non-zero on a FATAL miss, so
# a half-configured machine stops here instead of failing deep in a later stage.
"$PYBIN" "$BOOT_DIR/doctor.py" || die "preflight failed — fix the items above, then re-run."
CLUSTER_JSON="$("$PYBIN" "$BOOT_DIR/detect.py" 2>/dev/null || echo null)"
[ "$CLUSTER_JSON" != "null" ] || die "No sparkrun cluster configured. Run: sparkrun cluster add <name> <hosts...>"

# ── Stage 2: detect ────────────────────────────────────────────────────────
hdr "Detected cluster"
HOSTS="$(echo "$CLUSTER_JSON" | "$PYBIN" -c 'import sys,json;print(" ".join(json.load(sys.stdin)["hosts"]))')"
NAS="$(echo "$CLUSTER_JSON" | "$PYBIN" -c 'import sys,json;print(json.load(sys.stdin).get("nas") or "")')"
CLUSTER_NAME="$(echo "$CLUSTER_JSON" | "$PYBIN" -c 'import sys,json;print(json.load(sys.stdin)["name"])')"
read -ra HOST_ARR <<< "$HOSTS"
# node_recovery.py takes a comma-separated host list (argv, never shell-eval'd);
# $HOSTS stays space-separated for everything else here.
HOSTS_CSV="$(printf '%s,' "${HOST_ARR[@]}")"; HOSTS_CSV="${HOSTS_CSV%,}"
say "cluster: $CLUSTER_NAME"
say "nodes:   $HOSTS"
say "NAS:     ${NAS:-<none>}"

# ── Stage 3: interview (minimal; defaults under --yes) ─────────────────────
hdr "Configuration"
ORCH="${HOST_ARR[0]}"
# default orchestrator = a host already serving a model, else first host
for h in "${HOST_ARR[@]}"; do
  if curl -s --max-time 4 "http://$h:8000/v1/models" -o /dev/null -w '%{http_code}' 2>/dev/null | grep -q 200; then ORCH="$h"; break; fi
done
if ! $ASSUME_YES && [ "${#HOST_ARR[@]}" -gt 1 ]; then
  read -rp "  Orchestrator node [$ORCH]: " _in; [ -n "${_in:-}" ] && ORCH="$_in"
fi
ok "orchestrator: $ORCH"

# Main orchestrator name: asked once (only when none is stored), persisted in
# ~/.hscc. --yes takes the stored name or "general"; --dry-run only plans.
ask_main_orch_name

# recipe: sole recipe auto, else pick.
# (read loop, not mapfile — macOS ships Bash 3.2 which lacks mapfile.)
RECIPES=()
while IFS= read -r _line; do
  [ -n "$_line" ] && RECIPES+=("$_line")
done < <("$PYBIN" -c "import sys;sys.path.insert(0,'$BOOT_DIR');import detect;print('\n'.join(detect.list_recipes('$RECIPES_DIR')))")
RECIPE=""
if [ "${#RECIPES[@]}" -eq 1 ]; then RECIPE="${RECIPES[0]}"
elif [ "${#RECIPES[@]}" -gt 1 ]; then
  if $ASSUME_YES; then RECIPE="${RECIPES[0]}"; else
    echo "  recipes:"; for i in "${!RECIPES[@]}"; do echo "    [$i] ${RECIPES[$i]}"; done
    read -rp "  Recipe index [0]: " _ri; RECIPE="${RECIPES[${_ri:-0}]}"
  fi
fi
if [ -n "$RECIPE" ]; then
  MODEL="$("$PYBIN" -c "import sys;sys.path.insert(0,'$BOOT_DIR');import detect;print(detect.recipe_model('$RECIPE') or '')")"
  ok "recipe: $RECIPE"
  ok "model:  ${MODEL:-<unknown>}"
else
  warn "no recipes found in $RECIPES_DIR — serving.json model will be blank"
  MODEL=""
fi

# Suggest a cluster template matching the detected host count (suggestion only;
# the operator applies it explicitly).
SUGGEST=$("$PYBIN" -c "import sys;sys.path.insert(0,'$BOOT_DIR');import suggest_template as s;print(s.pick_template(${#HOST_ARR[@]}) or '')" 2>/dev/null)
[ -n "$SUGGEST" ] && say "template: $SUGGEST (apply: hscc template apply $SUGGEST --confirm)"

# ── Stage 3b: upgrading? (NESTED 13b t_cc341c35 + 13c t_076869d2 — REPORT-ONLY)
# Design docs/design/2026-12-24-nested-projects.md (Upgrading): an upgrade is
# `brew upgrade hscc` (or `git pull`) + `hscc bootstrap --yes`, and bootstrap
# "states the version it needs and the version it found" and "does not move a
# Hermes checkout that has local commits or edits". This stage says the whole
# truth about the machine BEFORE the first Stage-4 write: fresh vs upgrade
# (registry presence), the pinned Hermes version vs the runtime checkout, the
# config keys Stage 4 may set, the opt-in + rollback lines.
# 13c ruling: this stage NEVER ends the run. Every finding — a different
# version, local commits, edits, a missing pin, a non-git checkout — is one
# WARN line with its fix, printed by the module, and the run continues
# exactly as it did before this stage existed: bootstrap does not move the
# checkout at all, and the stages that write carry their own refusals. A
# fault INSIDE the report is a WARN here too — an install that works today
# must not die on a report. There is no branch out of here that skips
# Stage 4; a run that installs nothing must never be green (pinned by
# test_bootstrap_upgrade_stage.py). The report itself is
# upgrade_report.py's alone — bootstrap keeps zero git logic.
hdr "Upgrading (report only — nothing written yet)"
if $DRY_RUN; then
  plan "upgrade report: $BOOT_DIR/upgrade_report.py — state, Hermes pin vs checkout, config keys, opt-in + rollback lines (a real run READS git only and writes NOTHING)"
else
  "$PYBIN" "$BOOT_DIR/upgrade_report.py"
  UP_RC=$?
  [ "$UP_RC" -eq 0 ] || say "WARN — upgrade report failed (rc=$UP_RC) — the run continues; re-run \`$PYBIN $BOOT_DIR/upgrade_report.py\` for the traceback"
fi

# ── Stage 4: install ───────────────────────────────────────────────────────
hdr "Install: plugin files"
# Copy the plugin tree from the work repo into the Hermes runtime dir
# (backup-then-overwrite; --no-backup overwrites in place). Skipped
# automatically when the repo IS the runtime dir (old in-place layout). All
# later stages run from $PLUGINS/... so this must come first.
if $DRY_RUN; then
  plan "copy plugin payload: $REPO_ROOT → $PLUGINS (install_payload.py; backup-then-overwrite$($NO_BACKUP && echo ', no backup'))"
elif [ "$REPO_ROOT" -ef "$PLUGINS" ]; then
  warn "repo is the runtime dir ($PLUGINS) — skipping plugin copy (in-place layout)"
else
  COPY_FLAG=""; $NO_BACKUP && COPY_FLAG="--no-backup"
  # GAP-E-1: --force also means "overwrite operator-drifted plugin files
  # without the preserve-and-flag ceremony". Without it, install_payload.py
  # preserves every deployed file that differs from what it LAST INSTALLED
  # into plugins-backups/<entry>.drifted.bak-<ts>/ and exits 3 to flag it
  # (BOOTSTRAP-DRIFT t_f1b0abf8: a plain version bump is no longer drift).
  $FORCE && COPY_FLAG="$COPY_FLAG --force"
  # The copy is the FOUNDATION — every later stage runs from $PLUGINS/... A failed
  # copy cascades into a half-wired install, so surface the error and HARD-STOP
  # here rather than degrading to a yellow warning (H3). stderr is shown, not
  # swallowed. rc 3 is NOT a failure: the install succeeded and drifted operator
  # files were preserved + reported — it must surface as a loud warning.
  COPY_RC=0
  COPY=$(REPO_ROOT="$REPO_ROOT" PLUGINS="$PLUGINS" HSCC_DIR="$HSCC_DIR" "$PYBIN" "$BOOT_DIR/install_payload.py" $COPY_FLAG) || COPY_RC=$?
  if [ "$COPY_RC" -eq 0 ] || [ "$COPY_RC" -eq 3 ]; then
    ok "plugin files copied → $PLUGINS$($NO_BACKUP && echo ' (no backup)')"
    # BOOTSTRAP-DRIFT t_f1b0abf8: the warning text is GENERATED by
    # install_payload.py --report-drift, never hand-written here. The one
    # hand-written folder glob this replaces named a shape that never
    # existed on disk — the real collection is
    # ``<entry>.drifted.bak-<stamp>/`` — so the instruction telling the
    # operator where to look was wrong. The report names each drifted file
    # once with its places count and prints only folders it actually
    # created; a first checked upgrade prints one plain line, no warning.
    REPORT=""
    REPORT=$(printf '%s' "$COPY" | "$PYBIN" "$BOOT_DIR/install_payload.py" --report-drift 2>/dev/null) || REPORT=""
    if [ -n "$REPORT" ]; then
      # rc 3 = a real edit: warn. rc 0 = the first-upgrade note, which asks
      # for nothing and so must not look like a warning.
      printf '%s\n' "$REPORT" | while IFS= read -r _rl; do
        if [ "$COPY_RC" -eq 3 ]; then warn "$_rl"; else ok "$_rl"; fi
      done
    fi
  else
    echo "$COPY" >&2
    die "plugin copy FAILED — aborting (later stages depend on $PLUGINS being populated)"
  fi
fi

hdr "Install: memori SDK in Hermes environments (memory provider)"
# Hermes runs from package-manager environments under $HERMES_HOME/installs that
# never carry the memori SDK, so the memori_byodb memory provider failed to start
# in every profile (t_4b0e7956). ensure_memori_sdk.py installs it, --no-deps and
# pinned, wherever it is missing; a Hermes update that rebuilds an environment is
# repaired by the next bootstrap. Failures are split by class (t_20a3273d,
# split further by t_5618ce8a): a per-environment install failure only warns
# (memory is degraded there, the rest of the install is not); an empty sweep
# behind a MANAGED launcher — zero environments resolved — is a hard fail
# (it used to exit 0 with environments=[] and pass, so a broken or relocated
# install layout printed a green "SDK present in every Hermes environment"
# while no environment was ever checked: the silent memori outage); and an
# empty sweep with NO managed launcher at all (hermes-not-managed) warns
# loudly and goes on — that user has no managed runtime by design and runs
# bootstrap to UPDATE hscc, which must not abort for memori.
if $DRY_RUN; then
  plan "memori SDK + orchpad: $PYBIN $BOOT_DIR/ensure_memori_sdk.py --apply (uv pip install --no-deps of the named five-package set into each $HERMES_HOME/installs/*/environments/*/venv missing any of it)"
elif MEM_JSON=$(HERMES_HOME="$HERMES_HOME" "$PYBIN" "$BOOT_DIR/ensure_memori_sdk.py" --apply 2>&1); then
  ok "memori SDK present in every Hermes environment"
elif [[ "$MEM_JSON" == *"no-environments-resolved"* ]]; then
  die "memori SDK: no-environments-resolved — a MANAGED Hermes launcher exists under $HERMES_HOME yet NO environment resolved, the sweep checked nothing at all. A 0-environment pass is exactly the silent memori outage this stage exists to abort on; repair the install (re-run the Hermes installer, or pm doctor) and re-run. Details: $MEM_JSON"
elif [[ "$MEM_JSON" == *"hermes-not-managed"* ]]; then
  # t_5618ce8a: no managed launcher at all = an older or hand-made Hermes,
  # not a broken layout. These users run this script to UPDATE hscc —
  # the 1075 posture aborted the whole run here, killing every later
  # stage for a memory provider they never had. Loud warn, memory OFF, GO ON.
  warn "memori SDK: hermes-not-managed — Hermes under $HERMES_HOME is NOT a managed install (no <checkout>/.hermes/bin/hermes launcher) — MEMORY IS OFF: no managed environment exists to carry the memori SDK, the memori_byodb memory provider will not start."
  warn "memori SDK: hermes-not-managed — bootstrap CONTINUES, everything else installs normally. To move to a managed install and turn memory on: install Hermes with the official quick-install (curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash), then re-run hscc bootstrap."
else
  warn "memori SDK install failed in some Hermes environment — memory provider stays down there: $MEM_JSON"
fi

hdr "Install: hscc CLI entry point (into the Hermes venv)"
# The `hscc` CLI reads the Hermes runtime from the SAME interpreter: the
# project chat/sessions/ask verbs import `hermes_cli`/`hermes_state` (which live
# ONLY in the Hermes venv), and `hscc check` needs the macOS Local Network (TCC)
# grant the Hermes venv carries. Installing the console script into ANY other
# interpreter (e.g. a bare conda p313) bakes a wrong shebang that silently
# degrades those verbs (HermesRuntimeUnavailable / errno 65). We install
# `hscc-cli` INTO the Hermes venv so pip/uv bakes the venv interpreter into the
# shebang BY CONSTRUCTION, then verify it and force-repair on drift. Install_cli
# is idempotent and REPORTS what it changed — no silent rewrites here. This is a
# foundation step: a wrong-shebang CLI is exactly the silent degradation this
# exists to prevent, so failure HARD-STOPS rather than degrading to a warning.
if $DRY_RUN; then
  if $SKIP_CLI; then
    plan "CLI shim: skipped (--skip-cli)"
  elif [ -n "$HSCC_BREW_LIBEXEC" ]; then
    plan "CLI shim: SKIPPED — brew libexec install already provides 'hscc' on PATH"
  else
    plan "CLI shim: install hscc-cli into the Hermes venv ($PYBIN) from $REPO_ROOT/hscc-cli (install_cli.py)"
  fi
elif [ -n "$HSCC_BREW_LIBEXEC" ]; then
  # t_bc5a3fee: a brew install owns `hscc` on PATH already. Writing a shim
  # into the Hermes venv would drop a SECOND entry point that shadows (or is
  # shadowed by) brew's, outside brew's control — surprising and unverifiable
  # by `brew`. Skip the stage; non-brew installs keep the behavior exactly.
  warn "CLI shim skipped — brew libexec install ($HSCC_BREW_LIBEXEC): 'hscc' already on PATH via brew"
elif $SKIP_CLI; then warn "skipped"; else
CLI_JSON=$("$PYBIN" "$BOOT_DIR/install_cli.py" "$PYBIN" "$REPO_ROOT/hscc-cli" 2>/dev/null)
if [ -z "$CLI_JSON" ]; then
  "$PYBIN" "$BOOT_DIR/install_cli.py" "$PYBIN" "$REPO_ROOT/hscc-cli" >&2
  die "hscc CLI install FAILED — see output above"
fi
# Emit a single actionable line: <action>|<shebang> (or <action>|<error>).
CLI_LINE=$(printf '%s' "$CLI_JSON" | "$PYBIN" -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('action','unknown') + '|' + (d.get('shebang') or d.get('error') or '?'))
")
CLI_ACTION="${CLI_LINE%%|*}"
CLI_DETAIL="${CLI_LINE#*|}"
case "$CLI_ACTION" in
  installed) ok "hscc CLI installed into Hermes venv ($CLI_DETAIL)" ;;
  verified)  ok "hscc CLI verified — shebang already on Hermes venv ($CLI_DETAIL)" ;;
  repaired)  ok "hscc CLI shebang repaired → Hermes venv ($CLI_DETAIL)" ;;
  *) echo "$CLI_JSON" >&2; die "hscc CLI install FAILED ($CLI_DETAIL) — a wrong-shebang CLI silently degrades project/chat/check" ;;
esac
fi

hdr "Install: operator watchdog scripts"
# Copy <repo>/scripts/hscc_*.sh into ~/.hermes/scripts/. Non-fatal: watchdogs
# are operator convenience, not a foundation — if this step fails the rest of
# the install can still complete. User scripts in the runtime dir are
# preserved (only hscc_*.sh names are touched).
SCRIPTS_RUNTIME="${HERMES_SCRIPTS:-$HOME/.hermes/scripts}"
if $DRY_RUN; then
  plan "watchdog scripts: copy $REPO_ROOT/scripts/hscc_*.sh → $SCRIPTS_RUNTIME (install_scripts.py)"
elif SCOPY=$(REPO_ROOT="$REPO_ROOT" SCRIPTS="$SCRIPTS_RUNTIME" "$PYBIN" "$BOOT_DIR/install_scripts.py" $COPY_FLAG); then
  ok "watchdog scripts copied → $SCRIPTS_RUNTIME$($NO_BACKUP && echo ' (no backup)')"
else
  echo "$SCOPY" >&2
  warn "watchdog script copy reported issues — see scripts/README.md for manual install"
fi

hdr "Install: git hooks (public-repo address guard)"
# Real operator LAN/tailnet addresses have reached tracked files TWICE on this
# PUBLIC repo — most recently a ledger tick with a verbatim `mount_nfs` command
# that reached origin/main on a docs-only commit. The pytest gate could see that
# leak but never ran for it, so the same detector now also runs at COMMIT time
# from the committed .githooks/pre-commit.
#
# A committed .githooks directory does nothing until core.hooksPath points at it
# (plain .git/hooks is not cloned, so it cannot be the mechanism). install_hooks.py
# sets it idempotently and writes to the COMMON git config, so every linked
# worktree — including the dispatcher's worker worktrees — inherits the hook from
# ONE install. Non-fatal: a machine whose repo is not a git checkout (or an older
# revision without the committed hooks) reports skipped and still installs.
if $DRY_RUN; then
  plan "git hooks: install_hooks.py sets core.hooksPath=.githooks in $REPO_ROOT (commit-time address guard)"
elif HK_JSON=$("$PYBIN" "$BOOT_DIR/install_hooks.py" "$REPO_ROOT" 2>/dev/null); then
  HK_ACTION=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['action'])" _ "$HK_JSON" 2>/dev/null || echo unknown)
  case "$HK_ACTION" in
    installed) ok "address-guard hook armed (core.hooksPath=.githooks)" ;;
    verified)  ok "address-guard hook already armed (core.hooksPath=.githooks)" ;;
    skipped)   warn "git hooks not armed: $(printf '%s' "$HK_JSON" | "$PYBIN" -c 'import sys,json;print(json.load(sys.stdin).get("reason") or "?")' 2>/dev/null || echo '?')" ;;
    *)         warn "git hooks not armed ($HK_ACTION) — real addresses can reach a commit; run install_hooks.py manually" ;;
  esac
else
  warn "git hooks install failed — the commit-time address guard is INACTIVE; run: $PYBIN $BOOT_DIR/install_hooks.py"
fi

hdr "Install: skills"
if $SKIP_SKILLS; then warn "skipped"
elif $DRY_RUN; then plan "skills: $PLUGINS/hscc-skills/hscc.py install-skills (writes $HERMES_HOME/skills)"
else
  "$PYBIN" "$PLUGINS/hscc-skills/hscc.py" install-skills >/dev/null 2>&1 && ok "skills installed" || warn "skills install reported issues"
fi

hdr "Install: role profiles"
if $SKIP_ROLES; then warn "skipped"
elif $DRY_RUN; then plan "role profiles: $PLUGINS/hscc-roles/hscc.py generate (writes $HERMES_HOME/profiles)"
else
  "$PYBIN" "$PLUGINS/hscc-roles/hscc.py" generate >/dev/null 2>&1 && ok "role profiles generated" || warn "role generate reported issues"
fi

# Per-project orchestrators come from a SEPARATE bulk command (`orch-all`), not
# from `generate` (which only builds the role profiles from roles/*.yaml).
# Without this, a fresh bootstrap run produces ZERO per-project orchestrators —
# the whole per-project architecture is absent until someone runs `orch` by
# hand, once per project. `orch-all` provisions every registry project plus the
# `general` catch-all in one shot and is idempotent (re-running never clobbers
# an existing profile's memory/sessions). Inside the same --skip-roles guard so
# both role provision stages are skipped together. Non-fatal: a missing/unreadable
# registry still ensures `general`, and the step warns rather than dies.
hdr "Install: per-project orchestrators"
if $SKIP_ROLES; then warn "skipped"; else
  if $DRY_RUN; then plan "per-project orchestrators: $PLUGINS/hscc-roles/hscc.py orch-all (writes $HERMES_HOME/profiles)"
  else
    "$PYBIN" "$PLUGINS/hscc-roles/hscc.py" orch-all >/dev/null 2>&1 && ok "per-project orchestrators provisioned" || warn "orchestrator provisioning reported issues"
  fi
fi

# The payload stage above runs BEFORE profile provisioning (generate/orch-all
# execute the installed hscc-roles), so on a fresh host the main profile does
# not exist yet and cannot receive the payload — QA t_035b1b0b measured
# `<main>` registering ZERO hscc plugins on a fresh install, saved only by
# target_profiles.json=["*"] on the live fleet. install_payload.py now always
# includes <main> in the resolved roster; this targeted second pass delivers it
# once the profile exists (t_b312580e). No backup: the first pass already
# backed up anything that differed, and this pass copies that same payload.
hdr "Install: main orchestrator plugin payload"
if $SKIP_ROLES; then warn "skipped"
elif $DRY_RUN; then plan "main orchestrator payload: install_payload.py --main-only --no-backup → $HERMES_HOME/profiles/${MAIN_ORCH_NAME:-general}/plugins"
elif [ "$REPO_ROOT" -ef "$PLUGINS" ]; then
  warn "repo is the runtime dir ($PLUGINS) — skipping plugin copy (in-place layout)"
else
  MAIN_COPY_FLAG="--main-only --no-backup"
  $FORCE && MAIN_COPY_FLAG="$MAIN_COPY_FLAG --force"
  MAIN_COPY_RC=0
  MAIN_COPY=$(REPO_ROOT="$REPO_ROOT" PLUGINS="$PLUGINS" HSCC_DIR="$HSCC_DIR" "$PYBIN" "$BOOT_DIR/install_payload.py" $MAIN_COPY_FLAG 2>&1) || MAIN_COPY_RC=$?
  if [ "$MAIN_COPY_RC" -eq 0 ]; then
    ok "main orchestrator plugin payload → $HERMES_HOME/profiles/${MAIN_ORCH_NAME:-general}/plugins"
  elif [ "$MAIN_COPY_RC" -eq 3 ]; then
    ok "main orchestrator plugin payload → $HERMES_HOME/profiles/${MAIN_ORCH_NAME:-general}/plugins"
    warn "main orchestrator payload reported drift (same-pass copy; first-pass backup holds operator files)"
  else
    echo "$MAIN_COPY" >&2
    die "main orchestrator plugin payload FAILED — <main> would have no hscc plugins"
  fi
  # Memori curation wiring (t_75175f60): the curation tools register on
  # <main> only, and the gate resolves <main> through the SIBLING
  # hscc-roles/main_orch.py — so this home's tree must carry the
  # memori_byodb + hscc-roles pair. Read-only check of what we just
  # installed; a miss warns (the recall tools still work; only the
  # curation surface stays unregistered, which is the safe direction).
  PLUGINS="$PLUGINS" HSCC_DIR="$HSCC_DIR" "$PYBIN" "$BOOT_DIR/install_payload.py" \
      --check-curation >/dev/null 2>&1 \
    && ok "main memori curation wiring: memori_byodb + hscc-roles siblings in place" \
    || warn "main memori curation wiring INCOMPLETE — re-run: $PYBIN $BOOT_DIR/install_payload.py --main-only --no-backup"
fi

hdr "Install: orchpad package in Hermes environments (orchestrator REPLs)"
# The per-profile orchpad plugin imports `orchpad`, but this script installed
# the package only into the runtime venv below — Hermes runs its REPLs, gateway
# and workers from $HERMES_HOME/installs/<id>/environments/<env>/venv, and
# every one of those threw 'No module named orchpad' (measured t_3680d6ba: 7/7
# live envs, plugin never loaded anywhere since 11-25). Hermes' loader never
# auto-installs a plugin.yaml python_dependencies either (measured same card:
# zero subprocess calls at discovery; "Discovery does not install
# dependencies"), so this sweep ships the pinned ref --no-deps to every
# managed environment AND the runtime venv (explicit target — the 2.5 lesson
# that the installs glob does not cover hermes-agent/venv). A Hermes update
# that rebuilds an environment is repaired by the next bootstrap; a failure
# only warns, same posture as the memori stage above.
# t_0f9ce3ca: an OLD version is an out-of-date version — ensure_orchpad.py
# upgrades every environment older than the pin to it (never a downgrade,
# never a user's local checkout), and reports an environment whose version
# cannot be read without installing over it. This stage's line used to be
# an unconditional "present in every Hermes environment", which stayed green
# while the gateway's environments sat on the previous
# release after a pin bump — a fixed orchpad never reached the chats. Now
# the line summarises what the sweep actually did, and an update is followed
# by the one fact the user needs: the running chats switch over on the next
# gateway restart (this stage never restarts anything).
if $SKIP_ORCHPAD_PACKAGE; then warn "skipped (--skip-orchpad-package: venvs are shared and real)"
elif $DRY_RUN; then
  plan "orchpad package: $BOOT_DIR/ensure_orchpad.py --apply --python $PYBIN (uv pip install --no-deps the pinned ref into each $HERMES_HOME/installs/*/environments/*/venv + the runtime venv that is missing it or older than the pin; never a downgrade, never a user's checkout)"
elif OPK_JSON=$(HERMES_HOME="$HERMES_HOME" "$PYBIN" "$BOOT_DIR/ensure_orchpad.py" \
    --apply --hermes-home "$HERMES_HOME" --python "$PYBIN" 2>&1); then
  ORCHPAD_SUMMARY_PY='import sys, json
d = json.load(sys.stdin)
envs = d.get("environments", [])
cur = [e for e in envs if e["status"] in ("present", "user-managed", "installed")]
upd = [e for e in envs if e["status"] == "installed"]
unr = [e for e in envs if e["status"] == "unreadable"]
parts = [f"{len(cur)}/{len(envs)} environment(s) current"]
if upd:
    parts.append(f"{len(upd)} updated from " + ", ".join(
        sorted({str(e.get("updated_from") or "missing") for e in upd})))
print("ok\torchpad package in Hermes environments: " + "; ".join(parts))
if upd:
    print("ok\tRunning chats pick up the new version after the next gateway restart — this run restarted nothing.")
if unr:
    print("warn\t" + f"{len(unr)} environment(s) UNREADABLE — the version could not be read, so nothing was installed over them; inspect those venvs by hand.")
'
  if ! OPK_LINES=$(printf '%s' "$OPK_JSON" | "$PYBIN" -c "$ORCHPAD_SUMMARY_PY" 2>/dev/null); then
    warn "orchpad sweep exited 0 but its report could not be read — re-run: $BOOT_DIR/ensure_orchpad.py --apply --hermes-home $HERMES_HOME --python $PYBIN (raw: ${OPK_JSON:0:200})"
  else
    while IFS=$'\t' read -r _opk_lvl _opk_msg; do
      case "$_opk_lvl" in
        warn) warn "$_opk_msg" ;;
        *)    ok "$_opk_msg" ;;
      esac
    done <<< "$OPK_LINES"
  fi
else
  warn "orchpad package install failed in some Hermes environment — orchpad plugin cannot load there: $OPK_JSON"
fi

# orchpad is the orchestrator's own pad (follow-ups/ideas/waiting-on), not a
# worker surface: operator rule 2026-11-23 keeps cluster/control surfaces on the
# main orchestrator and the per-project `<project>-orch` profiles. The package
# is pinned to a git tag and installed into the Hermes venv; its own console
# script `orchpad-hermes` installs the plugin, profile by profile. This runs
# AFTER orch-all so every orchestrator home exists. Non-fatal: the pad is an
# orchestrator convenience, and `hscc doctor` reports any profile left without
# it.
# A user may have installed orchpad BEFORE hscc: install_orchpad.py never
# downgrades or replaces it (a version at/above the pin, or a local/editable
# checkout, is left exactly as it is) and only appends to plugins.enabled.
# --skip-orchpad-package: the venv is shared and real (same reason as
# --skip-cli), so the isolated-install tests must not pip-install into it.
hdr "Install: orchpad (orchestrator pads)"
if $SKIP_ROLES; then warn "skipped"
elif $DRY_RUN; then
  plan "orchpad: install pinned package into the Hermes venv + orchpad-hermes plugin, and enable 'orchpad' in each orchestrator profile's own config.yaml plugins.enabled, for ${MAIN_ORCH_NAME:-general} and every <project>-orch profile (install_orchpad.py --apply)"
elif OP_JSON=$(HERMES_HOME="$HERMES_HOME" HSCC_DIR="$HSCC_DIR" MAIN_ORCH_NAME="$MAIN_ORCH_NAME" \
    "$PYBIN" "$BOOT_DIR/install_orchpad.py" --apply --python "$PYBIN" \
    --hermes-home "$HERMES_HOME" --main-name "$MAIN_ORCH_NAME" \
    $($SKIP_ORCHPAD_PACKAGE && echo --no-package) 2>&1); then
  OP_ACTION=$(printf '%s' "$OP_JSON" | "$PYBIN" -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('action','unknown'))
" 2>/dev/null || echo unknown)
  ok "orchpad installed on orchestrator profiles ($OP_ACTION)"
else
  warn "orchpad install reported issues — orchestrator pads unavailable: $OP_JSON"
fi

# The main orchestrator's board (M3, t_7b55db57): create it by the stored name
# (default `general`) and make it the kanban CURRENT board, so cards created
# without an explicit board= land there instead of on whichever project board
# was switched to last. `boards create` is idempotent; `boards switch` is the
# same pointer write the CLI makes. The legacy `default` board keeps its cards.
# Runs after profile provisioning so the name is stored and its board can share
# the identity. Non-fatal: a failed board stage warns with the one-line fix.
#
# FAIL-CLOSED ORDER (t_abe94f61, t_6f4895aa): main_board.ensure refuses when the
# kanban root Hermes would resolve is outside the target HERMES_HOME (a stale
# HERMES_KANBAN_HOME, or a home inside the native ~/.hermes that resolves back
# to live state), and it DEFERS while that home has no config.yaml. The deferral
# is deliberate: driving the CLI here initialises the home first (SOUL, logs,
# board — config.yaml on a first-run init), so the wiring stage below can no
# longer tell a genuinely fresh machine from a re-install. Start Hermes once,
# then re-run bootstrap.
hdr "Install: main orchestrator board"
if $DRY_RUN; then
  plan "main orchestrator board: $PYBIN $BOOT_DIR/main_board.py ensure (hermes kanban boards create + switch; writes $HERMES_HOME/kanban; the default board keeps its cards; deferred until Hermes has initialised the home)"
elif BOARD_JSON=$(HERMES_HOME="${HERMES_HOME:-}" HSCC_DIR="$HSCC_DIR" \
    "$PYBIN" "$BOOT_DIR/main_board.py" ensure 2>&1); then
  BOARD_NAME=$(printf '%s' "$BOARD_JSON" | "$PYBIN" -c \
    'import json,sys;print(json.load(sys.stdin)["board"])' 2>/dev/null || echo "?")
  ok "main orchestrator board: $BOARD_NAME (current; created if missing)"
else
  BOARD_ERR=$(printf '%s' "$BOARD_JSON" | "$PYBIN" -c \
    'import json,sys;print(json.load(sys.stdin).get("detail") or "?")' 2>/dev/null \
    || printf '%s' "$BOARD_JSON")
  BOARD_ACTION=$(printf '%s' "$BOARD_JSON" | "$PYBIN" -c \
    'import json,sys;print(json.load(sys.stdin).get("action") or "")' 2>/dev/null \
    || true)
  warn "main orchestrator board not ensured: $BOARD_ERR"
  if [ "$BOARD_ACTION" = "hermes-not-started" ]; then
    warn "  fix: start Hermes once (it creates $HERMES_HOME/config.yaml), then re-run hscc-bootstrap"
  else
    warn "  fix: hermes kanban boards create ${MAIN_ORCH_NAME:-general} --switch"
  fi
fi

# Guarded review-skill fan-out (t_bc611809, widened by t_3f8b2c29): the
# dispatcher force-injects sdlc-review for review-lane spawns for ANY
# assignee, so EVERY profile present — reviewer-capable or not, orch
# profiles included — must resolve it exactly once. install_review_skill.py
# is collision-guarded (skips wherever the name already resolves elsewhere),
# idempotent, never deletes and never overwrites a resolving copy, and
# --dry-run plans without writing. Warn-not-quit: a residual collision is
# operator data to adjudicate (the doctor's two skill findings report it
# with every path).
#
# STAGE ORDER IS LOAD-BEARING (B1, round-2 review): this stage MUST run AFTER
# both profile-provisioning stages above. `generate` and `orch-all` CREATE the
# role profiles and every `*-orch` — with EMPTY skills trees — so a fan-out
# that ran before them saw zero reviewer-capable profiles, installed only the
# root home, and shipped freshly-created orchestrators that die on the very
# first review-lane spawn ('Unknown skill(s): sdlc-review'). The stage is
# idempotent, so running it here costs a no-op for homes that already resolve.
hdr "Install: review skills (guarded)"
if $SKIP_SKILLS; then warn "skipped"
elif $DRY_RUN; then plan "review skills: $BOOT_DIR/install_review_skill.py --skill all (guarded fan-out into $HERMES_HOME profiles)"
else
  "$PYBIN" "$BOOT_DIR/install_review_skill.py" --skill all >/dev/null 2>&1 \
    && ok "review skills guarded-installed" \
    || warn "review skills: unresolved profile(s) remain — run: $PYBIN $BOOT_DIR/install_review_skill.py --json (per-profile verdicts) and doctor.py --skills"
fi

hdr "Install: ~/.hscc state + serving.json"
if $DRY_RUN; then
  [ -d "$HSCC_DIR" ] || plan "mkdir $HSCC_DIR"
  [ -d "$HSCC_DIR/api_seq" ] || plan "mkdir $HSCC_DIR/api_seq (durable seq watermark dir — FIX 1064-F5)"
  [ -f "$HSCC_DIR/autonomy" ] || plan "seed $HSCC_DIR/autonomy (off)"
  [ -f "$HSCC_DIR/autodown.json" ] || plan "seed $HSCC_DIR/autodown.json (disabled — preserve_autodown.py)"
  if [ -f "$HSCC_DIR/serving.json" ] && ! $FORCE; then
    plan "serving.json exists — would keep it (use --force to regenerate)"
  else
    plan "write $HSCC_DIR/serving.json (orch=$ORCH recipe=${RECIPE:-<none>} model=${MODEL:-<unknown>})"
  fi
else
# api_seq/ = the durable seq-watermark dir (FIX 1064-F5, hscc-api/
# session_event.py): a rebuilt event store seeds its seq space ABOVE the
# watermark it reads HERE, and a failed seed reads the same as a never-used
# home (benign 0, fail-open — serves a fresh space). So the dir is
# load-bearing runtime state, not a lazy cache: a fresh home gets it from
# the install, like serving.json and triggers.json get theirs.
mkdir -p "$HSCC_DIR" "$HSCC_DIR/api_seq"
[ -f "$HSCC_DIR/autonomy" ] || { echo off > "$HSCC_DIR/autonomy"; ok "autonomy flag seeded (off)"; }
hdr "Install: autodown.json (operator state — preserve, never clobber)"
# ~/.hscc/autodown.json is OPERATOR state, not installable payload: it decides
# whether the daemon may tear down the whole fleet. Bootstrap must never flip
# existing `enabled`/`idle_minutes`, and must seed a fresh install DISABLED
# (opt-in per C5). preserve_autodown.py handles the preserve-vs-seed logic; we
# only surface a clear ok line for each case. Non-fatal: warn, not die.
if AD_JSON=$("$PYBIN" "$BOOT_DIR/preserve_autodown.py" 2>/dev/null); then
  AD_ACTION=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['action'])" _ "$AD_JSON" 2>/dev/null || echo unknown)
  if [ "$AD_ACTION" = "seeded" ]; then
    ok "autodown: seeded disabled (opt-in)"
  else
    AD_EN=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['enabled'])" _ "$AD_JSON" 2>/dev/null || echo '?')
    AD_MIN=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['idle_minutes'])" _ "$AD_JSON" 2>/dev/null || echo '?')
    ok "autodown: existing config preserved (enabled=$AD_EN, idle_minutes=$AD_MIN)"
  fi
else
  warn "autodown install failed — ~/.hscc/autodown.json left untouched"
fi
SERVING="$HSCC_DIR/serving.json"
if [ -f "$SERVING" ] && ! $FORCE; then
  warn "serving.json exists — keeping it (use --force to regenerate)"
else
  [ -f "$SERVING" ] && cp "$SERVING" "$SERVING.bak-$(date +%Y%m%d-%H%M%S)"
  ORCH="$ORCH" RECIPE="$RECIPE" MODEL="$MODEL" SERVING="$SERVING" BOOT_DIR="$BOOT_DIR" "$PYBIN" -c "
import sys, os, json
sys.path.insert(0, os.environ['BOOT_DIR'])
import detect, serving_gen
cl = detect.detect_cluster()
s = serving_gen.build_serving(cl, orchestrator=os.environ['ORCH'],
                              recipe=os.environ['RECIPE'], model=os.environ['MODEL'],
                              port=8000, keepalive=True)
open(os.environ['SERVING'], 'w').write(json.dumps(s, indent=2) + '\n')
" && ok "serving.json written ($SERVING)" || warn "serving.json generation failed"
fi
fi

hdr "Install: node hardware watchdog (self-recovery)"
# Every cluster node gets systemd's runtime watchdog armed (a drop-in with
# RuntimeWatchdogSec=30s + daemon-reexec) so a hard hang resets the SoC instead
# of wedging until someone power-cycles it — Sparks have no BMC. Grounded in the
# stage that already touches nodes: this runs the deployed
# $PLUGINS/hscc-cluster/node_recovery.py, whose ONE transport is sparkrun's own
# remote execution (this script never ssh's, and passes hosts as argv).
#
# Deliberately NON-FATAL: a node that refuses sudo, has no watchdog driver, or
# is down must never abort an install. But it must never read as installed
# either — a protected fleet is the whole point, so an unprotected node prints
# WARN here and the doctor's watchdog check keeps printing RED until fixed.
# Opt out: node_recovery.watchdog=false in ~/.hscc/cluster.json, or the flag.
if $SKIP_NODE_RECOVERY || [ -n "${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:-}" ]; then
  warn "skipped (--skip-node-recovery${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:+ / HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY})"
elif $DRY_RUN; then
  plan "node hardware watchdog: node_recovery.py --hosts $HOSTS_CSV (systemd drop-in + daemon-reexec on each node; writes NOTHING in dry-run)"
elif [ ! -f "$PLUGINS/hscc-cluster/node_recovery.py" ]; then
  warn "node_recovery.py missing from $PLUGINS — cluster nodes are NOT protected (see hscc-bootstrap/README.md)"
elif NR_OUT=$("$PYBIN" "$PLUGINS/hscc-cluster/node_recovery.py" --hosts "$HOSTS_CSV" 2>&1); then
  printf '%s\n' "$NR_OUT" | sed 's/^/  /'
  ok "hardware watchdog armed on every cluster node"
else
  printf '%s\n' "$NR_OUT" | sed 's/^/  /'
  warn "hardware watchdog NOT armed on every node — an unprotected node stays wedged until someone power-cycles it; see hscc doctor"
fi

hdr "Install: snap firmware-notifier mask (log-churn quarantine)"
# snap firmware-updater's desktop notifier crash-loops inside the desktop user's
# systemd --user session on the Sparks (measured: restart counters in the
# thousands, thousands of failed-exit journal lines per node per day). This masks
# exactly two user units — the notifier service and the timer that only starts it
# — which survives snap refreshes (a disable would not: the snap-generated
# fragment has no [Install] section, so disable is a no-op there, and snapd
# rewrites units on refresh). The firmware-updater SNAP ITSELF IS UNTOUCHED —
# fwupd updates stay wanted and are run by hand. Unprivileged: the mask lives in
# the user's own ~/.config/systemd/user, so no sudo anywhere on any node.
# Grounded in the batch's idiom: the deployed install_notifier_mask.py carries its
# own transport (clusterlib -> sparkrun bridge; this script never ssh's) and
# prints OK|/WARN| lines for this stage. Non-fatal, and never silently green:
# the doctor's own notifier-mask check keeps printing red until it is fixed.
# Opt out: node_recovery.firmware_notifier_mask=false in ~/.hscc/cluster.json.
if $SKIP_NODE_RECOVERY || [ -n "${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:-}" ]; then
  warn "skipped (--skip-node-recovery${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:+ / HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY})"
elif $DRY_RUN; then
  plan "snap firmware-notifier mask: install_notifier_mask.py --apply --hosts $HOSTS_CSV --bootstrap-lines (masks 2 user units per node, read-back verified; the live run needs --apply, without it the module writes NOTHING; the firmware-updater snap itself untouched)"
elif [ ! -f "$BOOT_DIR/install_notifier_mask.py" ]; then
  warn "install_notifier_mask.py missing from $BOOT_DIR — the notifier restart loop keeps running (see hscc-bootstrap/README.md)"
elif NM_RC=0; NM_OUT=$("$PYBIN" "$BOOT_DIR/install_notifier_mask.py" --apply --hosts "$HOSTS_CSV" --bootstrap-lines 2>&1) || NM_RC=$?; then
  # The module prints OK|/WARN| for EVERY node on both exit paths, so the
  # per-node detail is rendered whether or not rc says "all good"; a non-zero rc
  # only ADDS the closing warning, it never replaces the detail with a dump.
  while IFS= read -r NM_LINE; do
    case "$NM_LINE" in
      OK\|*)   ok "${NM_LINE#OK|}" ;;
      WARN\|*) warn "${NM_LINE#WARN|}" ;;
      *)       warn "$NM_LINE" ;;
    esac
  done <<< "$NM_OUT"
  [ "$NM_RC" -ne 0 ] && warn "snap firmware-notifier NOT masked on every node — the notifier keeps crash-looping in the desktop user session (rc=$NM_RC); re-run this stage, or check the bootstrap doctor (doctor.py) check 'snap firmware-notifier mask (node-recovery)'"
fi

hdr "Install: GPU clock cap (cooler nodes, ~same speed)"
# Locks every node's GPU graphics clock to [0, cap] (default 2200 MHz) with a
# systemd oneshot unit that re-applies `nvidia-smi -lgc 0,<cap>` at boot. A
# two-Spark sweep measured 99.6 % overall / 100 % decode / 95 % uncached prefill
# for -32 % GPU power and ~-5 C; decode on GB10 is bandwidth-bound. Applies live
# (no model restart). sudo -n on the node; transport = the sparkrun bridge.
# Non-fatal, never silently green: the doctor check 'GPU clock cap
# (node-recovery)' stays red until every node reads back capped.
# Value / opt-out: node_recovery.gpu_clock_cap_mhz (int, or false) in
# ~/.hscc/cluster.json. Undo: install_gpu_clock_cap.py --uninstall --apply --hosts ...
if $SKIP_NODE_RECOVERY || [ -n "${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:-}" ]; then
  warn "skipped (--skip-node-recovery${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:+ / HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY})"
elif $DRY_RUN; then
  plan "GPU clock cap: install_gpu_clock_cap.py --apply --hosts $HOSTS_CSV (systemd unit hscc-gpu-clock-cap.service running nvidia-smi -lgc 0,<cap> + read-back; the live run needs --apply, without it the module only plans)"
elif [ ! -f "$BOOT_DIR/install_gpu_clock_cap.py" ]; then
  warn "install_gpu_clock_cap.py missing from $BOOT_DIR — GPUs stay on auto clocks"
else
  GC_RC=0; GC_OUT=$("$PYBIN" "$BOOT_DIR/install_gpu_clock_cap.py" --apply --hosts "$HOSTS_CSV" --bootstrap-lines 2>&1) || GC_RC=$?
  while IFS= read -r GC_LINE; do
    case "$GC_LINE" in
      OK\|*)   ok "${GC_LINE#OK|}" ;;
      WARN\|*) warn "${GC_LINE#WARN|}" ;;
      *)       warn "$GC_LINE" ;;
    esac
  done <<< "$GC_OUT"
  [ "$GC_RC" -ne 0 ] && warn "GPU clock cap NOT verified on every node (rc=$GC_RC); see the doctor check 'GPU clock cap (node-recovery)'"
fi

hdr "Install: node clock guard (rtcsync off on GB10 — RTC writes may hang the power controller)"
# Applies ONLY on GB10: the node script checks its GPU name (nvidia-smi) and
# reports not-needed on any other name — hscc is public and other machines are
# not this defect class; nothing is touched on them. On a GB10 node the stage
# keeps the node clock source deterministic: chrony owns system time
# (installed/enabled/active), systemd-timesyncd is disabled AND masked (a
# merely-disabled timesyncd is D-Bus-activatable), and no ACTIVE rtcsync
# directive survives in the chrony conf — a kernel write to the hardware
# clock may hang the GB10 power controller and leave the GPU stuck at
# 500-850 MHz (NVIDIA has not published the cause). Detection is a scan, not
# a byte-compare: a node guarded by hand scans clean and is a zero-write
# no-op. sudo -n on the node;
# transport = the sparkrun bridge. Non-fatal, never silently green: the
# doctor check 'node clock guard (node-recovery)' stays red until every
# node reads back guarded (or honestly not-needed on a non-GB10 GPU name).
# Opt-out: node_recovery.clock_guard=false in ~/.hscc/cluster.json (does NOT
# undo an applied guard). Rollback: install_node_clock_guard.py --uninstall
# --apply --hosts ... (drop-in removed, timesyncd restored, chrony disabled;
# rtcsync comment lines stay commented by design).
if $SKIP_NODE_RECOVERY || [ -n "${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:-}" ]; then
  warn "skipped (--skip-node-recovery${HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY:+ / HSCC_BOOTSTRAP_SKIP_NODE_RECOVERY})"
elif $DRY_RUN; then
  plan "node clock guard: install_node_clock_guard.py --apply --hosts $HOSTS_CSV (chrony enable+start, timesyncd disable+mask, active rtcsync directives commented, managed conf.d drop-in; the live run needs --apply, without it the module only plans)"
elif [ ! -f "$BOOT_DIR/install_node_clock_guard.py" ]; then
  warn "install_node_clock_guard.py missing from $BOOT_DIR — rtcsync stays wherever it is"
else
  CG_RC=0; CG_OUT=$("$PYBIN" "$BOOT_DIR/install_node_clock_guard.py" --apply --hosts "$HOSTS_CSV" --bootstrap-lines 2>&1) || CG_RC=$?
  while IFS= read -r CG_LINE; do
    case "$CG_LINE" in
      OK\|*)   ok "${CG_LINE#OK|}" ;;
      WARN\|*) warn "${CG_LINE#WARN|}" ;;
      *)       warn "$CG_LINE" ;;
    esac
  done <<< "$CG_OUT"
  [ "$CG_RC" -ne 0 ] && warn "node clock guard NOT verified on every node (rc=$CG_RC); see the doctor check 'node clock guard (node-recovery)'"
fi

# ── the hermes-agent CHECKOUT (t_8579fba4) ──────────────────────────────────
# The same trap as $PYBIN above, one level up. This stage used to open with
# `HERMES_DIR="$HERMES_HOME/hermes-agent"`, and Hermes exports HERMES_HOME as
# <root>/profiles/<name> for every profile session — so from a profile session
# HERMES_DIR named a directory that cannot exist. apply_patches.py --check
# reported it "not found", the grep for '"ok": true' below failed, and the
# stage printed "already patched / upstream drifted" and SKIPPED the --target
# apply. The hermes patch set (kanban review + resume hook) silently never
# landed, on every machine, forever — and the message blamed upstream.
# Ladder, in order: the venv the $PYBIN ladder already resolved
# ($PYBIN = <root>/hermes-agent/venv/bin/python*, so the checkout is its
# great-grandparent), then the same home sites that ladder walks (exported
# $HERMES_HOME → its profiles/ grandparent → ~/.hermes), each checked for a
# real `hermes-agent` DIRECTORY. Never a blind join. Sets HERMES_DIR and
# HERMES_DIR_FROM (which candidate won) and returns non-zero when none exists.
# Kept in sync with hscc_daemon/hermes_python.agent_dir_candidates (the Python
# side of this stage) — test_bootstrap_hermes_dir_ladder.py pins both.
resolve_hermes_dir() {
  HERMES_DIR=""; HERMES_DIR_FROM="none"
  local _cand _parent _root
  # 1. the venv $PYBIN came from — proof this is a Hermes install's checkout.
  _cand="$(dirname "$(dirname "$(dirname "$PYBIN")")" 2>/dev/null)"
  if [ "$(basename "$_cand" 2>/dev/null)" = "hermes-agent" ] && [ -d "$_cand" ]; then
    HERMES_DIR="$_cand"; HERMES_DIR_FROM="pyvenv"; return 0
  fi
  # 2. exported home → its profiles/ grandparent → ~/.hermes (+ its grandparent
  # for symmetry), each checked for a real `hermes-agent` DIRECTORY. Same walk
  # as the PYBIN ladder above and hermes_python.hermes_homes; a profile-local
  # checkout still wins.
  for _cand in "${HERMES_HOME:-}" "$HOME/.hermes"; do
    [ -n "$_cand" ] || continue
    if [ -d "$_cand/hermes-agent" ]; then
      HERMES_DIR="$_cand/hermes-agent"; HERMES_DIR_FROM="home"; return 0
    fi
    _parent="$(basename "$(dirname "$_cand")" 2>/dev/null)"
    if [ "$_parent" = "profiles" ]; then
      _root="$(dirname "$(dirname "$_cand")")"
      if [ -d "$_root/hermes-agent" ]; then
        HERMES_DIR="$_root/hermes-agent"; HERMES_DIR_FROM="profiles-root"; return 0
      fi
    fi
  done
  return 1
}

hdr "Install: hermes/sparkrun patches"
# Reapply the curated upstream patches (kanban review + kanban_task_claimed
# resume hook live in hermes core, so the review/resume features need them on a
# fresh official install). Non-fatal: a machine whose upstream moved will
# report patches that don't re-apply — that's expected, not an error. But
# "no checkout found" is NOT the same report, and used to read as if it were.
# RT-6 (t_d5c598c1): an already-patched checkout now checks GREEN, so a
# failure here can no longer mean "already patched" — it is a fault (unknown
# set, missing patch dir, non-git target, unreadable history) or drift (one
# named patch does not apply against current upstream). RT-6b (t_51525ca7):
# never discard apply_patches.py's stderr — the warn must carry the reason the
# script itself gave; a warning that is never evidence is what hid both bugs.
patch_err_report() {
  # One indented line per reason apply_patches.py wrote to its stderr file.
  if [ -s "$1" ]; then sed 's/^/    /' "$1"
  else echo "    (apply_patches.py named no reason — re-run the --check below and read its full output)"; fi
}
if $SKIP_PATCHES; then warn "skipped"
elif $DRY_RUN; then
  if resolve_hermes_dir; then plan "patches: apply_patches.py --target $HERMES_DIR --set hermes --check then apply (resolved via $HERMES_DIR_FROM; + sparkrun set when ~/sparkrun exists)"
  else warn "dry-run: no hermes-agent checkout found under the homes ladder — the hermes/sparkrun patch sets would NOT be applied"; fi
elif ! resolve_hermes_dir; then
  warn "no hermes-agent checkout found under the homes ladder — the hermes/sparkrun patch sets were NOT applied (run: $PYBIN $BOOT_DIR/apply_patches.py --target <hermes-agent> --set hermes --check)"
else
  ok "hermes checkout: $HERMES_DIR (ladder: $HERMES_DIR_FROM)"
  _PCHK_ERR="$(mktemp "${TMPDIR:-/tmp}/hscc-patch-check.XXXXXX")"
  _PAPP_OUT="$(mktemp "${TMPDIR:-/tmp}/hscc-patch-apply.XXXXXX")"
  _PAPP_ERR="$(mktemp "${TMPDIR:-/tmp}/hscc-patch-apply-err.XXXXXX")"
  CHK=$("$PYBIN" "$BOOT_DIR/apply_patches.py" --target "$HERMES_DIR" --set hermes --check 2>"$_PCHK_ERR")
  if echo "$CHK" | grep -q '"ok": true'; then
    if "$PYBIN" "$BOOT_DIR/apply_patches.py" --target "$HERMES_DIR" --set hermes >"$_PAPP_OUT" 2>"$_PAPP_ERR"; then
      # RT-6b's distinction STANDS and needs no re-implementation: "applied N
      # new" vs "none missing, this checkout is current" is exactly BD-3's
      # demand for this leg, spelled from apply_patches.py's own
      # applied_count. (BD-3's remaining gap was the sparkrun leg below, which
      # claimed 'applied' for a set documented as empty.) RT-6b's stderr law is
      # likewise untouched: the FAILED branch still reports the script's own
      # reason, never a bare "reported issues".
      NNEW=$(grep -o '"applied_count": [0-9][0-9]*' "$_PAPP_OUT" | grep -o '[0-9][0-9]*$')
      if [ "${NNEW:-0}" -gt 0 ]; then
        ok "hermes patches applied ($NNEW new)"
        # BD-5: a commit that just landed is NOT live in a running process.
        # This stage patches the LIVE hermes checkout — including
        # gateway/session_kanban.py, exactly what a carrier patch changes —
        # and the run's only restart (restart_daemon.sh, further down) reloads
        # com.hermes.hscc_daemon, never ai.hermes.gateway. So the fleet keeps
        # executing pre-`git am` code while the `hermes runtime pin` row reads
        # green on the subjects (it reads history, not the live process).
        warn "fresh hermes carrier commits are NOT live in the RUNNING gateway — reload it before trusting a patched behaviour: launchctl kickstart -k gui/\$UID/ai.hermes.gateway"
      else
        ok "hermes patches: none missing, this checkout is current"
      fi
    else
      warn "hermes patch apply FAILED at $HERMES_DIR — apply_patches.py gave:"
      patch_err_report "$_PAPP_ERR"
    fi
    if [ -d "$HOME/sparkrun" ]; then
      # BD-3 (the half RT-6b never covered): this leg printed 'applied'
      # whatever happened, and the set is documented EMPTY (MANIFEST.md) — so
      # it printed a claim that can never be true. Render the report instead.
      _PSPK_OUT="$(mktemp "${TMPDIR:-/tmp}/hscc-patch-apply-sparkrun.XXXXXX")"
      if "$PYBIN" "$BOOT_DIR/apply_patches.py" --target "$HOME/sparkrun" --set sparkrun >"$_PSPK_OUT" 2>&1; then
        ok "sparkrun patches: $("$PYBIN" -c "import sys,json;print(json.load(open(sys.argv[1])).get('status','unknown'))" "$_PSPK_OUT" 2>/dev/null || echo 'applied (status unreadable)')"
      else
        warn "sparkrun patch apply reported issues"
      fi
      rm -f "$_PSPK_OUT"
    fi
  else
    warn "patches NOT applicable at $HERMES_DIR — apply_patches.py gave:"
    patch_err_report "$_PCHK_ERR"
    warn "  re-check by hand: $PYBIN $BOOT_DIR/apply_patches.py --target $HERMES_DIR --set hermes --check"
  fi
  rm -f "$_PCHK_ERR" "$_PAPP_OUT" "$_PAPP_ERR"
fi

hdr "Install: enable HSCC plugins + toolsets"
# Seed the general plugin/toolset wiring in the Hermes ROOT config.yaml
# (plugins.enabled, toolsets, kanban, delegation, compaction, fallback
# provider). enable_plugins.py resolves the ROOT from HERMES_HOME itself:
# Hermes exports a profile-scoped home under a profile session, and the
# installer walks it up to the install root (pass --home to wire a profile
# deliberately).
#
# It is a deliberate NO-OP when config.yaml does not exist yet — Hermes owns
# that file and creates it on first run — so it reports "NOT WIRED" instead of
# exiting non-zero. Treat that as a warning, not success: reporting
# "✓ config wired" for a fresh machine where nothing was wired is exactly the
# silent gap this step exists to close.
if $DRY_RUN; then
  plan "config wiring: enable_plugins.py updates the Hermes ROOT config.yaml ($HERMES_HOME resolved up; --home for a profile wire)"
elif WIRED=$("$PYBIN" "$BOOT_DIR/enable_plugins.py" 2>/dev/null); then
  case "$WIRED" in
    *"NOT WIRED"*) warn "$WIRED" ;;
    *)             ok "config wired ($WIRED)" ;;
  esac
else
  warn "plugin/toolset enable reported issues"
fi

hdr "Install: pin Hermes settings (v1.1.0 changed defaults)"
# v1.1.0 flipped four default behaviors that are wrong for an unattended
# fleet; an ABSENT key now silently means the new default. pin_settings.py
# writes each value EXPLICITLY where the key is missing — an operator-set
# value is never rewritten — into the ROOT config.yaml and every profile
# config.yaml under it. The four pins (also the dry-run line below):
# display.prompt_suggestions=false (a model call per reply),
# plugins.auto_apply=false (our plugins are pinned by hscc),
# cron.proactive=false (cron runs only what we ask),
# goals.max_turns=20 (HF-01 row 4, 2.24.0: the fleet KEEPS the 20-turn budget;
# upstream raised its default to 250, so the value is pinned EXPLICITLY — a
# 60-turn trial runs only as an explicit per-operator override, never here),
# delegation.max_tasks_per_call=0 (HF-01 row 5: the many-helper-agents queue
# ships OFF — not proven against the 10/3 dispatch caps; an operator trial
# sets it per home),
# goals.max_turns: a value of EXACTLY 250 is the 2.23.0 stamp (that release
# wrote its then-default into every home that had none) — it converts to 20
# ONCE, named on the stage line, file backed up as today; any other number,
# 60 from a trial included, is an operator statement and stays.
# compression.prepare_ahead=true (HF-01 row 2: background long-chat summaries
# are a fleet decision — named so an upstream flip cannot silence them),
# lsp.enabled=false (HF-01 row 7: language servers ship OFF; the Dart/Python
# worker trial with Mac memory measured runs per operator home, never as a
# fleet-wide flip).
# Same deferral posture as config wiring: a home without config.yaml is
# Hermes' to create — the stage prints NOT WIRED, not a false ok.
if $DRY_RUN; then
  plan "settings pin: pin_settings.py writes display.prompt_suggestions=false, plugins.auto_apply=false, cron.proactive=false, goals.max_turns=20 (a 250 stamp from 2.23.0 converts once), delegation.max_tasks_per_call=0, compression.prepare_ahead=true, lsp.enabled=false where absent ($HERMES_HOME resolved up; --home for one profile)"
elif PIN_OUT=$("$PYBIN" "$BOOT_DIR/pin_settings.py" 2>&1); then
  case "$PIN_OUT" in
    *"NOT WIRED"*) warn "$PIN_OUT" ;;
    *)             ok "$PIN_OUT" ;;
  esac
else
  warn "settings pin reported issues — v1.1.0 defaults NOT pinned; check: $PYBIN $BOOT_DIR/pin_settings.py"
fi

hdr "Assert: memori fleet posture per orch profile (MEMORI-TRUTH 4/6)"
# WIRING (#935, above) makes memori true; ASSERTING it is what notices when a
# link broke anyway. assert_memori_fleet.py checks, per <project>-orch
# profile: memory.provider names the fleet provider (foreign provider =
# operator statement -> WARN, hands off), and the profile's memori_byodb
# plugin copy is byte-identical to the root's; then, globally: the memori
# SDK imports + a BYODB client initialises in every live managed env
# (throwaway db), and ONE recall probe round-trips a stored fact back out of
# the live db — whose FILE is only ever opened mode=ro (the SDK's recall
# writes an attribution row, so it runs on a temp online snapshot). Every
# hard failure is one named "[ASSERT-FAIL] profile=… assert=…" line. Like
# the memori SDK step, a failure only warns: memory degraded must not abort
# the rest of the install.
# AUDIT-memori-plugin F1/F2: the plugin-copy assert also compares the
# DEPLOYED root tree against $REPO_ROOT/memori_byodb — the payload THIS
# bootstrap is deploying from — so fleet-wide stale copies (the Dec-16
# 66/66 drift) can no longer pass profile-vs-root parity green.
if $DRY_RUN; then
  plan "memori asserts: $PYBIN $BOOT_DIR/assert_memori_fleet.py --hermes-home $HERMES_HOME --payload-source $REPO_ROOT/memori_byodb"
elif ASSERT_OUT=$("$PYBIN" "$BOOT_DIR/assert_memori_fleet.py" \
                    --hermes-home "$HERMES_HOME" \
                    --payload-source "$REPO_ROOT/memori_byodb" 2>&1); then
  ok "memori fleet posture holds on every orch profile"
else
  warn "memori assert failures:"
  printf '%s\n' "$ASSERT_OUT" | grep -E '^\[ASSERT-FAIL\]' || printf '%s\n' "$ASSERT_OUT"
fi

hdr "Install: gateway plist HSCC env (preserve, never clobber)"
# The gateway plist carries the hscc-owned EnvironmentVariables block (dispatch
# caps + memori augmentation route + pinned venv). RELEASE-PLAN §7e measured
# that Hermes' generate_launchd_plist() would drop it; the standing decision is
# NOT to regenerate the plist, so bootstrap RE-ASSERTS the block: fill-missing
# only (an operator-set value stays byte-identical), never creates a plist,
# fails closed on one it cannot parse. A real change backs up first and asks
# for the supervised-gateway reload — named by the VERB that performs it, not
# by restart_daemon.sh, which owns only com.hermes.hscc_daemon (BD-6: an
# operator who followed the old wording restarted the wrong service and
# believed the caps / memori-augment env had loaded).
if $DRY_RUN; then
  if PENV_DRY=$("$PYBIN" "$BOOT_DIR/preserve_gateway_env.py" --dry-run 2>/dev/null); then
    plan "gateway plist HSCC env: $PENV_DRY"
  else
    plan "gateway plist HSCC env: check FAILED this dry-run (would retry, plist left untouched)"
  fi
elif PENV_JSON=$("$PYBIN" "$BOOT_DIR/preserve_gateway_env.py" 2>/dev/null); then
  PENV_STATUS=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['status'])" _ "$PENV_JSON" 2>/dev/null || echo unknown)
  case "$PENV_STATUS" in
    no-plist)         ok "gateway plist: none installed (left absent)" ;;
    already-asserted) ok "gateway plist HSCC env: already asserted" ;;
    re-asserted)      ok "gateway plist HSCC env: RE-ASSERTED — reload the supervised gateway to load it: launchctl kickstart -k gui/\$UID/ai.hermes.gateway" ;;
    *)                warn "gateway plist HSCC env not checked ($PENV_STATUS)" ;;
  esac
else
  warn "gateway plist env check failed — plist left untouched (run: $PYBIN $BOOT_DIR/preserve_gateway_env.py)"
fi

hdr "Install: agent instructions (SOUL + ops personality)"
if $DRY_RUN; then
  plan "SOUL/personality: install_soul.py updates the Hermes ROOT SOUL.md + personality ($HERMES_HOME resolved up; --home for a profile wire)"
else
INSTR=$("$PYBIN" "$BOOT_DIR/install_soul.py" 2>/dev/null) && ok "$INSTR" || warn "SOUL/personality update reported issues"
fi

hdr "Install: ensure kanban review feature in Hermes runtime"
# Re-apply the kanban_submit_review / auto_review feature (upstream PR #43425)
# if a hermes update dropped it. Idempotent + safe (refuses a dirty repo, aborts
# on conflict). No-op once the PR merges upstream. Non-fatal: warn, not die.
if $DRY_RUN; then
  plan "kanban review feature: ensure_review_feature.py re-applies PR #43425 into $HERMES_HOME/hermes-agent if missing"
elif REVIEW_JSON=$("$PYBIN" "$BOOT_DIR/ensure_review_feature.py" 2>/dev/null); then
  REVIEW_STATUS=$("$PYBIN" -c "import sys,json;print(json.loads(sys.argv[2])['status'])" _ "$REVIEW_JSON" 2>/dev/null || echo unknown)
  case "$REVIEW_STATUS" in
    already_present|applied|skipped_missing) ok "kanban review feature: $REVIEW_STATUS" ;;
    *) warn "kanban review feature not ensured ($REVIEW_STATUS) — auto_review may be inactive; see PR #43425" ;;
  esac
else
  warn "ensure_review_feature failed — auto_review may be inactive"
fi

hdr "Install: gateway launchd plist invariants"
# Re-assert the HSCC invariants on the gateway's launchd job definition: the
# unscoped Label every supervisor transport and restart hint names, the
# runtime-venv ProgramArguments, and the HSCC EnvironmentVariables block the
# gateway's children inherit (see ensure_gateway_plist.py for why each one
# matters and what a Hermes-side regen is measured to do to all three).
# THIS STAGE IS READ-ONLY: a plist edit is not a reload, and loading or
# unloading the fleet's own job stays an operator action, so the repair needs
# an explicit --apply by hand. Non-fatal: warn, not die.
GP="$BOOT_DIR/ensure_gateway_plist.py"
GP_HINT="$PYBIN $GP --apply"
if $DRY_RUN; then
  plan "gateway plist: $GP --apply re-asserts the HSCC Label, ProgramArguments and EnvironmentVariables on the gateway's launchd job (backup-then-replace; the reload itself stays an operator action)"
elif GP_OUT=$("$PYBIN" "$GP" 2>&1); then
  GP_LINE=$(printf '%s\n' "$GP_OUT" | tail -1)
  ok "gateway plist: ${GP_LINE#*|}"
else
  GP_RC=$?
  GP_LINE=$(printf '%s\n' "$GP_OUT" | tail -1)
  case "$GP_RC" in
    10) warn "gateway plist drifted: ${GP_LINE#*|} — nothing written; review, then run: $GP_HINT" ;;
    *)  warn "gateway plist not checked (${GP_LINE#*|}) — run: $GP" ;;
  esac
fi

hdr "Install: default trigger rules"
# Seed ~/.hscc/triggers.json with default alert rules (idempotent: only adds
# rules whose id is not already present, preserves operator edits). Non-fatal.
if $DRY_RUN; then
  plan "trigger rules: install_triggers.py seeds defaults into $HSCC_DIR/triggers.json"
elif TRIG_JSON=$("$PYBIN" "$BOOT_DIR/install_triggers.py" 2>/dev/null); then
  TRIG_TOTAL=$("$PYBIN" -c "import sys,json;d=json.loads(sys.argv[2]);print(d.get('total',0))" _ "$TRIG_JSON" 2>/dev/null || echo 0)
  TRIG_ADDED=$("$PYBIN" -c "import sys,json;d=json.loads(sys.argv[2]);print(len(d.get('added',[])))" _ "$TRIG_JSON" 2>/dev/null || echo 0)
  ok "trigger rules installed (${TRIG_TOTAL} total, added ${TRIG_ADDED})"
else
  warn "trigger rules install failed (~/.hscc/triggers.json may be missing default rules)"
fi

hdr "Install: node-recovery sysctls (panic-to-reboot)"
# A node that hard-froze on 2026-10-27 had to be power-cycled by hand: Sparks
# have no BMC, and with kernel.panic=0 a kernel-level wedge never self-resets.
# This stage installs /etc/sysctl.d/90-hscc-autoreboot.conf on every cluster
# node over the sparkrun ssh path (root via sudo -n), verifies every value by
# READ-BACK, and never clobbers an operator-edited file (drift is reported,
# the doctor surfaces it red). Opt out with
# ~/.hscc/cluster.json -> {"node_recovery": {"autoreboot": false}}.
# Non-fatal: an unreachable/refusing node warns loudly with per-node detail;
# the rest of the install (and the other nodes) still complete.
if $SKIP_NODE_RECOVERY; then warn "skipped (--skip-node-recovery)"
elif $DRY_RUN; then
  plan "node-recovery sysctls: install_autoreboot.py --apply --hosts $HOSTS (drop-in + sysctl --system + read-back; the live run needs --apply, without it the module only plans)"
else
  # 2>&1 keeps a transport traceback visible in the report instead of lost;
  # the summariser below picks the LAST line that parses as JSON, so noise
  # cannot turn a good result into a false "not verified".
  if AR_JSON=$("$PYBIN" "$BOOT_DIR/install_autoreboot.py" --apply --hosts "${HOST_ARR[@]}" 2>&1); then
    AR_STATUS=$("$PYBIN" -c '
import json, sys
raw = sys.argv[1]
d = None
for line in reversed(raw.splitlines()):
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        d = json.loads(line)
    except ValueError:
        continue
    break
if not isinstance(d, dict):
    print("WARN|unparseable output — run: hscc-bootstrap/install_autoreboot.py --apply --hosts ... manually")
    sys.exit(0)
if d.get("skipped_reason"):
    print("OK|node-recovery sysctls skipped — " + str(d["skipped_reason"]))
    sys.exit(0)
rs = d.get("results") or []
armed = [r for r in rs if r["action"] in ("installed", "unchanged", "live-reapplied")]
drift = [r for r in rs if r["action"] == "drift"]
failed = [r for r in rs if r["action"] == "failed"]
summary = ("node-recovery sysctls armed+read-back-verified on %d/%d node(s) "
           "(panic=10, panic_on_oops=1, softlockup_panic=1, hung_task_panic=1, "
           "hung_task_timeout_secs=600)" % (len(armed), len(rs)))
# Honest signals: a stage where ANY node failed or nothing got armed leads with
# WARN — an OK line here would present a broken fleet as protected.
if failed or not armed:
    print("WARN|" + summary)
else:
    print("OK|" + summary)
for r in drift:
    print("WARN|%s: %s" % (r.get("host"), r.get("note") or "drop-in drifted"))
for r in failed:
    print("WARN|%s: %s" % (r.get("host"), r.get("error") or "failed"))
if not rs:
    print("WARN|no nodes were checked — is the sparkrun cluster configured?")
elif failed:
    print("WARN|some nodes FAILED — those nodes can still wedge without rebooting")
' "$AR_JSON" 2>/dev/null)
    [ -z "$AR_STATUS" ] && AR_STATUS="WARN|summary unavailable — run: $PYBIN $BOOT_DIR/install_autoreboot.py --apply --hosts $HOSTS"
    while IFS= read -r AR_LINE; do
      case "$AR_LINE" in
        OK\|*)   ok "${AR_LINE#OK|}" ;;
        WARN\|*) warn "${AR_LINE#WARN|}" ;;
        *)       warn "$AR_LINE" ;;
      esac
    done <<< "$AR_STATUS"
  else
    warn "node-recovery sysctls FAILED to run — nodes may still never reboot on a kernel wedge. Run: $PYBIN $BOOT_DIR/install_autoreboot.py --apply --hosts $HOSTS"
  fi
fi

hdr "Install: tmux (iOS chat reachability)"
# The iOS app types into the project's REPL *pane* (hscc-api/repl_inject),
# so tmux is not optional for the phone → terminal path: a REPL started
# outside tmux is invisible to the app (messages would go to a hidden
# serve session). bootstrap checks the tool exists and shows the current
# REPL split — which chats the phone can reach RIGHT NOW (IN_TMUX) and
# which it cannot (OUTSIDE_TMUX). Report-only: installing tmux stays the
# operator's call (brew), same posture as the launchd opt-in below.
if ! command -v tmux >/dev/null 2>&1; then
  warn "tmux is NOT installed — the iOS app cannot deliver into any REPL (brew install tmux)"
else
  ok "tmux present ($(command -v tmux)) — chat opened OUTSIDE tmux would be invisible to the iOS app"
  # One matcher for both doors: the helper loads the installed
  # flightdeck/core/tmux_chat.py (same code `hscc project chat` uses to
  # decide where the chat opens), so bootstrap never re-implements ps/tmux
  # discovery and cannot drift from it.
  TMUX_REPL_JSON=$("$PYBIN" "$BOOT_DIR/tmux_repl_report.py" "$REPO_ROOT" 2>/dev/null) \
    || TMUX_REPL_JSON=""
  if [ -z "$TMUX_REPL_JSON" ]; then
    warn "REPL/tmux visibility report unavailable (run: $PYBIN $BOOT_DIR/tmux_repl_report.py $REPO_ROOT)"
  elif printf '%s' "$TMUX_REPL_JSON" | grep -q '^TMUX_UNVERIFIED '; then
    # The helper itself could not consult tmux/ps — say so, never render an
    # unverifiable world as "no REPLs running".
    warn "REPL/tmux visibility UNVERIFIED: $(printf '%s\n' "$TMUX_REPL_JSON" | grep '^TMUX_UNVERIFIED ' | head -1)"
  else
    IN_N=$(printf '%s\n' "$TMUX_REPL_JSON" | grep -c '^IN_TMUX ' || true)
    OUT_N=$(printf '%s\n' "$TMUX_REPL_JSON" | grep -c '^OUTSIDE_TMUX ' || true)
    [ "$IN_N" -gt 0 ]  && ok  "REPLs in tmux (iOS can reach them): $(printf '%s\n' "$TMUX_REPL_JSON" | grep '^IN_TMUX ' | awk '{print $2}' | paste -sd ' ' -)"
    [ "$OUT_N" -gt 0 ] && warn "REPLs OUTSIDE tmux (iOS messages would MISS them — reopen with 'hscc project chat <project>'): $(printf '%s\n' "$TMUX_REPL_JSON" | grep '^OUTSIDE_TMUX ' | awk '{print $2}' | paste -sd ' ' -)"
    [ "$IN_N" -eq 0 ] && [ "$OUT_N" -eq 0 ] && ok "no REPL chats running right now — 'hscc project chat <project>' opens one inside tmux"
  fi
fi

hdr "Install: API boot-resilience (opt-in)"
# Nothing is written or loaded here. The API normally runs from a PID-file
# start that does NOT survive a reboot (iPhone goes offline). `hscc api
# install-service` writes a launchd unit when the operator wants boot+crash
# resilience; bootstrap only reports the current state and the command.
if [ "$(uname -s)" = "Darwin" ]; then
  if [ -f "$HOME/Library/LaunchAgents/com.hscc.api.plist" ]; then
    ok "launchd unit present (opt-in already taken) — check: launchctl print gui/\$UID/com.hscc.api"
  else
    ok "launchd unit not installed (API won't survive reboot) — opt in: hscc api install-service"
  fi
fi

hdr "Install: daemon"
if $SKIP_DAEMON; then warn "skipped"; else
  if $DRY_RUN; then
    # (t_bc5a3fee) Wording stays free of the helper's literal invocation path:
    # the restart-wiring pins (test_restart_daemon.py) count occurrences of it.
    if [ "$(uname -s)" = "Darwin" ]; then
      plan "daemon: bash $PLUGINS/hscc_daemon/launchd-setup.sh (writes ~/Library/LaunchAgents) + daemon restart"
    else
      plan "daemon: bash $PLUGINS/hscc_daemon/systemd-setup.sh (writes the systemd user unit) + daemon restart"
    fi
  else
    if [ "$(uname -s)" = "Darwin" ]; then
      DAEMON_SETUP="$PLUGINS/hscc_daemon/launchd-setup.sh"
    else
      DAEMON_SETUP="$PLUGINS/hscc_daemon/systemd-setup.sh"
    fi
    bash "$DAEMON_SETUP" >/dev/null 2>&1 && ok "daemon installed + started" || warn "daemon setup reported issues (run $DAEMON_SETUP manually)"

    # Restart the daemon so freshly-installed code is ALWAYS loaded. The setup
    # script above leaves an ALREADY-RUNNING daemon alone, so without this the new
    # plugin code never loads (observed live: an 8-day-old process running while
    # the fresh autodown loop sat unloaded — cost real debugging time twice).
    # Non-fatal: a failed restart warns but never aborts the install. Safety: the
    # new daemon re-runs autodown.resume_from_restart on startup, so a restart can
    # never strand a down/waking fleet, and we never touch autodown/watchdog state.
    if RESTART_OUT=$("$BOOT_DIR/restart_daemon.sh" 2>&1); then
      ok "$RESTART_OUT"
    else
      warn "$RESTART_OUT"
    fi
  fi
fi

# ── Summary ────────────────────────────────────────────────────────────────
hdr "Install: main orchestrator pane"
# hscc main start (reuses a running pane; no tmux server => prints the command)
start_main_orchestrator

hdr "Done"
if $DRY_RUN; then
  ok "DRY RUN complete — NOTHING was installed (every planned write is above, marked '→ plan:')."
  say "Re-run without --dry-run to perform these writes."
else
ok "HSCC installed. Models are NOT running yet."
say "Bring a model up:  sparkrun run $RECIPE --cluster $CLUSTER_NAME --hosts $ORCH --port 8000 --ensure"
say "Start the Hermes gateway if not running, then message it to dispatch work."
say "Worker load-balancer: once worker models are up, the daemon starts the"
say "  sparkrun LiteLLM proxy on :4000 (role workers + subagents balance across"
say "  worker GPUs through it). Role profiles already point at it."
fi
