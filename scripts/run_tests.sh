#!/usr/bin/env bash
# Run the HSCC test suite.
#
# HSCC ships EIGHT INDEPENDENT plugins (hscc-bootstrap, hscc-commands,
# hscc-roles, hscc-cluster, hscc-project, hscc_daemon, sparkrun-hermes,
# hscc-api). Their dirs are deployed
# standalone into ~/.hermes/plugins, so several are hyphenated (not importable
# package names) and each tests/conftest.py puts its OWN dir on sys.path and
# imports its module bare (`import clusterlib`, `import __init__`, `import
# fleet`). Collected together in a single pytest process those bare names
# collide in sys.modules and leak sys.path between dirs — a handful of tests
# then fail purely on collection order. Each dir is green on its own, so we run
# one pytest process PER dir (true isolation, matching how they deploy) and
# aggregate. Exit non-zero if any dir fails.
#
# Usage:  scripts/run_tests.sh [extra pytest args...]
#         HSCC_TEST_LEGS="hscc-api scripts"  run ONLY those legs (see the leg
#         selection block below for the full contract; unknown names exit 64
#         rather than running a subset silently).
#         HSCC_TEST_PARALLEL=N  run N legs at a time. UNSET or empty = the
#         DEFAULT (2, since t_97013930); 1 or 0 = the SERIAL path, the
#         pre-concurrency runner plus one self-reporting line; N>=2 packs to N.
#         See the bounded leg concurrency block below for what the default is
#         measured against and what would move it back to 1.
#         HSCC_TEST_LEGS="loadstress"  the STRESS leg: re-runs every case
#         pytest.ini marks `loadstress` N repeats deep under bounded CPU
#         pressure owned by scripts/load_burners.sh (scripts/loadstress_leg.py
#         owns the rest). It is selectable and never part of the default roster,
#         and every roster leg above deselects those cases with
#         `-m "not loadstress"` — so a normal gate never pays for the repeats,
#         and nothing that only fails under load is left to the queue gate to
#         discover. Measured load, budgets and how to raise the pressure:
#         docs/testing/loadstress-leg.md.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${HSCC_TEST_PY:-$HOME/.hermes/hermes-agent/venv/bin/python}"
[ -x "$PY" ] || PY="python3"

# ━━━ the sibling interpreter is THIN on purpose (t_02c98915) ━━━━━━━━━━━━━━━
# HSCC_TEST_PY exists so the suite can be run under a second CPython (the
# dual-interpreter stamp: hermes' own venv, then e.g. ~/miniconda3/envs/p313).
# That sibling is a THIN pytest env — pytest, and not hermes' runtime deps. It
# is thin by design: hermes resolves its own dependency generation at runtime
# (see the execv guard below, t_82fa20f5), so a hand-maintained second copy of
# those deps drifts, and drift shows up as wrong-green rather than red.
#
# Some tests therefore cannot run there AT ALL: they build a real
# ``hermes_state.SessionDB``, or drive ``hermes_cli.kanban_db`` / hermes' profile
# predicates through the production resolvers, and hermes' own imports need
# ruamel.yaml (hermes_yaml), which the thin env lacks. Those tests SKIP, with the
# import error itself as the reason, through ONE probe module per leg — one
# function per capability there, so two capabilities cannot drift to two
# postures (t_02c98915, and t_2cc3d482 for the second hscc-api capability):
#
#   hscc_daemon   tests/real_hermes.py   require_real_hermes /
#                                        real_predicate_or_skip
#   hscc-project  tests/test_session_discovery.py::_require_hermes_state,
#                 tests/test_mcp_server.py::_hermes_kanban_error
#   hscc-roles    tests/hermes_gap.py    require_hermes_cli_profiles (hermes'
#                                        own profile resolver — what
#                                        rolelib.native_profiles_dir resolves
#                                        through) / require_hermes_cli_config_writer
#                                        (``hermes_cli.config``: the round-trip
#                                        writer generator.py delegates to)
#   hscc-api      tests/hermes_gap.py    require_hermes_state (SessionDB) /
#                                        require_hermes_profile_library
#                                        (``hermes_cli.profiles``: resolver +
#                                        writer, test_profile_root.py) /
#                                        require_hermes_persistence_doors
#                                        (``persistence.conversation``: the
#                                        1.0.2 public read doors the
#                                        routes_activity scan builds its
#                                        requests from, t_b66740cd)
#   hscc-cluster  tests/hermes_gap.py    require_hermes_kanban_board (the board
#                                        trio: schema + ``connect`` + dispatcher) /
#                                        require_hermes_cli_plugins (VALID_HOOKS +
#                                        invoke_hook) /
#                                        require_hermes_cli_plugin_dispatcher
#                                        (``plugins_dispatch``: hermes' own hook
#                                        binder) / require_hermes_cli_profiles
#                                        (the active-profile resolver) /
#                                        require_child_ran_hermes (the same board
#                                        capability asked of the CHILD a case
#                                        spawns — not of this process)
#
# Enforced, not asserted: one guard per leg that has a probe —
# hscc-api/tests/test_hermes_gap_single_posture.py,
# hscc-roles/tests/test_hermes_gap_single_posture.py and
# hscc-cluster/tests/test_hermes_gap_single_posture.py each sweep THEIR OWN leg for
# a private copy of a probe (the shape this block exists to prevent was measured
# in each of those legs) and fail if this roster and the probe modules disagree in
# either direction. THIS BLOCK is the live authority for which probes exist; the
# audit page below is the dated measurement of record.
#
# THE STAMP RULE. Under a sibling interpreter a leg is GREEN when the only
# non-passing lines are skips whose reason names the missing hermes import
# (`-rs`, below, is what makes them visible). So:
#   * a FAILED test in a sibling leg is a REGRESSION — or one of the gated
#     tests failing for a reason that is not "hermes not importable", which is
#     also a finding, not an environment artefact;
#   * a NEW skip that does not name that reason is a test that quietly stopped
#     running: make the same gate decision deliberately, do not let a bare
#     ``skip()`` become the default answer;
#   * never "fix" a red sibling leg by installing hermes' deps into the sibling
#     env. That is the option this repo considered and rejected; the measurement,
#     the 21-test roster and the reasoning are in
#     docs/audits/sibling-interpreter-hermes-gap_t_02c98915.md — a dated record
#     of why, with an amendment block naming what changed since it was measured
#     (two families added, one private posture folded in). Which probes exist
#     TODAY is the block above, not that page.
# Compare legs one-dir-per-process, exactly as this loop does — a merged-dir
# baseline counts cross-file isolation failures as environment failures and gives
# a wrong answer (see the header above, and
# hscc_daemon/tests/test_hermes_cli_import_isolation.py).
#
# What the sibling leg loses is stated plainly: it does not exercise
# hermes-integration code paths. It never did on a thin env — that test simply
# used to fail instead of saying so.

# ━━━ no mid-run interpreter swap (t_82fa20f5) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# A pytest process must never replace its own image mid-suite. It can: a
# deferred import chain inside hermes_state's write path
# (append_messages_batch -> _display_dedupe_key -> context_compressor
# ._is_synthetic_compression_user_turn -> `from agent.conversation_loop import`
# -> agent.process_bootstrap -> hermes_bootstrap) reaches hermes_bootstrap's
# MODULE-LEVEL launch preparation, which calls
# `os.execv(selected_python, relaunch_command(...))` (hermes_bootstrap.py:599)
# when the running interpreter is not the selected dependency generation.
# execv discards the running session: no summary, no FAILED lines, no traceback
# on either stream — just rc=1. Measured on this host at origin/main 882b40cf:
# `pytest hscc-api/tests` died inside test_gateway_backfill.py::
# test_backfill_seeds_full_history with 0 bytes on stdout AND stderr, and
# `pytest hscc-bootstrap/tests` died at its 1161st of 1164 tests inside
# test_video_gen_openai_compat_e2e.py — the two "legs that never finish".
# `prepare_launch` honours HERMES_DISABLE_LAZY_INSTALLS (venv_sync.py:456) and
# returns None, so the guard below removes the hazard instead of hiding it: if
# the selected generation really is stale, an import now fails loudly with an
# ImportError naming the package, which is what a test harness should report.
export HERMES_DISABLE_LAZY_INSTALLS="${HERMES_DISABLE_LAZY_INSTALLS:-1}"

# ── no per-test 5 s compaction probe (t_ecb84764) ───────────────────────────
# enable_plugins.enable() ends with a REAL `urlopen(timeout=5)` sanity-probe of
# the fleet compaction endpoint. That is right for bootstrap on a real machine.
# It is not right for a test suite: hscc-bootstrap/tests/conftest.py pins
# HSCC_SERVING_JSON at a missing file for determinism, which selects the
# FALLBACK COMPACT_URL, and that address is unreachable rather than refused
# (refused returns instantly, unreachable burns the whole timeout). So every
# test calling enable() paid 5.04 s of dead wall time — 66 cases = 333 s, 48 %
# of the 700 s hscc-bootstrap leg — and tests that shell out to the real
# bootstrap.sh paid it again per stage. Full measurement: changelog.d entry.
# Set in the RUNNER (not just an autouse fixture) because the children need it
# too: a monkeypatch only reaches this process, and half the cost is in
# subprocess-spawning tests. Read per call in _skip_compaction_probe(); the
# operator path still probes, because nothing here exports it outside the suite.
export HSCC_SKIP_COMPACT_PROBE="${HSCC_SKIP_COMPACT_PROBE:-1}"

# ━━━ one fastembed model cache per host (t_317a0f30) ────────────────────────
# The memori SDK vendors the Rust `fastembed` crate, whose model cache defaults
# to the RELATIVE path `.fastembed_cache` — the cwd of whichever process loaded
# it. Measured on this host before the fix: nine such roots, 88,984 KB each
# (782 MB), one model (`Qdrant/all-MiniLM-L6-v2-onnx`, sha256-identical blobs),
# scattered over agent workspaces, `gateclerk` worktrees, `hermes-agent`, and
# the ROOT OF THIS REPO — that last one is a leg: `run_tests.sh` runs pytest
# with the repo root as cwd, so every full-suite run could mint another 87 MB
# here. The provider pins this itself (`memori_byodb/_cache_env.py`, the durable
# fix — see docs/audits/fastembed-cache-dir-t_317a0f30.md); the runner pins it
# too because a leg must not have to import the provider to keep 87 MB out of
# the tree it is testing, and legs reach the SDK directly (e.g. anything calling
# `memori.embed_texts`). `:-` keeps an operator's own value.
#
# Pinned by scripts/tests/test_run_tests_fastembed_cache.py, which extracts this
# exact block and runs it under bash against a tmp HOME.
if [ -n "${HOME:-}" ]; then
  export FASTEMBED_CACHE_DIR="${FASTEMBED_CACHE_DIR:-$HOME/.cache/fastembed}"
  mkdir -p "$FASTEMBED_CACHE_DIR" 2>/dev/null || true
fi

# ━━━ raise the fd soft ceiling toward the hard one (t_09d7936c) ─────────────
# WHY. The merge queue's gate is spawned by the hscc daemon, which inherits
# launchd's SOFT RLIMIT_NOFILE — `launchctl limit maxfiles` is 256/unlimited on
# this host — while an operator/worker interactive shell carries a 4096 soft.
# A leg's fd pressure is per-process and cumulative, and the `hscc_daemon` leg
# runs ~5.9k spawn-heavy cases, so the same tree can go green from a worker
# shell (soft 4096) and hit EMFILE inside the queue's 256. Measured, kept as
# raw evidence (.gate-tails/hscc/pr1116-attempt1-20261226T034650.txt): 1 F at
# 89 %, ~200 cascading E, and pytest itself dying at sessionfinish inside
# `_pytest/tmpdir.py::cleanup_dead_symlinks` — `OSError: [Errno 24] Too many
# open files` — which is why the red rc=1 carried no FAILED line for the
# digest to anchor on: the short summary never got to print.
# WHY THE RUNNER. Same argument as the HOME seal and the board-pin scrub
# below: this is runner-level env normalisation — a monkeypatch cannot reach
# leg children, and the fix must cover EVERY caller's posture, not just the
# shell that happens to type first. Best-effort by design (fleet rule): a
# refused raise keeps today's posture and never fails the gate.
# CONTRACT (pinned by scripts/tests/test_run_tests_fd_ceiling.py):
#   a numeric soft below the goal is raised to min(hard, 10240); an
#   "unlimited"/numeric hard and a refused/no-op raise change nothing; and a
#   raise that actually moves the limit prints exactly one `fd ceiling:` line,
#   so a reader of a redirected gate log can attribute the leg outcomes to the
#   fd posture they ran under (the same honesty rule as `HOME seal:`).
# NOTE `-Sn`, never bare `-n`: on this bash a bare `ulimit -n V` sets soft AND
# hard, so a raise to 10240 would permanently cap the leg's hard limit too —
# and a lowered hard can never be raised back (measured: `ulimit -n 256` in a
# 4096/unlimited shell leaves 256/256, unraisable even to the original
# unlimited). This block may only ever RAISE the soft toward the hard, never
# move the hard.
FD_GOAL=10240
FD_SOFT="$(ulimit -Sn 2>/dev/null || true)"
FD_HARD="$(ulimit -Hn 2>/dev/null || true)"
case "$FD_SOFT" in
  ''|*[!0-9]*) ;;  # unlimited or an unparseable shape: leave it alone
  *)
    FD_WANT="$FD_GOAL"
    case "$FD_HARD" in
      ''|*[!0-9]*) ;;                        # unlimited hard: aim at the goal
      *) [ "$FD_HARD" -lt "$FD_WANT" ] && FD_WANT="$FD_HARD" ;;
    esac
    if [ "$FD_WANT" -gt "$FD_SOFT" ] 2>/dev/null; then
      if ulimit -Sn "$FD_WANT" 2>/dev/null; then
        echo "fd ceiling: RLIMIT_NOFILE soft ${FD_SOFT} -> $(ulimit -Sn) (hard=${FD_HARD}, goal=${FD_GOAL})"
      else
        echo "fd ceiling: raise of soft ${FD_SOFT} to ${FD_WANT} refused — running at the existing limit"
      fi
    fi
    ;;
esac
# fd-ceiling block end — extraction sentinel for
# scripts/tests/test_run_tests_fd_ceiling.py; keep this line, do not reword it.

# ━━━ roster-wide HOME seal for every leg (t_2b2a6c3b) ━━━━━━━━━━━━━━━━━━━━━━━
# WHY. A leg that resolves a default path through ``~`` reads the OPERATOR's
# machine, passes locally, and is red (or silently skipped) on a CI runner whose
# HOME is empty. That class hid #593 and then produced this card's two measured
# deltas: `hscc-project` red (`UnknownProjectError: unknown project 'hscc'`,
# #593's resolver reached from a test) and `hscc-cluster`'s two source
# cross-checks turning into SKIPS whose reason named `<sealed-home>/sparkrun/…`.
# `hscc-roles` is sealed in its own conftest (PR #595, `ca2aa8d2`) — necessary but
# not sufficient: the seal belongs in the runner because ONLY the runner reaches
# every leg child (the same argument that puts the kanban-pin scrub and
# HSCC_SKIP_COMPACT_PROBE here rather than in a fixture), and because the other
# eleven legs have no seal of their own.
#
# WHY HERE IN THE FILE. Two lines above derive a value from HOME — `PY` from
# `${HSCC_TEST_PY:-$HOME/.hermes/…}` and the FASTEMBED_CACHE_DIR block — so the
# seal goes AFTER both and before any leg child is spawned: the runner keeps the
# values it needs, every leg and every child a leg spawns sees one HOME.
#
# WHY /tmp AND WHY IT IS REFUSED INSIDE THE LOGIN HOME. The empty home is created
# under `/tmp` explicitly, not `$TMPDIR` (macOS puts TMPDIR under /var/folders/…,
# and a second answer to "where does a CI-shaped home live" is how an earlier
# roster run lied: a HOME containing the token `/Users` keeps a
# `'/Users' in argv[2]`-style escape hatch green). A home inside the login home is
# refused outright — hermes resolves a home under `~/.hermes` back to the live
# root (t_d39c720e), so a "sealed" home there is not sealed and would read as one.
#
# WHY THE ROOT IS DECIDED BEFORE mktemp (t_9c1ff8e1). On a host whose login home IS
# `/tmp` — the Linux/CI default shape, and what `HSCC_TEST_LEGS=<bogus>` met on #606's
# own CI — the two rules above are mutually unsatisfiable: every dir `mktemp` can make
# under `/tmp` is inside the login home, so the refusal fired rc 3 BEFORE leg selection
# and the roster could not run at all, nor reject a typo'd leg with its contracted 64.
# So when `/tmp` is inside the login home the root becomes `/var/tmp` — the other
# literal, still never `$TMPDIR`, still subject to the same refusal (a host that
# contains BOTH has nowhere to seal and still gets rc 3). The decision reads ONLY
# `$SUITE_REAL_HOME`, and never what `mktemp` answered: a fallback triggered by the
# refusal would swallow the refusal itself, and the guard below would stop being a
# guard (pinned both ways in scripts/tests/test_run_tests_home_seal.py).
#
# WHY THE RUNNER PRINTS THE PATH. A roster log has to prove its own posture: the
# `sealed HOME=` line is what makes a `1164 passed, 5 skipped` line attributable
# to the seal rather than to whatever else the machine looked like.
#
# The seal is a posture, not a sandbox: `HSCC_TEST_NO_SEAL=1` restores the
# operator's HOME in one env var (a developer debugging a HOME-dependent case
# should not have to edit the runner), and the pin test runs both arms.
SUITE_REAL_HOME="${HOME:-}"
if [ "${HSCC_TEST_NO_SEAL:-0}" = "1" ]; then
  echo "HOME seal: DISABLED (HSCC_TEST_NO_SEAL=1) — legs run with the operator's HOME"
else
  # The root is decided from the LOGIN HOME alone, before mktemp runs — the two
  # literals below are the whole answer, never `$TMPDIR` and never "whatever mktemp
  # answered" (see WHY THE ROOT IS DECIDED BEFORE mktemp above). The literals stay
  # spelled out per branch rather than folded into one `$SUITE_HOME_ROOT/template`
  # argument on purpose: `mktemp -d /tmp/hscc-suite-home-XXXXXX` is the string
  # scripts/tests/test_run_tests_home_seal.py pins, and a rewrite that hides it makes
  # that guard parse a shape it no longer checks.
  SUITE_HOME_ROOT="/tmp"
  case "/tmp" in
    "$SUITE_REAL_HOME"|"$SUITE_REAL_HOME"/*)
      SUITE_HOME_ROOT="/var/tmp"
      echo "HOME seal: /tmp is inside the login home ($SUITE_REAL_HOME) — sealing under /var/tmp instead" ;;
  esac
  if [ "$SUITE_HOME_ROOT" = "/var/tmp" ]; then
    SUITE_HOME="$(mktemp -d /var/tmp/hscc-suite-home-XXXXXX 2>/dev/null || true)"
  else
    # Set here, not only above: the branch that runs THIS mktemp is the branch that
    # owns the root the banner names, so no third value can leave the log naming a
    # root the path does not live under.
    SUITE_HOME_ROOT="/tmp"
    SUITE_HOME="$(mktemp -d /tmp/hscc-suite-home-XXXXXX 2>/dev/null || true)"
  fi
  if [ -z "$SUITE_HOME" ] || [ ! -d "$SUITE_HOME" ]; then
    # Fail CLOSED: running the roster unsealed while claiming otherwise is the
    # worse outcome, so an inability to seal stops the run before leg 1.
    echo "run_tests.sh: cannot create the sealed HOME under $SUITE_HOME_ROOT — refusing to run the roster unsealed" >&2
    exit 3
  fi
  case "$SUITE_HOME" in
    "$SUITE_REAL_HOME"/*)
      echo "run_tests.sh: refusing a sealed HOME inside the login home: $SUITE_HOME" >&2
      exit 3 ;;
  esac
  export HOME="$SUITE_HOME"
  export USERPROFILE="$SUITE_HOME"   # pathlib/expanduser readers on a Windows host
  echo "HOME seal: HOME=USERPROFILE=$SUITE_HOME (empty dir under $SUITE_HOME_ROOT; HSCC_TEST_NO_SEAL=1 opts out)"
  # Declared, not discovered. `hscc-cluster`'s two source cross-checks compare the
  # staged media recipes against sparkrun SOURCE, which a deployed plugin dir
  # cannot import and CI does not have; their seam is `SPARKRUN_SRC`
  # (t_2b2a6c3b, PR #604). Declaring the machine's own checkout keeps that
  # coverage running under the seal instead of retiring it as a skip — and the
  # runner exports ONLY that path, never the operator's home, so the seal stays a
  # seal. An operator's own `SPARKRUN_SRC` always wins (``${VAR:-}`` test below).
  if [ -z "${SPARKRUN_SRC:-}" ] && [ -n "$SUITE_REAL_HOME" ] &&
     [ -d "$SUITE_REAL_HOME/sparkrun/src/sparkrun" ]; then
    export SPARKRUN_SRC="$SUITE_REAL_HOME/sparkrun/src/sparkrun"
    echo "HOME seal: declared SPARKRUN_SRC=$SPARKRUN_SRC (this machine's sparkrun checkout)"
  fi
  # The Hermes AGENT SOURCE tree, same rule and same reasoning as SPARKRUN_SRC above.
  # Cases that consult the live `hermes_cli` / kanban board resolve it from
  # `~/.hermes/hermes-agent` by default, and their own skip reason says "Set
  # HERMES_AGENT_PATH if it lives elsewhere" — the seam already exists and is honoured in
  # production (hscc-roles/hscc.py:398, hscc-cluster/workflow.py:594,
  # hscc_daemon/autodown.py:875). What a seal removes is the DEFAULT, not the capability,
  # so the runner declares the machine's tree. Measured at 96a9f38a without this line:
  # `hscc-project/tests/test_mcp_server.py:176` (standup's watermark read) and three
  # `hscc_daemon` cases retire as skips under the seal. The path, never the home.
  if [ -z "${HERMES_AGENT_PATH:-}" ] && [ -n "$SUITE_REAL_HOME" ]; then
    for _agent_candidate in "$SUITE_REAL_HOME/.hermes/hermes-agent" "$SUITE_REAL_HOME/src/hermes-agent"; do
      if [ -d "$_agent_candidate/hermes_cli" ]; then
        export HERMES_AGENT_PATH="$_agent_candidate"
        echo "HOME seal: declared HERMES_AGENT_PATH=$HERMES_AGENT_PATH (this machine's Hermes agent source)"
        break
      fi
    done
  fi
  # The homebrew TAP checkout, third instance of the same rule. `scripts`'
  # formula-drift guard reads it through `bump_formula.py`'s documented seam
  # (`--tap`, else $HSCC_TAP_DIR, else ~/dev/homebrew-hscc — scripts/bump_formula.py:529),
  # so under a seal it loses its default and FOUR cases retire: measured at 96a9f38a,
  # `HSCC_TEST_LEGS=scripts` went 601 passed / 5 skipped -> 598 passed / 8 skipped with
  # the reason naming the two candidates it looked at and "Set HSCC_TAP_DIR to a
  # pom11/homebrew-hscc checkout to arm this guard". Declaring the machine's own tap
  # re-arms the guard; a host without one still skips honestly (and the guard does not
  # clone — a repo test that needs the network to satisfy itself is not a guard).
  if [ -z "${HSCC_TAP_DIR:-}" ] && [ -n "$SUITE_REAL_HOME" ]; then
    for _tap_candidate in "$SUITE_REAL_HOME/dev/homebrew-hscc" "$SUITE_REAL_HOME/.cache/hscc/taps/homebrew-hscc"; do
      if [ -f "$_tap_candidate/Formula/hscc.rb" ]; then
        export HSCC_TAP_DIR="$_tap_candidate"
        echo "HOME seal: declared HSCC_TAP_DIR=$HSCC_TAP_DIR (this machine's tap checkout)"
        break
      fi
    done
  fi
fi

# ── leg heartbeat: make "slow" readable as distinct from "stopped" ──────────
# Every leg's consumer reads a REDIRECTED file, and pytest's -q band carries no
# elapsed time anywhere, while its [ NN%] is a test-COUNT percent printed once
# per 72-dot line — on a leg whose wall time is 48 % one file, "43 %" tells a
# dispatcher nothing about whether to keep waiting. scripts/leg_heartbeat.sh
# carries the full reason (including why PYTHONUNBUFFERED and -rA were measured
# and rejected); this runner only sets the cadence and starts the watcher.
# 30 s costs ~24 lines per full suite. 0 disables.
HEARTBEAT_SECONDS="${HSCC_LEG_HEARTBEAT_SECONDS:-30}"

# `scripts` is the one entry that is NOT a deployed plugin (it is absent from
# install_payload.DEFAULT_PAYLOAD): it is the repo's own tooling dir, and
# scripts/tests holds the suites for scripts/address_guard.py,
# changelog_fragments.py and dep_pr_watcher.py. It was added because those tests
# were unreachable from the canonical runner, so every `ALL GREEN` stamp silently
# excluded the commit-time address guard's own suite (t_95d864fc). The isolation
# property comes from the loop — one pytest process per entry — not from the kind
# of dir, so a non-plugin dir needs no special leg. It must stay registered here
# for the same reason the plugins do: scripts/tests does `sys.path.insert` of
# scripts/ and imports `changelog_fragments` / `dep_pr_watcher` bare.
# `.github/scripts` is registered for the same reason and by the same argument
# (t_9a4b7687): it is CI tooling, not a deployed plugin, and its tests are the
# only thing that executes the address-guard workflow's real step script.
# `memori_cloud` joined for the same reason the plugins do, and had to: it is a
# deployed plugin (install_payload.DEFAULT_PAYLOAD) with its own tests dir, and
# before t_186a93f5 it had no leg at all — nothing in the roster collected the
# cloud provider, so its suite was unreachable from the canonical runner and
# every `ALL GREEN` stamp silently excluded it.
DIRS=(hscc-bootstrap hscc-commands hscc-roles hscc-cluster hscc-project hscc_daemon sparkrun-hermes hscc-api memori_byodb memori_cloud scripts .github/scripts comfyui-sparkrun)

# ━━━ leg selection — HSCC_TEST_LEGS (t_23bf61f3) ━───────────────────────────
# WHY THIS EXISTS. The roster above is the repo's only test gate, and until this
# block it had NO selection mechanism at all: extra argv goes to pytest (see the
# Usage line), so `run_tests.sh hscc-api` ran TWELVE legs and handed "hscc-api"
# to pytest as a path argument. That is why CI could not carry the gate: a job
# that must run the whole 12-leg roster on every push is ~25 min on a loaded
# host and makes every flake of an unrelated leg a merge blocker, so the honest
# options were "slow" or "not run", and the repo picked "not run" by omission.
#
# CONTRACT (pinned by scripts/tests/test_run_tests_leg_selection.py):
#   HSCC_TEST_LEGS unset or empty  -> every leg in DIRS, exactly as before.
#   HSCC_TEST_LEGS="a b" or "a,b"  -> ONLY those legs, run in DIRS order,
#                                     duplicates collapsed.
#   a name that is not in DIRS     -> exit 64 BEFORE any leg runs. Selection is
#                                     fail-CLOSED on purpose: a typo'd leg name
#                                     that silently ran nothing would report
#                                     green, and a green report from a job that
#                                     executed zero tests is the exact failure
#                                     mode this whole gate exists to close. Same
#                                     rule for an empty selection.
#   the selection is always printed, so a reader of a redirected log can tell
#     "3 legs, selected" from "12 legs, full suite" without re-running anything
#     (the same reasoning that put `-rs` on the pytest invocation).
#
# Nothing here decides WHICH legs a change should run — that map lives in
# .github/scripts/leg_select.py and is a CI concern. This block only makes
# "run exactly these legs" expressible at all.
SELECTED_LEGS="${HSCC_TEST_LEGS:-}"
SELECTED_LEGS="${SELECTED_LEGS//,/ }"
# ── selectable-only legs ────────────────────────────────────────────────────
# `loadstress` is a leg this runner can run and the default roster must never
# run: it re-runs the cases pytest.ini marks `loadstress` under bounded CPU
# pressure, which is the one thing no ordinary gate should pay for. It is NOT in
# DIRS for that reason (DIRS *is* the default roster), and it is declared here
# rather than beside DIRS because scripts/tests/test_run_tests_leg_selection.py
# executes THIS block under `set -u` against a stub roster — a name defined
# outside the block is unbound there, and a stress leg nobody can name by
# accident is a stress leg that rots.
OPTIONAL_LEGS="loadstress"
# Collapse whitespace before anything else: `set -f` so a stray glob char in the
# value cannot pathname-expand into whatever happens to be in the cwd, and a
# whitespace-only value has to read as "unset" (full suite) rather than as a
# zero-leg run. Both shapes are one `join` away in a workflow that built the
# string from a list.
set -f
_NORM=""
for _tok in $SELECTED_LEGS; do _norm="$_tok"; _NORM="${_NORM:+$_NORM }$_norm"; done
SELECTED_LEGS="$_NORM"
set +f
unset _NORM _norm _tok
declare -a LEGS
if [ -z "$SELECTED_LEGS" ]; then
  LEGS=("${DIRS[@]}")
else
  for _want in $SELECTED_LEGS; do
    _known=0
    for _d in "${DIRS[@]}"; do
      if [ "$_d" = "$_want" ]; then _known=1; break; fi
    done
    if [ "$_known" -eq 0 ]; then
      # A selectable-only leg is known; it just is not in the default roster.
      case " $OPTIONAL_LEGS " in
        *" $_want "*) _known=1 ;;
      esac
    fi
    if [ "$_known" -eq 0 ]; then
      echo "run_tests.sh: HSCC_TEST_LEGS names an unknown leg: '$_want'" >&2
      echo "  valid legs: ${DIRS[*]} $OPTIONAL_LEGS" >&2
      exit 64
    fi
  done
  LEGS=()
  for _d in "${DIRS[@]}"; do
    for _want in $SELECTED_LEGS; do
      if [ "$_d" = "$_want" ]; then LEGS+=("$_d"); break; fi
    done
  done
  # Optional legs after the roster ones, so a run that asks for both has a
  # deterministic order regardless of how the caller listed them. The empty
  # check is deliberately AFTER this: `HSCC_TEST_LEGS=loadstress` selects one
  # leg that DIRS cannot ever produce.
  for _want in $OPTIONAL_LEGS; do
    for _sel in $SELECTED_LEGS; do
      if [ "$_sel" = "$_want" ]; then LEGS+=("$_want"); break; fi
    done
  done
  if [ "${#LEGS[@]}" -eq 0 ]; then
    echo "run_tests.sh: HSCC_TEST_LEGS='$HSCC_TEST_LEGS' selected zero legs" >&2
    echo "  valid legs: ${DIRS[*]} $OPTIONAL_LEGS" >&2
    exit 64
  fi
fi
unset _want _known _d _sel

# "FULL SUITE" means exactly one thing: nobody selected anything. A selection
# that happens to name all twelve roster legs is still a selection, and a log
# reader who cannot tell the two apart cannot tell a partial gate from a whole
# one (the same reason the count is printed as n/N).
if [ -z "$SELECTED_LEGS" ] && [ "${#LEGS[@]}" -eq "${#DIRS[@]}" ]; then
  echo "legs: FULL SUITE (${#LEGS[@]} legs)"
else
  echo "legs: SELECTED ${#LEGS[@]}/${#DIRS[@]} -> ${LEGS[*]}"
  echo "      (HSCC_TEST_LEGS='$SELECTED_LEGS' — this is NOT the full suite)"
fi

# ━━━ CI leg file subset — HSCC_LEG_FILE_LIST (t_349f4333) ──────────────────
# WHY. `leg hscc_daemon` passes at 11.8-13.5 min of job wall time and the
# macos pool reclaims runner leases at ~15 min: measured 2026-12-21, PR 1058
# run 50816508215 and PR 1063 run 50832782474 both ended `cancelled` at
# 15m01s with zero steps and no runner — a lease reclaim, NOT the 30-minute
# timeout-minutes (a real expiry ends `failure`, not `cancelled`). Raising
# that ceiling cannot move a kill that arrives before it, so CI ships the
# daemon leg as TWO parallel matrix jobs (see the split table in
# .github/scripts/leg_split.py) and arms ONE job's file list through this
# variable. The unit is still a whole file in one pytest process — a
# part never splits a file, so a file's internal order is untouched, and
# with this variable unset the full-leg posture is byte-identical to the
# leg every gate has always run.
# CONTRACT (pinned by scripts/tests/test_run_tests_leg_file_list.py):
#   unset or empty -> every selected leg runs its whole dir, exactly today.
#   set           -> the selection must be exactly ONE leg: a file list
#                    narrowing an ambiguous leg-set would run one leg
#                    half-deep and the others full, which is how half a
#                    roster reports green as a leg. Every line must be a
#                    real `.py` under `<leg>/` and use only
#                    [A-Za-z0-9._/-] characters (the targets are
#                    word-expanded). Any violation exits 64 BEFORE any leg
#                    runs — the same fail-closed posture as an unknown leg
#                    name above.
LEG_FILES_LIST="${HSCC_LEG_FILE_LIST:-}"
LEG_FILES_FOR=""
LEG_FILES_TARGETS=""
# The target(s) a leg's pytest is handed are resolved INLINE in the leg loops,
# not from a preamble function: test_run_tests_leg_duration.py extracts and
# EXECUTES the shipped serial loop verbatim, and a call into a function that
# lives outside that fragment fails at runtime in a way `set -e` never sees —
# the target expands empty, the stub pytest exits 0, and a red leg reports ALL
# GREEN with exit 0. Inline + `${VAR:-}` defaults is what keeps the loop
# executable on its own and the loop's rc contract honest.
if [ -n "$LEG_FILES_LIST" ]; then
  if [ "${#LEGS[@]}" -ne 1 ]; then
    echo "run_tests.sh: HSCC_LEG_FILE_LIST is set but ${#LEGS[@]} legs are selected — a file list narrows exactly ONE leg" >&2
    exit 64
  fi
  _lff="${LEGS[0]}"
  if [ "$_lff" = "loadstress" ]; then
    echo "run_tests.sh: HSCC_LEG_FILE_LIST cannot narrow the loadstress leg (it is not a '<dir>/tests' pytest run)" >&2
    exit 64
  fi
  if [ ! -f "$LEG_FILES_LIST" ]; then
    echo "run_tests.sh: HSCC_LEG_FILE_LIST='$LEG_FILES_LIST' is not a file" >&2
    exit 64
  fi
  _lfc=0
  while IFS= read -r _lf; do
    [ -n "$_lf" ] || continue
    case "$_lf" in
      "$_lff/"*.py) ;;
      *) echo "run_tests.sh: HSCC_LEG_FILE_LIST line '$_lf' is not a .py under '$_lff/'" >&2; exit 64 ;;
    esac
    case "$_lf" in
      *[!A-Za-z0-9._/-]*)
        echo "run_tests.sh: HSCC_LEG_FILE_LIST line '$_lf' uses a character outside [A-Za-z0-9._/-]" >&2
        exit 64 ;;
    esac
    if [ ! -f "$ROOT/$_lf" ]; then
      echo "run_tests.sh: HSCC_LEG_FILE_LIST line '$_lf' is not a file on disk" >&2
      exit 64
    fi
    LEG_FILES_TARGETS="$LEG_FILES_TARGETS $ROOT/$_lf"
    _lfc=$((_lfc + 1))
  done < "$LEG_FILES_LIST"
  if [ "$_lfc" -eq 0 ]; then
    echo "run_tests.sh: HSCC_LEG_FILE_LIST='$LEG_FILES_LIST' named zero files" >&2
    exit 64
  fi
  LEG_FILES_FOR="$_lff"
  _lftot=$(ls "$ROOT/$_lff/tests"/test_*.py 2>/dev/null | wc -l | tr -d ' ')
  echo "leg subset: ${_lfc} of ${_lftot} files in ${_lff} (HSCC_LEG_FILE_LIST — this is NOT the full leg)"
  unset _lfc _lftot _lf
fi

# ━━━ SIGTERM forensics (t_6bb29d46) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# RULE: NEVER stop a suite with a name-based sweep — `pkill -f "run_tests.sh"`,
# `pkill -f pytest`, or any pattern-kill of a generic script name. It matches
# by argv substring and kills OTHER CARDS' concurrent suite legs on this host,
# not just yours (two legs died this way on 2026-10-06; a third rc=143 abort
# that day was a harness-mediated process.kill). To stop your own
# run: the harness process tool's per-pid kill on the recorded background job,
# or `kill <pid>` on the pid from `pgrep -fl "<your full worktree path>"`.
#
# Three rc=143 "mystery reaper" aborts on 2026-10-06 turned out to be KILLS
# BY THE RUNNING AGENTS THEMSELVES (a `pkill -f "run_tests.sh"` issued to
# restart their own legs, and process.kill of a gate leg). A bare rc=143 at
# the end of a log reads like an unexplained reaper; this trap makes the log
# itself state it was killed, when, and mid-which-suite — so rc=143 can never
# be mistaken for a test failure again. A POSIX shell cannot learn the
# sender's PID from the signal; the killer's identity is recoverable from
# the session DB tool_calls / process-results termination_source (see
# docs/audits/rc143-suite-reaper-t_6bb29d46.md for the forensics recipe).
CURRENT_SUITE="(startup)"
# The one cleanup for the pack's leg-log dir, and the one reaper for the legs in
# flight. Both live HERE (before the traps) because they are what a dying shell
# still has to be able to call. t_b94a2b39: `EXIT` alone is not enough — bash
# runs the EXIT trap for every fatal signal it can still catch, but not for one
# it cannot (SIGKILL) and not for every one it does not own (measured: SIGQUIT
# leaked the dir in 3/3 trials against the shipped runner, while an arm shell
# with only an EXIT trap cleaned up).
_leg_tmp_cleanup() {
  # Idempotent: the EXIT trap and a signal handler may both reach it.
  [ -n "${LEG_TMP:-}" ] || return 0
  if [ -d "${LEG_TMP}" ]; then
    rm -rf -- "$LEG_TMP" 2>/dev/null
  fi
  LEG_TMP=""
}
# The kill loop and its identity check live in their own sourced file,
# scripts/leg_kill.sh (t_0e2c7728): a window-walk kill belongs before the
# traps, and it must also be sourceable on its own so a test can SYNTHESIZE
# the exact PID-reuse posture — a stale pid in the window, a stranger holding
# that number — and assert the stranger survives. Sourcing it here, not
# inlining it, keeps both true. Sourced before ANY trap is armed: this is
# what a dying shell still has to be able to call (t_b94a2b39's rule above).
# shellcheck source=leg_kill.sh
. "$ROOT/scripts/leg_kill.sh"
# Lifecycle publication (t_2ae3ae18): the runner publishes its pid +
# lstart and the live-leg wrappers to the file GATE_LIFECYCLE_FILE names —
# set only when the QUEUE starts a gate (merge_queue.py's
# gate_lifecycle_file), so an ordinary local run stays silent. Sourced
# next to leg_kill.sh because both answer the same question — which pids
# are ours — from opposite sides: leg_kill.sh decides what WE may signal;
# this file tells everyone else whom they must not.
# shellcheck source=gate_lifecycle.sh
. "$ROOT/scripts/gate_lifecycle.sh"
_on_fatal_signal() {
  # $1 = signal NAME, $2 = the code to fall back on.
  #
  # Two things a bare EXIT trap cannot do for these signals: reap the legs, and
  # guarantee the cleanup on a signal bash does not route through the exit trap.
  # So the handler does both, then RE-RAISES with the default disposition — the
  # exit code a shell reads in `$?` stays exactly `128+N`, which is what the
  # dispatcher and the queue already parse (rc=143 being explainable is a
  # standing contract, t_6bb29d46).
  #
  # Why SIGPIPE IS routed here (t_5db4cbba, which decided this with measurement
  # rather than by leaving it out — docs/audits/sigpipe-orphan-legs_t_5db4cbba.md,
  # reversing the t_b94a2b39 ruling that stood on this line): the fear was that a
  # `trap … PIPE` turns a BENIGN early-closing consumer into a teardown. Measured
  # against the shipped bash 3.2.57, the benign case does not exist:
  # `bash scripts/run_tests.sh | head -c 200` already kills the pack today, with
  # rc 141, BEFORE any leg launches. The trap cannot make that worse — it only
  # adds the reap and the dir removal the pack was already owed. And the pipes
  # that are actually IN this script are all command substitutions with an
  # EXTERNAL writer — at port time four `$(ps … | tr …)` and one
  # `$(ls … | wc -l | tr -d ' ')` — where the consumer reads to EOF: the writer
  # is the external command, so a closed reader kills the child and not the
  # shell. Trapped and untrapped, those sites are rc 0 and unchanged (t_5db4cbba
  # measured the three sites of its base; the same class re-measured at five).
  # The one thing the trap does change is the thing this handler is for: an
  # external `kill -PIPE` stopped orphaning both legs in flight (2.0 mean
  # measured before, 0.0 after).
  #
  # The handler's OWN banner writes into the very pipe that may have closed, and
  # that is measured safe too (same arm): bash reports `echo: write error: Broken
  # pipe` on stderr and keeps going, so the reap and the cleanup still run.
  local _sig="$1" _fallback="$2"
  echo
  echo "!! run_tests.sh RECEIVED SIG${_sig} at $(date '+%Y-%m-%d %H:%M:%S') — elapsed ${SECONDS}s, during suite: ${CURRENT_SUITE:-unknown}"
  echo "   pid=$$ ppid=$PPID; parent: $(ps -o pid=,ppid=,command= -p "$PPID" 2>/dev/null | tr -s ' ')"
  echo "   This is an EXTERNAL KILL, NOT a test failure. Cleaning the leg-log dir"
  echo "   and the legs in flight, then re-raising SIG${_sig}."
  _kill_live_legs
  _leg_tmp_cleanup
  trap - "$_sig" 2>/dev/null
  kill -"$_sig" $$ 2>/dev/null
  # Only reached if the signal was inherited as ignored and the re-raise did
  # nothing: leave with the code a shell would have reported for it.
  exit "$_fallback"
}
on_sigterm() {
  echo
  echo "!! run_tests.sh RECEIVED SIGTERM at $(date '+%Y-%m-%d %H:%M:%S') — elapsed ${SECONDS}s, during suite: $CURRENT_SUITE"
  echo "   pid=$$ ppid=$PPID; parent: $(ps -o pid=,ppid=,command= -p "$PPID" 2>/dev/null | tr -s ' ')"
  echo "   This is an EXTERNAL KILL (shell rc=143), NOT a test failure."
  echo "   Prime suspect: an agent's name-pattern kill sweep aimed at a suite like"
  echo "   this one, or a process.kill of this suite's process — check the issuing"
  echo "   session's transcript before believing"
  echo "   any 'reaper' theory (docs/audits/rc143-suite-reaper-t_6bb29d46.md)."
  # With a bounded pack (t_6c2123f9) a kill that only stops the shell leaves the
  # legs in flight: they would keep burning CPU on a host running the fleet
  # control plane and keep the log's write end open. Kill the ones we started,
  # by pid, in the range the cursors describe — never by name (the RULE above).
  # `set -m` in the pack gives every leg its own process group, so the group kill
  # reaches the pytest AND the children IT spawned (a leg that shells out to
  # bootstrap.sh leaves a grandchild behind otherwise).
  _kill_live_legs
  exit 143
}
on_sigint() {
  # A pack puts each leg in its OWN process group (set -m), so a Ctrl-C at the
  # terminal no longer reaches pytest the way it does on the serial path. The
  # trap restores what the serial path gives for free. t_0e2c7728: the group
  # kill this used to issue inline was the same unverified window-walk that
  # killed the queue gates; one verified path now serves INT, TERM, HUP, QUIT
  # and EXIT.
  echo
  echo "!! run_tests.sh RECEIVED SIGINT at $(date '+%Y-%m-%d %H:%M:%S') — elapsed ${SECONDS}s, during suite: ${CURRENT_SUITE:-unknown}"
  _kill_live_legs
  exit 130
}
trap on_sigterm TERM
# t_b94a2b39: the fatal signals this script did not own. Measured (see
# docs/audits/leg-tmp-leak_t_b94a2b39.md) — as shipped, SIGQUIT left the pack's
# /tmp leg-log dir behind in 3/3 trials and SIGQUIT/SIGHUP/SIGPIPE/SIGKILL each
# orphaned both legs in flight, because only on_sigterm reaped them.
trap '_on_fatal_signal HUP 129' HUP
trap '_on_fatal_signal QUIT 131' QUIT
# t_5db4cbba: the third member of that family, decided by measurement rather than
# by leaving it out. `kill -PIPE` orphaned both legs in flight (2.0 mean, 3/3
# trials) and an early-closing reader — the ordinary `run_tests.sh | head` —
# orphaned one (1.0 mean, 3/3) while the runner was still mid-pack. Both kept
# their `128+N` code here: the handler re-raises, so a dispatcher and the queue
# read 141 exactly as before. Full evidence, including the enumeration of every
# pipe site in this script, is in
# docs/audits/sigpipe-orphan-legs_t_5db4cbba.md.
trap '_on_fatal_signal PIPE 141' PIPE

# ━━━ no worker/dispatcher Kanban pin may reach a leg (t_7e143e04) ━──────────
# Every leg runs with the vars in SUITE_ENV_UNSET REMOVED from its environment.
# The marker was already dropped (see the in-loop comment); the four board pins
# were not, and they are the worse half of the same leak.
#
# WHY THE PINS MATTER. The dispatcher injects them into every worker it spawns
# (hermes_cli/kanban_db_dispatch.py:2811-2851) so the worker's kanban paths keep
# matching after `hermes -p` rewrites HERMES_HOME. hermes then resolves them
# AHEAD of caller intent: `_board_path()` (hermes_cli/kanban_db.py:540-560)
# returns the env pin for ANY board whenever `_explicit_board_intent_pinned()`
# holds, and that predicate (agent/delegation_context.py:76-93) holds for every
# dispatched worker — i.e. for the shell that runs this script. So a test that
# asks hermes' REAL resolver for a throwaway board (rather than injecting a fake
# path) gets the operator's live board, and inside a fence it cannot even see
# the difference.
#
# MEASURED in a dispatched worker shell at 5c718718, before this change:
#   kanban_db_path(board="fixture-board")  -> <kanban-home>/kanban/boards/<live-board>/kanban.db
#   workspaces_root(board="fixture-board") -> <kanban-home>/kanban/boards/<live-board>/workspaces
# The leak also survives the per-suite defence, so "the fixtures already handle
# it" is not true: hscc_daemon/tests/conftest.py:482-500 pins
# HERMES_KANBAN_HOME *and* deletes HERMES_KANBAN_DB, and `workspaces_root()`
# STILL returned the live root — `_board_path` checks the env pin BEFORE any
# root resolution, so HERMES_KANBAN_HOME cannot neutralise it. (BOARD is the one
# the fixture root does neutralise: `get_current_board()` requires
# `board_exists()` under the pinned home, so a stray slug falls through to
# `default`. It is scrubbed anyway — a leg must not depend on that accident.)
#
# WHY HERE AND NOT IN A FIXTURE: same reason as HSCC_SKIP_COMPACT_PROBE above —
# monkeypatch does not reach child processes, and a large share of these tests
# spawn python/`hermes` children that resolve their own board. A runner-level
# scrub covers the parent and every child it spawns.
#
# THE LIST IS MEASURED, NOT GUESSED. The dispatcher writes DB (2847),
# WORKSPACES_ROOT (2848) and BOARD (2851). ATTACHMENTS_ROOT is NOT
# dispatcher-injected — grep shows it only ever read (hermes_cli/kanban_db.py:575-578,
# gateway/platforms/base.py:836) — and it is scrubbed anyway: it is the same kind
# of location pin, HOME cannot neutralise it either, and `env -u` on a var that
# is not set costs nothing. scripts/tests/test_run_tests_harness_env.py pins
# this list and fails if a future dispatcher pin is added without a decision.
#
# DELIBERATELY NOT SCRUBBED: the worker IDENTITY vars (HERMES_KANBAN_TASK,
# _RUN_ID, _CLAIM_LOCK, _GOAL_MODE, _GOAL_MAX_TURNS, _WORKSPACE, _BRANCH). They
# name no board location, and the suite legitimately goes BOTH ways about them —
# hscc-cluster/tests/test_budget_watch.py:46 *sets* TASK to get worker
# behaviour, five cli-help suites *strip* it to get a clean subprocess env. A
# runner-level scrub would silently flip every worker-mode branch to its
# non-worker side, i.e. manufacture tests that pass by no longer exercising the
# thing they claim to test. That failure mode is worse than the one fixed here.
# The board pins have no such defence: no test can legitimately want the
# dispatching worker's live board.
#
# CONSEQUENCE, per the rule in the in-loop comment: a leg that newly FAILS with
# these removed was passing while reading the operator's board. That is a
# harness bug and a finding to report — not something to paper over by putting
# the pin back.
#
# HSCC_REGISTRY joins the list, and it is a DIFFERENT kind of pin from the five
# above: none of the leg conftests re-pins it (the five above are), so the runner
# is the only place a suite-wide scrub can also reach the leg children —
# monkeypatch cannot reach children, and hermes_gap's _child_env drops it only for
# the gated cases' own children. It is read AT CALL TIME by two resolvers
# (orchestrators._registry_path, main_orch._registry_projects), so an export from
# provisioning outranks the documented default in any process, including one that
# imported first. PR #593 (t_4b70e8d4) was exactly that shape: the operator's live
# ~/.flightdeck/registry.yaml answered a case on a workstation, nothing answered it
# on the runner, and the leg was red only there. Verified nothing needs it armed:
# the three suite files that reference it — both bootstrap main_orch files and the
# whole hscc-roles leg — are green with a value armed AND with it scrubbed. The
# same consequence rule applies: a leg that reddens here was reading the operator's
# registry.
SUITE_ENV_UNSET=(
  HERMES_DELEGATED_CHILD_CONTEXT   # the read fence (in-loop comment)
  HERMES_KANBAN_DB                 # the board location pins (block above)
  HERMES_KANBAN_BOARD
  HERMES_KANBAN_WORKSPACES_ROOT
  HERMES_KANBAN_ATTACHMENTS_ROOT
  HSCC_REGISTRY                    # the registry location pin (block above)
)
ENV_UNSET_ARGS=()
for _pin in "${SUITE_ENV_UNSET[@]}"; do
  ENV_UNSET_ARGS+=(-u "$_pin")
done
unset _pin

# ━━━ bounded leg concurrency (t_6c2123f9) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# WHY THIS EXISTS. A leg is one pytest process over one directory, and the box
# spends the whole gate with ONE of them running: a full roster is 1323 s of wall
# time during which the Mac Studio sits at load 2-3 of 14
# (docs/audits/merge-queue-gate-leg-timings_t_fdc2bff0.md §1, §5). Legs are
# independent BY CONSTRUCTION — the entire reason this runner exists is that the
# twelve dirs must never share a pytest process — so the idle cores are a pure
# loss. Measured through this same runner at the gate's own priority
# (`taskpolicy -b`, `ps -o pri` 4): five legs serial 188 s vs three-deep 96 s.
#
# WHY THE DEFAULT IS 2 — WHAT MOVED IT, AND WHAT WOULD MOVE IT BACK
# (t_97013930). It was 1 for two separate reasons and only one of them was ever
# a measurement. The first was a red roster: the card that built the pack set the
# bar at "a full-roster concurrent run must be green before the default goes above
# 1", so the roster was run at p=2. The first run was NOT green: 12 legs, 3 red —
# `hscc-api` (an ERROR at setup in `test_gateway_serve_watchdog.py:637`: `harness
# identity check broken on darwin: our own live parent pid 3578 did not match its
# own argv marker; _state_and_command answered ('Z', '<defunct>')`), plus `scripts`
# (1 failed) and `.github/scripts`. All three were then root-caused by t_4fc35c1f,
# and NONE of them was the mechanism this block used to blame: the zombie was the
# watchdog test's OWN child (the sandbox parent its `stop` mode instructs to exit,
# which no runner tick can reap — it is the pytest process's own child), the
# `.github/scripts` leg never ran at all because its log path spliced the leg NAME
# (a path) into a FILENAME, and `scripts` came back green. Both mechanisms this
# block used to name as the lead — deferred reaping and the pack's own process
# groups — are disproven for all three; `docs/audits/packed-roster-reds_t_4fc35c1f.md`
# carries the before/after numbers (0 red in 25 at ordinary priority, 8 red in 30
# under bounded burners, 0/30 after the fixture fix — with HSCC_TEST_PARALLEL unset
# throughout, so no pack involved).
#
# THE SECOND REASON WAS THE CONTRACT, NOT A RED, and it is what this card closed:
# flipping what UNSET means moves the stream two readers anchor on (the SIGTERM
# forensics' `during suite: $CURRENT_SUITE`, t_6bb29d46, and merge_queue's `^✗
# <leg>` / `^FAILED <path>::<test>` digest anchors), and the narrowed `hscc_daemon
# scripts` gate had never been TIMED packed. All three are closed and measured on
# this host in `docs/audits/parallel-default-two_t_97013930.md`: the roster green
# consecutively at the new default, the two-leg gate timed rather than derived, and
# the default's stream pinned byte-identical to the explicit-2 stream below.
#
# WHAT WOULD MOVE IT BACK TO 1. Not one red leg: a pack shares this box with the
# fleet control plane, so a packed red needs the same root-cause work a serial red
# needs, and t_4fc35c1f is the precedent (three reds, none of them the pack). The
# honest triggers are (a) a red that REPRODUCES serial and not packed — packing
# itself changing an outcome; (b) the narrowed gate's measured wall clock no longer
# beating serial by a clear margin, i.e. the cores are not free any more; (c) a
# reader of the runner's stream that breaks on a packed shape and cannot be fixed at
# its own end — re-read `test_red_leg_digest_matches_the_serial_shape` before
# claiming (c), because that pin is what makes (c) hard to reach. Reverting is a
# one-line default plus the pins below; what is expensive is finding a contract
# break in a gate the operator is waiting on, which is why the default moved only
# after the stream, the digest and the gate timing were measured together.
#
# CONTRACT (pinned by scripts/tests/test_run_tests_leg_parallelism.py):
#   HSCC_TEST_PARALLEL unset or empty -> PACKED at the default 2, byte-identical
#       to an explicit `HSCC_TEST_PARALLEL=2` run of the same plan (that equality
#       IS the pin). The default adds no THIRD stream shape: a reader of a gate
#       sees exactly the packed stream the pins below and t_6c2123f9/t_4fc35c1f
#       already measured. What moves is only what UNSET used to mean.
#   HSCC_TEST_PARALLEL=1 (or 0)       -> the SERIAL loop, unchanged and still one
#       line away: peak 1, each leg's banner interleaved with its own output, and
#       one self-reporting line. That is the posture the two readers were measured
#       against — the SIGTERM forensics' `during suite: $CURRENT_SUITE`
#       (t_6bb29d46) and merge_queue's `^✗ <leg>` / `^FAILED <path>::<test>` digest
#       anchors — and `loadstress` always falls back to it.
#   HSCC_TEST_PARALLEL=N (N>=2)       -> at most N legs in flight, launched in
#       roster order, reaped as they FINISH (a slot is recycled the moment its
#       leg ends — waiting for the oldest instead measured 1.0x, i.e. nothing).
#   anything else (non-numeric, negative) -> SERIAL, with a printed note: a
#       workflow that builds the value from a list must degrade to the posture it
#       has always had, not to an unknown one.
#   a ONE-LEG selection (CI's shape: .github/workflows/ci.yml picks one leg per
#       job) -> SERIAL and SILENT even at the default, because the pack clamps to
#       the roster size before it can print anything. The default therefore moves
#       LOCAL gates only; CI never sees a pack (pinned:
#       test_a_single_leg_selection_stays_serial_and_silent_at_the_default).
#
# WHY THE DEFAULT IS 2 AND NOT 3. The pack measured 1.93x at 2, twice, on this
# 14-core host (2026-12-10, post-#791 posture — the 11-25 1.96x pair predates
# #791 and is labelled historical in docs/audits/parallel-default-two_t_97013930.md);
# the headroom for a third slot is unmeasured, and the roster's two long
# legs (hscc-api ~455 s, hscc_daemon ~416 s at that tree) are exactly what a
# third slot would only partially absorb — with 12 legs the makespan floor is
# the longest leg, not the queue. This host also runs the fleet control plane
# (the daemon, the gateway,
# the kanban dispatcher), so a wider default pays control-plane latency for a
# speedup nobody has measured. Raise it by measuring, per leg count and per host.
#
# WHY EACH LEG GETS ITS OWN FILE. With N legs writing to one stdout, their dot
# bands interleave and the two ANCHORED reads above break: `FAILED path::test -
# reason` only matches merge_queue._TEST_FAILURE_RE at LINE START, and a leg's
# short test summary would be split by another leg's progress dots. So a leg
# writes to its own file under a tmp dir, and the files are concatenated in
# ROSTER ORDER at the end: every block keeps the exact shape the serial runner
# produced (`━━━ <leg> ━━━`, its pytest output, then the `━━━ Summary ━━━`
# block), just with the blocks emitted late. `test_red_leg_digest_matches_the_
# serial_shape` asserts that against the REAL merge_queue regexes, not a copy.
#
# WHAT A LIVE READER SEES INSTEAD (the trade, stated, not hidden). A redirected
# log gets no pytest bytes until a leg finishes. That is why the two live signals
# stay in the foreground stream: the heartbeat (one watcher, one line per LIVE
# leg — see scripts/leg_heartbeat.sh) and one `parallel: done leg=… elapsed=…s
# rc=… pack=…s` line the moment each leg is reaped. Together they still answer
# the only question the heartbeat was written for — slow, or stopped.
#: THE DEFAULT IS A PACK OF 2 (t_97013930; it was 1 until the roster was green
#: packed and the serial-stream contract was re-argued — see the block above).
#: `${VAR-2}` and not `${VAR:-2}` so an explicitly-empty value is distinguishable
#: here; the next line normalises it, because unset and empty are the same
#: intention ("nobody chose") and must not be two postures.
PAR_RAW="${HSCC_TEST_PARALLEL-2}"
[ -n "$PAR_RAW" ] || PAR_RAW=2
PAR="$PAR_RAW"
case "$PAR_RAW" in
  *[!0-9]*)
    echo "parallel: HSCC_TEST_PARALLEL='$PAR_RAW' is not a non-negative integer — running SERIALLY"
    PAR=1
    ;;
  *)
    if [ "$PAR_RAW" -lt 2 ]; then
      # 1 and 0 are the serial posture ON DEMAND: the pre-concurrency stream, one
      # self-reporting line, and the only way to ask for the stream the two readers
      # were measured against. It never goes silent, because a log that cannot say
      # which posture ran is how a serial run gets read as a packed one.
      echo "parallel: HSCC_TEST_PARALLEL=$PAR_RAW — running SERIALLY (the pre-concurrency path)"
      PAR=1
    fi
    ;;
esac
# A pack wider than the roster is the same run; clamping keeps the launch loop
# honest (it never waits for a leg it did not start).
if [ "$PAR" -gt "${#LEGS[@]}" ]; then PAR="${#LEGS[@]}"; fi
[ "$PAR" -lt 1 ] && PAR=1

PARALLEL_MODE=0
LEG_TMP=""
LEG_PIDFILE=""
# `loadstress` is a leg whose entire result depends on how much of the box the
# rest of the box is using: scripts/load_burners.sh applies BOUNDED CPU pressure
# and the leg's meaning is "these cases survive that". A concurrent pack is
# unbounded extra pressure from an unpredictable source, so a stress result taken
# inside one measures the pack, not the code. Serial whenever it is selected.
if [ "$PAR" -ge 2 ]; then
  for _chk in "${LEGS[@]}"; do
    if [ "$_chk" = "loadstress" ]; then
      PAR=1
      echo "parallel: the loadstress leg needs the box to itself — running SERIALLY"
      break
    fi
  done
  unset _chk
fi
if [ "$PAR" -ge 2 ] && [ "${#LEGS[@]}" -ge 2 ]; then
  # ── reclaim the dirs a killed pack could not (t_b94a2b39) ─────────────────
  # A pack killed by SIGKILL runs no code at all, so no trap can clean its log
  # dir; the litter has to be taken back by the NEXT pack. The one property that
  # makes this safe on a host where several workers pack at once is AGE: a dir is
  # only removed once its `mtime` is older than the floor, and `mtime` moves on
  # every launch (`legs.tsv` append) and every leg completion (`.rc` create). The
  # merge queue caps one invocation of this script at ~2400 s, so a dir older
  # than 7200 s — three caps — cannot belong to a run that is still alive. That
  # bound is the whole safety argument, and it is pinned by
  # test_the_sweep_floor_is_older_than_any_run_the_queue_can_produce: lowering the
  # floor below one capped run makes a sibling worker's LIVE pack deletable, which
  # is the shared-namespace assumption t_34c5a3ed removed. Deliberately absent:
  # no liveness probe (an age past the cap needs none), no sweep on the serial
  # path (serial makes no such dir and its stream is pinned to gain no line), and
  # no `$TMPDIR` (same rule as the mktemp below). `0` disables the sweep entirely.
  _sweep_floor="${HSCC_LEG_SWEEP_MIN_AGE_SECONDS:-7200}"
  case "$_sweep_floor" in ''|*[!0-9]*) _sweep_floor=7200 ;; esac
  if [ "$_sweep_floor" -gt 0 ]; then
    _sweep_now="$(date +%s)"
    _swept=0
    # Every leg-log dir we could SEE, whether or not a guard later rejected it.
    # The denominator is what lets the report below distinguish "nothing to
    # reclaim" from "reclaim silently doing nothing" — see that echo.
    _seen=0
    # Whose dirs may we take? Probed, never asserted — see the helper for the
    # mount-ownership trap that made the first version delete nothing on a Linux
    # runner while passing every test that expects a dir to survive.
    # shellcheck source=leg_tmp_sweep_owner.sh
    . "$ROOT/scripts/leg_tmp_sweep_owner.sh" 2>/dev/null || true
    # `_leg_tmp_sweep_owner` runs INSIDE a command substitution, i.e. a subshell:
    # anything it sets is gone the moment the substitution closes. Call it once so
    # the probe runs, then read the format it exports in THIS shell.
    _leg_tmp_sweep_owner >/dev/null 2>&1 || true
    _sweep_uid="$_leg_tmp_probe_owner_out"
    case "$_sweep_uid" in ''|*[!0-9]*) _sweep_uid="" ;; esac
    # The mtime format is probed for the same reason: GNU `stat -f %m` prints a
    # filesystem-info block and exits 0, so the `BSD || GNU` chain this replaced
    # fed prose to the numeric guard and skipped every candidate there too.
    _age_fmt=""
    for _f in '-c %Y' '-f %m'; do
      if [ "$(stat $_f "$ROOT" 2>/dev/null)" -gt 0 ] 2>/dev/null; then _age_fmt="$_f"; break; fi
    done
    # A glob, not `find`: `/tmp` is itself a symlink on macOS, so `find /tmp`
    # resolves to the link and never descends (measured twice — the find form
    # sweeps nothing here). The guards are the whole blast radius: skip symlinks
    # (`-d` is true through one), skip a namespace we cannot write, skip another
    # account's dir, and skip anything whose age cannot be read. Every guard that
    # rejects the ONLY candidate makes the sweep a silent no-op, which is why the
    # two positive sweep tests are the gate on this block, not a nicety.
    for _d in /tmp/hscc-legs-*; do
      [ -d "$_d" ] || continue
      # `/tmp/hscc-legs-foo/` and `/tmp/hscc-legs-foo` are one dir; take each
      # once, and the un-expanded glob (no match) fails the -d test above.
      case "$_d" in */) continue ;; esac
      [ -L "$_d" ] && continue
      _seen=$((_seen + 1))
      [ -n "$_sweep_uid" ] || continue
      _u="$(stat $_leg_tmp_uid_fmt "$_d" 2>/dev/null || true)"
      [ "$_u" = "$_sweep_uid" ] || continue
      [ -n "$_age_fmt" ] || continue
      _m="$(stat $_age_fmt "$_d" 2>/dev/null || true)"
      case "$_m" in ''|*[!0-9]*) continue ;; esac
      if [ $(( _sweep_now - _m )) -ge "$_sweep_floor" ]; then
        rm -rf -- "$_d" 2>/dev/null && _swept=$((_swept+1))
      fi
    done
    # A sweep that ran must say so — including when it took nothing. This line used
    # to exist only for `_swept > 0`, which made "this host has no litter" and "the
    # reclaim deletes nothing on this host" produce byte-identical output. That is
    # exactly how #825 shipped a sweep that was a silent no-op on the Linux runner
    # (GNU `stat -f %m` exits 0 answering prose, so every candidate was skipped)
    # while every "a stale dir must survive" test in
    # scripts/tests/test_run_tests_leg_tmp_lifecycle.py stayed green — t_3d406a71
    # paid for that blind spot with a card. `scanned` is the half that makes it
    # readable: `scanned=5 took=0` names a guard rejecting dirs we can see,
    # `scanned=0 took=0` is the honest answer "there was nothing to reclaim".
    echo "parallel: leg-log sweep: took $_swept stale leg-log dir(s) older than ${_sweep_floor}s (scanned $_seen)"
  fi
  # Never $TMPDIR (same reasoning as the sealed HOME above: a second answer to
  # "where does suite scratch live" is how a run stops being reproducible), and
  # never inside the sealed HOME. A tmp dir it cannot make is a reason to run
  # serially, not a reason to fail a gate.
  #
  # `HSCC_LEG_TMP_ROOT` moves the ROOT, never the mechanism: the default is the
  # literal `/tmp` and `$TMPDIR` is still not consulted (guarded by
  # test_the_default_leg_root_stays_tmp_even_with_a_tmpdir). The seam exists
  # because `/tmp/hscc-legs-XXXXXX` is a HOST-GLOBAL namespace and a gate no
  # longer has the box to itself — since #800/#801 two packed runs overlap on
  # one host (a queue gate plus CI-overlap, a gate plus a worker's suite), and
  # each creates and `rm -rf`s a dir there during the other's window. While the
  # root was unmovable, no test could tell "this run leaked" from "a sibling run
  # existed" — that is what red-gated PR #786's gate on 2026-11-25. Nothing in
  # production sets it; it is a test seam.
  LEG_TMP_ROOT="${HSCC_LEG_TMP_ROOT:-/tmp}"
  case "$LEG_TMP_ROOT" in
    /*) ;;
    *) echo "parallel: HSCC_LEG_TMP_ROOT='$LEG_TMP_ROOT' is not an absolute path — using /tmp"
       LEG_TMP_ROOT=/tmp ;;
  esac
  LEG_TMP="$(mktemp -d "$LEG_TMP_ROOT/hscc-legs-XXXXXX" 2>/dev/null || true)"
  if [ -n "$LEG_TMP" ] && [ -d "$LEG_TMP" ]; then
    LEG_PIDFILE="$LEG_TMP/legs.tsv"
    : > "$LEG_PIDFILE"
    PARALLEL_MODE=1
    trap '_leg_tmp_cleanup; true' EXIT
    echo "parallel: ${PAR} legs at a time (HSCC_TEST_PARALLEL=1 for the serial path); leg logs in $LEG_TMP"
  else
    LEG_TMP=""
    PAR=1
    echo "parallel: cannot create $LEG_TMP_ROOT/hscc-legs-XXXXXX — running SERIALLY"
  fi
fi

rc=0
declare -a summary
_gate_lifecycle_write runner-start ""

if [ "$PARALLEL_MODE" -eq 0 ]; then
for d in "${LEGS[@]}"; do
  CURRENT_SUITE="$d"
  echo "━━━ $d ━━━"
  # Serial legs run pytest in THIS pid's group, so the wrapper published is
  # the runner itself — gate_lifecycle.sh knows that posture means "do not
  # resolve a sibling child and call it the leg's pytest".
  _gate_lifecycle_write leg-start "$d=$$"
  # Run each suite OUTSIDE the delegated-child execution context so a kanban
  # dispatcher worker invoking this script gets an isolated, non-read-only
  # fixture environment. When HERMES_DELEGATED_CHILD_CONTEXT is set (it is for
  # every dispatched worker), hermes_cli.kanban_db_connect.connect() opens the
  # kanban DB ?mode=ro and refuses to create/migrate a missing tmp-path board,
  # so any test that builds a fresh fixture board fails with "unable to open
  # database file". Tests run here against isolated tmp fixtures/boards, never
  # the operator's real board, so the worker-delegation read fence does not
  # apply and its absence cannot let a test touch real state. This is a harness
  # fix: a test that only fails inside the delegated worker context is a harness
  # bug, not a code failure — do not report it as "pre-existing".
  #
  # The same reasoning covers the BOARD PINS the dispatcher also injects into
  # this shell (HERMES_KANBAN_DB / _BOARD / _WORKSPACES_ROOT /
  # _ATTACHMENTS_ROOT), which outrank an explicit board= inside the fence — see
  # the SUITE_ENV_UNSET block above for the measurement, the list's provenance,
  # and why the worker IDENTITY vars are deliberately left in place (t_7e143e04).
  #
  # `-rs` prints every skip REASON, not just the count (GAP-D-1, t_b82ad0fe):
  # the httpx-keg guard used to hide a blind keg venv behind a soft-skip that
  # pytest could not report at all, and audit D read the leg as green. Once a
  # leg genuinely skips, the next reader has to be able to see WHY from the
  # canonical runner's output without re-running anything — a bare "N skipped"
  # does not tell an operator whether the guard ran or never got a tap.
  # `-rf` is its counterpart for a RED leg, and the reason it is pinned rather
  # than assumed (t_d41c1668): without it pytest suppresses the `FAILED <node
  # id>` lines of its own short summary, so a red gate handed the reader a dot
  # band and a FAILURES section and left them to reconstruct which tests failed.
  # That reconstruction was measured being paid three times inside one card
  # (t_00d9581d), whose mutation battery had to add `-rf` to its OWN pytest
  # command while recording this very suppression as a known trap.
  # Both flags are pinned on the argv pytest is actually handed by
  # scripts/tests/test_run_tests_reporting_flags.py; the packed branch below
  # carries the identical command, flag for flag.
  # Heartbeat per leg (see the HSCC_LEG_HEARTBEAT_SECONDS block above for the
  # why). Started BEFORE pytest and reaped right after, so its elapsed clock is
  # the leg's own, and the runner's $$ is passed rather than a pytest pid so
  # pytest stays in the foreground (a backgrounded job in a non-interactive
  # shell gets SIG_IGN on SIGINT, which would break Ctrl-C for everyone).
  LEG_T0="$(date +%s)"
  HB_PID=""
  if [ "${HEARTBEAT_SECONDS:-0}" -gt 0 ] 2>/dev/null; then
    bash "$ROOT/scripts/leg_heartbeat.sh" "$d" "$$" "$LEG_T0" "$HEARTBEAT_SECONDS" &
    HB_PID=$!
  fi
  # ── the marker every ordinary leg deselects ────────────────────────────────
  # `-m "not loadstress"` runs on EVERY roster leg, so the load-sensitive cases
  # (pytest.ini's marker) execute in exactly one place: the loadstress leg,
  # under load. Two reasons they are not simply run twice: an idle-box pass over
  # a case that only fails loaded proves nothing new, and the repeats that make
  # the stress leg worth running are wall time no normal gate should pay for.
  # The operator's own `-m` (in "$@") comes last and therefore wins, so this is
  # a default posture, not a cage.
  if [ "$d" = "loadstress" ]; then
    # Not a `<dir>/tests` pytest run, so it does not go through the line below.
    # Extra argv is forwarded as pytest args — same contract, same surprise
    # budget, as every other leg.
    env "${ENV_UNSET_ARGS[@]}" \
      "$PY" "$ROOT/scripts/loadstress_leg.py" "$@"
  else
    # Target resolution is inline and self-contained (see the preamble note):
    # the `${VAR:-}` defaults make an un-armed environment the FULL-leg posture,
    # so the loop stays executable without the preamble. `$(printf)` word-
    # expands the armed list without re-globbing it — safe ONLY because the
    # HSCC_LEG_FILE_LIST guard admits no whitespace or glob characters.
    leg_targets="$ROOT/$d/tests"
    if [ -n "${LEG_FILES_FOR:-}" ] && [ "$d" = "${LEG_FILES_FOR}" ]; then
      leg_targets="$LEG_FILES_TARGETS"
    fi
    env "${ENV_UNSET_ARGS[@]}" \
      "$PY" -m pytest -q -rs -rf $(printf '%s' "$leg_targets") -p no:cacheprovider \
      -m "not loadstress" "$@"
  fi
  code=$?
  [ -n "$HB_PID" ] && kill "$HB_PID" 2>/dev/null
  _gate_lifecycle_write leg-end ""
  # ── the wall time of THIS leg, on its own summary row ─────────────────────
  # WHY. Until now the runner carried a per-leg clock (`LEG_T0`, started for the
  # heartbeat) and threw it away: the summary said only `✓ <leg>`, so the one
  # number a reader needs — which of the twelve legs costs what — existed nowhere
  # a human or the queue could read it. Measured consequence (t_fdc2bff0,
  # docs/audits/merge-queue-gate-leg-timings_t_fdc2bff0.md): the queue's local
  # gate was reported as a single ~75 min block, and the diagnosis (two legs are
  # 88 % of the cost; the rest of the roster is 7 s each) had to be rebuilt by
  # hand from twelve separate `HSCC_TEST_LEGS=<leg>` invocations.
  # WHY ON THE ROW, AND WHY HERE. The heartbeat already answers "is it slow or
  # stopped" for the leg in flight; this answers "what did it cost" once it is
  # over, in the same redirected file, for every leg — including legs that
  # passed, which no failure digest ever mentions.
  # COMPATIBILITY: `merge_queue._LEG_FAILURE_RES` matches the red row on `^✗\s`
  # only, so widening the parenthetical keeps the leg in the handback digest and
  # now carries its cost with it. Pinned by
  # scripts/tests/test_run_tests_leg_duration.py.
  LEG_SECS=$(( $(date +%s) - LEG_T0 ))
  if [ $code -eq 0 ]; then
    summary+=("  ✓ $d (${LEG_SECS}s)")
  else
    summary+=("  ✗ $d (pytest exit $code, ${LEG_SECS}s)")
    rc=1
  fi
done
else
  # ── the bounded pack (t_6c2123f9) ─────────────────────────────────────────
  # bash 3.2 is the interpreter this script must run under (/bin/bash on macOS is
  # 3.2.57), so there is no `wait -n` and no associative array.
  #
  # WHY A POLL AND NOT A FIFO WAIT. The first version of this loop waited for the
  # OLDEST leg in flight, which is the obvious way to bound a pool without
  # `wait -n`, and it is nearly useless here: measured on the real roster at
  # p=2, seven legs cost 627 s of work in 615 s of wall — **1.0x**. The reason is
  # head-of-line blocking: while `hscc_daemon` (320 s) was the oldest in flight,
  # `sparkrun-hermes` (3 s) had finished 313 s earlier and its slot stayed
  # counted as busy, so no new leg launched. A pack that cannot recycle a free
  # slot is not a pack.
  #
  # So completion is DETECTED rather than WAITED FOR: a zombie (`stat` starts
  # with Z) is a finished child, `wait <pid>` on it returns its code
  # immediately, and the slot is recycled the same tick. That is `wait -n`
  # written for bash 3.2. The 0.5 s tick costs two `ps` calls per live leg and
  # is invisible next to legs measured in minutes.
  #
  # Reaping order is therefore COMPLETION order, while the summary and the
  # concatenated blocks stay ROSTER order (index order) — which is the digest
  # contract, and is why everything is keyed by index and never by a cursor into
  # a shifting list.
  declare -a P_PID P_START P_NAME P_LOG P_T0S P_CODE P_DONE P_END P_ORPHAN
  P_N="${#LEGS[@]}"
  P_NEXT=0; P_HEAD=0; P_LIVE=0; P_REAPED=0
  P_T0="$(date +%s)"
  P_I=0
  while [ "$P_I" -lt "$P_N" ]; do P_DONE[$P_I]=""; P_ORPHAN[$P_I]=""; P_I=$((P_I+1)); done

  # ONE watcher for the whole run, told which legs exist by the file it re-reads
  # each tick (scripts/leg_heartbeat.sh's 5th argument). It is a child of THIS
  # runner, so the existing "a watcher must not outlive its runner" rule still
  # holds, and it prints one existing-format line per LIVE leg — the t_ecb84764
  # signal, generalised to N instead of dropped.
  HB_PID=""
  if [ "${HEARTBEAT_SECONDS:-0}" -gt 0 ] 2>/dev/null; then
    bash "$ROOT/scripts/leg_heartbeat.sh" "roster" "$$" "$P_T0" "$HEARTBEAT_SECONDS" "$LEG_PIDFILE" &
    HB_PID=$!
  fi

  # Job control for the pack only, and restored after it: every background leg
  # then runs in its OWN process group, which is what lets the TERM/INT handlers
  # stop a leg and everything that leg spawned, by pid. (On the serial path
  # pytest is in the runner's own group, which is why Ctrl-C reaches it there
  # without any of this.)
  set -m
  trap on_sigint INT

  # CURRENT_SUITE must keep naming what is running: the SIGTERM line reads it,
  # and with a pack "what is running" is a SET. Rebuilt on every launch and every
  # reap, in roster order, from the legs not yet reaped.
  _live_suite() {
    CURRENT_SUITE=""
    _j="$P_HEAD"
    while [ "$_j" -lt "$P_NEXT" ]; do
      [ -n "${P_DONE[$_j]}" ] || CURRENT_SUITE="${CURRENT_SUITE:+$CURRENT_SUITE }${P_NAME[$_j]}"
      _j=$((_j+1))
    done
    [ -n "$CURRENT_SUITE" ] || CURRENT_SUITE="(draining)"
  }

  # The live set for the lifecycle publication (t_2ae3ae18) — same walk as
  # _live_suite, but carrying each live leg's WRAPPER PID as `leg=pid`
  # entries in roster order. Built through a global, never a command
  # substitution: the arrays it reads are the pack's, and a subshell
  # reading them is fine but a subshell is one more thing to get wrong.
  _live_legs_string() {
    _LIVE_STR=""
    _ls_i="$P_HEAD"
    while [ "$_ls_i" -lt "$P_NEXT" ]; do
      if [ -z "${P_DONE[$_ls_i]}" ]; then
        [ -z "$_LIVE_STR" ] || _LIVE_STR="$_LIVE_STR,"
        _LIVE_STR="$_LIVE_STR${P_NAME[$_ls_i]}=${P_PID[$_ls_i]}"
      fi
      _ls_i=$((_ls_i+1))
    done
  }

  # A finished child is one whose STAT starts with Z (a zombie: exited, not yet
  # reaped) or whose STAT is empty (already reaped by an earlier tick). `kill -0`
  # is NOT the test — it succeeds on a zombie, which is how a pool stops seeing
  # free slots.
  _finished() {
    _st="$(ps -o stat= -p "${P_PID[$1]}" 2>/dev/null | tr -d ' ')"
    [ -z "$_st" ] && return 0
    [ "${_st#Z}" != "$_st" ] && return 0
    return 1
  }

  while [ "$P_REAPED" -lt "$P_N" ]; do
    while [ "$P_NEXT" -lt "$P_N" ] && [ "$P_LIVE" -lt "$PAR" ]; do
      d="${LEGS[$P_NEXT]}"
      # A leg NAME is not a file name. The roster contains `.github/scripts`, and
      # the plain concatenation this line used to be (`$P_NEXT-$d.log`) asked bash
      # for `$LEG_TMP/1-.github/scripts.log` — whose parent does not exist. The
      # leg's OWN `> "$logf"` then failed, the subshell died before pytest was
      # spawned, no `.rc` was written, and the pack reported the leg it never ran
      # as `rc=1 elapsed=0s` with an empty log: a roster leg silently ungated in
      # exactly the posture a gate is supposed to be fast in (t_692814f5).
      #
      # Chosen answer: FLATTEN `/` when the name becomes a file name. Over
      # `mkdir -p`-ing `$LEG_TMP/1-.github/` (which would nest a per-leg tree under
      # the dir the banner advertises, so `ls` of a dir a reader was just told
      # about shows a mix of files and directories) and over index-only names
      # (which would throw away the one thing that makes a redirected pack
      # debuggable — opening `3-sparkrun-hermes.log` and knowing what is in it).
      # Only `/` changes, so every slash-free leg keeps the file name it has always
      # had, and the `$P_NEXT-` prefix makes the mapping collision-proof for the
      # legs that do map. The unflattened name stays authoritative everywhere a
      # HUMAN reads it — `P_NAME` (the `parallel: done leg=` line), `legs.tsv`, and
      # the `━━━ <leg> ━━━` digest block the queue anchors on.
      logf="$LEG_TMP/$P_NEXT-${d//\//-}.log"
      P_NAME[$P_NEXT]="$d"
      P_LOG[$P_NEXT]="$logf"
      P_T0S[$P_NEXT]="$(date +%s)"
      # The subshell is what `pgrep -P` is asked about, exactly as the runner is
      # in serial mode: `env` execs into pytest, so the subshell's one child IS
      # the leg's pytest. A subshell is needed at all so the redirection belongs
      # to the leg and `"$@"` still means the RUNNER's extra pytest args.
      #
      # The command MUST be the serial branch's command, flag for flag — the
      # `-m "not loadstress"` deselect in particular. A pack that forgot it would
      # run the load-sensitive cases on every ordinary leg while the serial gate
      # does not, i.e. the two postures would silently test different things.
      # Pinned by test_pack_runs_the_same_pytest_argv_as_the_serial_leg.
      #
      # The wrapper records its OWN exit code and end clock before the subshell
      # exits. The runner cannot time a leg it has not reaped yet (with a bound
      # of N, a leg can sit finished for as long as its slowest neighbour runs —
      # measured: a 3 s leg reported 320 s), so the duration in the `parallel:
      # done` line comes from here, not from the reap.
      (
        if [ "$d" = "loadstress" ]; then
          env "${ENV_UNSET_ARGS[@]}" \
            "$PY" "$ROOT/scripts/loadstress_leg.py" "$@"
        else
          # Mirrors the serial branch flag for flag and target-for-target —
          # the two postures must run one and the same argv.
          leg_targets="$ROOT/$d/tests"
          if [ -n "${LEG_FILES_FOR:-}" ] && [ "$d" = "${LEG_FILES_FOR}" ]; then
            leg_targets="$LEG_FILES_TARGETS"
          fi
          env "${ENV_UNSET_ARGS[@]}" \
            "$PY" -m pytest -q -rs -rf $(printf '%s' "$leg_targets") -p no:cacheprovider \
            -m "not loadstress" "$@"
        fi
        rc_inner=$?
        printf '%s %s\n' "$rc_inner" "$(date +%s)" > "$LEG_TMP/$P_NEXT.rc"
        exit "$rc_inner"
      ) > "$logf" 2>&1 &
      P_PID[$P_NEXT]=$!
      # t_0e2c7728: a pid alone is not authorization to kill. Record WHAT the
      # pid was at launch — its `ps -o lstart=`, whitespace-squeezed so the
      # later read compares exact — and every kill in leg_kill.sh must find
      # that same answer before it fires. An empty answer (the child died
      # between `$!` and `ps`) records as unverifiable, which the kill loop
      # reads as never-killable: a never-launched leg has nothing of ours to
      # leak, and a stranger is never worth a gate.
      P_START[$P_NEXT]="$(ps -o lstart= -p $! 2>/dev/null | tr -s ' ')"
      printf '%s\t%s\t%s\n' "$d" "$!" "${P_T0S[$P_NEXT]}" >> "$LEG_PIDFILE"
      P_NEXT=$((P_NEXT+1)); P_LIVE=$((P_LIVE+1))
      _live_suite
      _live_legs_string
      _gate_lifecycle_write leg-start "$_LIVE_STR"
    done

    _k="$P_HEAD"
    while [ "$_k" -lt "$P_NEXT" ]; do
      if [ -z "${P_DONE[$_k]}" ] && _finished "$_k"; then
        wait "${P_PID[$_k]}" 2>/dev/null
        wait_rc=$?
        # The leg's own record is the authority on both numbers; `wait`'s status
        # is the fallback for a wrapper that died before it could write it (a
        # missing record must read as RED, never as the 0 of the test above).
        rc_inner=""; p_end=""
        if [ -f "$LEG_TMP/$_k.rc" ]; then
          read -r rc_inner p_end < "$LEG_TMP/$_k.rc" || true
        fi
        # ── "the harness could not run this leg" is NOT "this leg's tests failed" ──
        # Two facts are available here and nowhere else, and together they separate
        # the two classes: the leg's own `.rc` record (written by the wrapper at the
        # instant pytest returned) and the leg's own log. When the record is MISSING
        # and the log holds NOTHING, the pack has no evidence whatsoever about this
        # leg — the wrapper died before it could record, so what follows is `wait`'s
        # status, which is a fact about the wrapper, not about any test.
        # WHY IT HAD TO BE SAID (t_692814f5, measured): a leg whose `> "$logf"` could
        # not be opened died exactly this way and reported `pytest exit 1, 0s` — the
        # byte-for-byte shape of a red test — so a roster leg silently stopped being
        # gated for a whole release. The code `wait` leaves behind depends on HOW the
        # record was lost (1 for a failed redirect, 137 for a SIGKILLed wrapper), so
        # it cannot carry the class; only these two facts can.
        # WHY THE EMPTY LOG IS LOAD-BEARING, NOT DECORATIVE: a leg that got as far as
        # printing `FAILED path::test` and only then lost its wrapper has real evidence
        # about a test, and must stay the ordinary red row. Claiming "harness" there
        # would be a lie and would teach people to distrust the phrase. `-s`, not `-f`:
        # a failed redirect leaves a zero-byte file that `-f` happily calls present.
        # Pinned by scripts/tests/test_run_tests_leg_harness_verdict.py.
        if [ ! -f "$LEG_TMP/$_k.rc" ] && [ ! -s "${P_LOG[$_k]}" ]; then
          P_ORPHAN[$_k]=1
        fi
        [ -n "$rc_inner" ] || rc_inner="$wait_rc"
        P_CODE[$_k]="$rc_inner"
        P_END[$_k]="${p_end:-$(date +%s)}"
        P_DONE[$_k]=1
        P_LIVE=$((P_LIVE-1)); P_REAPED=$((P_REAPED+1))
        # LIVE, into the runner's own stream: the one line a reader of a
        # redirected log can act on while the pack is still running. Prefixed
        # `parallel:` so it can never be mistaken for an anchored digest line.
        # `record=missing` is that line's share of the verdict above: the summary
        # row is what the queue parses, but a human tailing a running pack has only
        # this, and "rc=137 pack=1s" alone does not say the leg never ran.
        _rec=""
        [ -n "${P_ORPHAN[$_k]}" ] && _rec=" record=missing"
        printf 'parallel: done leg=%s elapsed=%ss rc=%s pack=%ss%s\n' \
          "${P_NAME[$_k]}" "$(( ${P_END[$_k]} - ${P_T0S[$_k]} ))" \
          "${P_CODE[$_k]}" "$(( $(date +%s) - P_T0 ))" "$_rec"
        _live_legs_string
        _gate_lifecycle_write leg-end "$_LIVE_STR"
      fi
      _k=$((_k+1))
    done
    while [ "$P_HEAD" -lt "$P_NEXT" ] && [ -n "${P_DONE[$P_HEAD]}" ]; do
      P_HEAD=$((P_HEAD+1))
    done
    _live_suite
    [ "$P_REAPED" -lt "$P_N" ] && sleep 0.5
  done

  [ -n "$HB_PID" ] && kill "$HB_PID" 2>/dev/null
  set +m
  trap - INT

  # Concatenated in ROSTER ORDER (index order, not completion order): this is
  # the stream merge_queue parses, and it has to look like the serial one.
  P_I=0
  while [ "$P_I" -lt "$P_N" ]; do
    echo "━━━ ${P_NAME[$P_I]} ━━━"
    cat "${P_LOG[$P_I]}" 2>/dev/null
    # Same per-leg wall time the serial row carries (t_fdc2bff0): a packed gate
    # is still a gate whose cost a reader needs to see, and the queue's digest
    # takes the row verbatim.
    LEG_SECS=$(( ${P_END[$P_I]} - ${P_T0S[$P_I]} ))
    # The harness verdict is tested BEFORE the exit-code-0 branch, on purpose: a leg
    # that left no record must never be able to read as the `0` of a green leg, and
    # with no record the code below is `wait`'s, which the fallback exists to catch.
    # The row keeps the `  ✗ ` prefix (that is the anchor `merge_queue._LEG_FAILURE_RES`
    # matches after stripping indentation), the verbatim leg NAME, and the literal
    # `pytest exit N` token — it only ADDS a phrase inside the parenthetical, so every
    # existing reader keeps working and the serial row stays byte-identical. The phrase
    # is what lets .github/scripts/leg_verdict.sh route this to a hard red instead of
    # the advisory branch: `pytest exit 1` there means "a test failed", and a leg that
    # never ran must never be advisory.
    if [ -n "${P_ORPHAN[$P_I]}" ]; then
      summary+=("  ✗ ${P_NAME[$P_I]} (no leg output — harness failure, pytest exit ${P_CODE[$P_I]}, ${LEG_SECS}s)")
      rc=1
    elif [ "${P_CODE[$P_I]}" -eq 0 ]; then
      summary+=("  ✓ ${P_NAME[$P_I]} (${LEG_SECS}s)")
    else
      summary+=("  ✗ ${P_NAME[$P_I]} (pytest exit ${P_CODE[$P_I]}, ${LEG_SECS}s)")
      rc=1
    fi
    P_I=$((P_I+1))
  done
fi

echo
echo "━━━ Summary ━━━"
printf '%s\n' "${summary[@]}"
[ $rc -eq 0 ] && echo "ALL GREEN" || echo "FAILURES ABOVE"
_gate_lifecycle_write runner-end ""
exit $rc
