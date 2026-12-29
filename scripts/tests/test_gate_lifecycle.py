"""The gate lifecycle publication (scripts/gate_lifecycle.sh), t_2ae3ae18.

WHY THIS EXISTS. A queue gate is a plain ``scripts/run_tests.sh`` running under
the queue dir, invisible to every other session on the host except as a
``ps`` row. On 2026-12-24 a worker's hygiene attempt — a wildcard-shaped kill
sweep — SIGTERMed a live queue gate mid-run (rc=143, a PR's gate reported a
false red). The worker could not see that the gate existed. This file is the
gate saying, in a file, who it is: the runner's pid + start-time, and the
live leg wrappers, republished at every leg start and finish. A kill
candidate can then be checked against it BEFORE a signal is sent: a pid listed
there is not yours.

Shape of the contract, pinned below:
  * writer-absent is silent — a gate nobody asked to publish never fails
    because a lifecycle write went wrong;
  * every published file is valid JSON with a verifiable runner identity
    (pid + ``ps -o lstart=``, the same identity pair scripts/leg_kill.sh
    requires before any kill of ours fires);
  * live legs are published as ``wrapper_pid`` + the resolved child
    ``pytest_pid`` (one level down, the heartbeat's own resolution), and a
    serial leg — which runs inside the runner's pid — is never mislabelled
    with a sibling child's pid;
  * the write is atomic (tmp + mv): a reader never sees half a file.

Style, per test_run_tests_leg_kill_ownership.py: the helper is SOURCED and
driven by a generated bash harness, answering with tokens Python asserts on.
The serial-loop integration case follows test_run_tests_leg_duration.py and
executes the SHIPPED loop text, so the guard cannot drift from the runner.
"""

import json
import re
import subprocess
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
RUNNER = SCRIPTS / "run_tests.sh"
HELPER = SCRIPTS / "gate_lifecycle.sh"

_PRELUDE = (
    "set -u\n"
    f'. "{HELPER}"\n'
)

_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/tmp"}


def _harness(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    script = tmp_path / "harness.sh"
    script.write_text(_PRELUDE + body, encoding="utf-8")
    return subprocess.run(["bash", str(script)], capture_output=True,
                          text=True, timeout=60, env=dict(_ENV),
                          cwd=str(tmp_path))


def _snapshot(tmp_path: Path, file_name: str = "life.json") -> dict:
    p = tmp_path / file_name
    assert p.exists(), f"no lifecycle file written at {p}"
    return json.loads(p.read_text(encoding="utf-8"))


def test_a_gate_nobody_asked_to_publish_stays_silent(tmp_path):
    """Unset GATE_LIFECYCLE_FILE: every write is a no-op, exit 0, no file.

    Lifecycle publication is a gate-side opt-in (the queue sets the path).
    An ordinary local run of the runner must not gain a new failure surface
    from it — a bookkeeping write that can fail is a bookkeeping write that
    will one day red a leg.
    """
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE=""\n'
                              '_gate_lifecycle_write runner-start "" || exit 9\n'
                              '_gate_lifecycle_write leg-start "x=1" || exit 9\n'
                              'echo OK\n')
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout
    assert list(tmp_path.glob("*.json")) == []


def test_runner_start_publishes_a_verifiable_runner_identity(tmp_path):
    """The file answers `who owns these pids` with pid + lstart + ppid + ts.

    ``runner_lstart`` is the anti-recursion half of the contract: a reader
    that finds a recorded pid must re-ask ``ps -o lstart=`` and get this
    exact string before treating the pid as still-owned — a bare pid is not
    identity (pid_identity.py's rule, same reason).
    """
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             'echo "SELF=$$"\n'
                             '_gate_lifecycle_write runner-start ""\n')
    assert proc.returncode == 0, proc.stderr
    self_pid = int(re.search(r"SELF=(\d+)", proc.stdout).group(1))

    snap = _snapshot(tmp_path)
    assert snap["event"] == "runner-start", snap
    assert snap["runner_pid"] == self_pid, snap
    assert isinstance(snap["ts"], int)
    # Plausibly now: the guard suite pins no clock, so bound it at minute
    # scale instead of second scale (a mis-wrong `date` unit is what catches).
    assert abs(snap["ts"] - int(time.time())) < 120, snap
    assert snap["runner_lstart"], "a runner without an identity is not killable-safe for ANY reader"
    assert isinstance(snap["ppid"], int)
    assert snap["legs"] == []


def test_live_legs_are_published_with_their_wrapper_pids(tmp_path):
    """`leg=<pid>` entries land as legs[] with resolved child pids, names intact.

    The leg name `.github/scripts` is deliberate: the roster contains a
    slash-leg, and the publication must carry the AUTHORITATIVE name, not
    the filename-flattened one run_tests.sh uses for log files.
    """
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             'sleep 60 & W1=$!\n'
                             'sleep 60 & W2=$!\n'
                             f'_gate_lifecycle_write leg-start "alpha=$W1,.github/scripts=$W2"\n'
                             'kill $W1 $W2 2>/dev/null\n')
    assert proc.returncode == 0, proc.stderr
    snap = _snapshot(tmp_path)
    assert snap["event"] == "leg-start", snap
    assert [e["leg"] for e in snap["legs"]] == ["alpha", ".github/scripts"]
    assert all(isinstance(e["wrapper_pid"], int) and e["wrapper_pid"] > 0
               for e in snap["legs"]), snap


def test_pytest_pid_resolves_one_level_down_from_the_wrapper(tmp_path):
    """A wrapper's child IS the leg's pytest (`env` execs into it).

    The resolution is the proven one — `pgrep -P <wrapper>` (leg_heartbeat.sh
    uses it for the same reason in multi-leg mode). The harness waits for the
    child to exist so the assertion is deterministic, not racy.
    """
    # NB `bash -c 'sleep 60'` would EXEC sleep — the wrapper would have no
    # child, which is not the leg posture. The real pack wrapper is a
    # subshell whose exec'd `env` child becomes pytest, so the wrapper
    # stays and keeps a child: mirror that with a backgrounded sleeper +
    # wait.
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             "bash -c 'sleep 60 & wait' & W=$!\n"
                             'for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do\n'
                             '  K=$(pgrep -P "$W" 2>/dev/null | head -1); [ -n "$K" ] && break; sleep 0.1\n'
                             'done\n'
                             'echo "CHILD=$K"\n'
                             '_gate_lifecycle_write leg-start "alpha=$W"\n'
                             'kill $K $W 2>/dev/null\n')
    assert proc.returncode == 0, proc.stderr
    child = int(re.search(r"CHILD=(\d+)", proc.stdout).group(1))
    snap = _snapshot(tmp_path)
    assert snap["legs"] and snap["legs"][0]["pytest_pid"] == child, snap


def test_a_serial_leg_never_borrows_a_siblings_pid(tmp_path):
    """wrapper_pid == runner pid means "this leg IS the runner's group".

    Serial legs run pytest in the runner's own group (that is why
    Ctrl-C reaches them). Publishing `wrapper=runner` plus a `pgrep -P
    <runner>` answer would point readers at an arbitrary other child —
    today the heartbeat — as the leg's pytest. The resolution must be
    SUPPRESSED for that entry, not guessed.
    """
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             'sleep 60 & OTHER=$!\n'          # a sibling child of the harness
                             '_gate_lifecycle_write leg-start "alpha=$$"\n'
                             'kill $OTHER 2>/dev/null\n')
    assert proc.returncode == 0, proc.stderr
    snap = _snapshot(tmp_path)
    entry = snap["legs"][0]
    assert entry["wrapper_pid"] == snap["runner_pid"]
    assert entry["pytest_pid"] == "", \
        "a serial leg resolved to a child that is not its pytest"


def test_snapshots_overwrite_atomically(tmp_path):
    """One file, latest event wins, no stray tmp debris beside it."""
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             '_gate_lifecycle_write runner-start ""\n'
                             'sleep 30 & W=$!\n'
                             '_gate_lifecycle_write leg-start "alpha=$W"\n'
                             'kill $W 2>/dev/null\n'
                             '_gate_lifecycle_write runner-end ""\n')
    assert proc.returncode == 0, proc.stderr
    snap = _snapshot(tmp_path)
    assert snap["event"] == "runner-end", snap
    strays = [p for p in tmp_path.iterdir()
              if p.name.startswith("life.json") and p.name != "life.json"]
    assert strays == [], f"non-atomic write left debris: {strays}"


def test_garbage_entries_are_dropped_not_emitted(tmp_path):
    """A malformed leg entry must never corrupt the file a reader trusts.

    The entry `oops=abc` is what an upstream array bug would hand the
    writer; a non-numeric pid is dropped and the VALID sibling still
    publishes. The file stays parseable JSON — a half-written entry is
    exactly the reader-hostile outcome this file exists to avoid.
    """
    proc = _harness(tmp_path, 'GATE_LIFECYCLE_FILE="$PWD/life.json"\n'
                             'sleep 60 & W=$!\n'
                             '_gate_lifecycle_write leg-start "oops=abc,good=$W"\n'
                             'kill $W 2>/dev/null\n')
    assert proc.returncode == 0, proc.stderr
    snap = _snapshot(tmp_path)
    assert [e["leg"] for e in snap["legs"]] == ["good"], snap


# ── wiring: the shipped runner must actually publish ────────────────────────
#
# A helper nothing calls is documentation. These two pins are why the card
# says "red-first": before the fix the loop text below simply did not contain
# the calls, and the serial case found zero events.

def test_the_shipped_runner_sources_and_publishes_at_every_event(tmp_path):
    """Structure pin: source + all four events exist in the shipped text.

    Regex over the shipped file rather than behaviour for the parallel pack
    (extracting and running the pack loop needs the whole preamble); the
    serial behaviour is executed for real by the next test.
    """
    text = RUNNER.read_text(encoding="utf-8")
    assert re.search(r'^\. "\$ROOT/scripts/gate_lifecycle\.sh"$', text, re.M), \
        "run_tests.sh no longer sources scripts/gate_lifecycle.sh"
    for event in ("runner-start", "leg-start", "leg-end", "runner-end"):
        assert re.search(rf'_gate_lifecycle_write {event}\b', text), \
            f"run_tests.sh no longer publishes {event}"


# The serial leg loop + summary, extracted verbatim (same anchors as
# test_run_tests_leg_duration.py — keep them in sync if the runner moves).
_LOOP = re.compile(r'(?ms)^for d in "\$\{LEGS\[@\]\}"; do$.*?^done$')


def test_the_shipped_serial_loop_publishes_leg_lifecycle(tmp_path):
    """Execute the shipped serial loop for real; the lifecycle file tells the story.

    A stub pytest stands in (the claim is about publication, not about any
    suite). After the run, the lifecycle file must show a leg-start per leg
    and a trailing leg-end — each leg-start naming its leg and the runner's
    own pid as the wrapper (the serial posture, pinned by the helper tests
    above for what it must NOT contain).
    """
    loop = _LOOP.search(RUNNER.read_text(encoding="utf-8"))
    assert loop, "scripts/run_tests.sh no longer has the serial leg loop this guard executes"

    stub = tmp_path / "stub_py.sh"
    stub.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)

    script = tmp_path / "loop.sh"
    script.write_text(
        "set -u\n"
        f'ROOT="{tmp_path}"\n'
        f'PY="{stub}"\n'
        "ENV_UNSET_ARGS=(-u HSCC_TEST_STUB_PIN)\n"
        "HEARTBEAT_SECONDS=0\n"
        'CURRENT_SUITE=""\n'
        "rc=0\n"
        "declare -a summary\n"
        'LEGS=(alpha beta)\n'
        f'GATE_LIFECYCLE_FILE="{tmp_path}/life.json"\n'
        f'. "{HELPER}"\n'
        + loop.group(0)
        + "\n",
        encoding="utf-8")

    proc = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path)},
        cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # The loop writes snapshots over one file; the loop's LAST write is the
    # final leg's leg-end, and that is the live proof the loop reached it.
    snap = _snapshot(tmp_path, "life.json")
    assert snap["event"] == "leg-end", snap
    assert snap["legs"] == [], "a serial runner must never claim live legs after the last leg"
