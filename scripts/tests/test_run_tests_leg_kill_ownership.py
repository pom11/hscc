"""The kill loop in scripts/leg_kill.sh must never reach a stranger (t_0e2c7728).

The bug: the pack records the pid of every leg in flight, and the
fatal-signal/EXIT cleanup walked that window and killed each pid blindly.
A leg exits, macOS frees its pid and hands the number to an unrelated
process, the next trap fires — and a stranger takes the SIGKILL. The
observed victims were the merge-queue gates hosting the very run whose
stale entry they carried.

Why these tests SYNTHESIZE the window instead of running a real pack: the
bug is a pid-reuse race, and reuse-on-demand is not a thing you can ask
macOS for. The deterministic shape is to place a LIVE, unrelated process at
a window slot the pack claims to own, with a recorded identity that is NOT
that process — a stale slot re-occupied by a stranger, which is exactly what
reuse looks like from the kill loop's side — and assert the kill refuses it.
`test_sigterm_names_the_live_legs_and_leaves_none_behind` already proves the
other half end-to-end (a still-owned leg DOES die); these pin the half no
end-to-end run can construct.

Harness shape (from test_run_tests_leg_tmp_lifecycle.py's owner-helper
pattern): source the helper, set the pack globals by hand, call
`_kill_live_legs`, answer with tokens the Python asserts on. Nothing here
pattern-kills a name, sleeps on a race, or touches a pid it did not spawn.
"""

import os
import re
import subprocess
import textwrap
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
RUNNER = SCRIPTS / "run_tests.sh"
KILL_HELPER = SCRIPTS / "leg_kill.sh"

_PRELUDE = textwrap.dedent(
    """\
    set -u
    set -m                      # job control, exactly as the pack arms it
    . "%(helper)s"
    PARALLEL_MODE=1
    P_HEAD=0
    P_NEXT=0
    declare -a P_PID P_START P_DONE

    # Liveness the way the repo defines it: a zombie is DEAD (kill -0 is not
    # the test — run_tests.sh's own comment says so).
    _alive() {
      local st
      st="$(ps -o stat= -p "$1" 2>/dev/null | tr -d ' ')"
      [ -n "$st" ] && [ "${st#Z}" = "$st" ]
    }
    """
)


def _run_harness(tmp_path, body, args=()):
    """Source the shipped helper, run `body`, return its stdout."""
    script = tmp_path / "harness.sh"
    script.write_text(_PRELUDE % {"helper": str(KILL_HELPER)} + textwrap.dedent(body))
    script.chmod(0o755)
    r = subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                       env=dict(os.environ), timeout=60)
    assert r.returncode == 0, f"harness rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    return r.stdout


def test_a_stale_slot_holding_a_stranger_survives_the_kill(tmp_path):
    """THE regression: a live process the pack never launched, sitting at a
    window slot whose recorded start-time is a different process's.

    This is what a reused pid looks like to the kill loop: the number answers,
    but not as the process we started. The old loop killed it; the gate died.
    """
    out = _run_harness(tmp_path, """\
        sleep 300 &
        stranger=$!
        P_PID[0]=$stranger
        P_START[0]="Mon Jan  5 00:00:00 2026"   # a different process's identity
        P_NEXT=1
        _kill_live_legs
        if _alive "$stranger"; then echo STRANGER_ALIVE; else echo STRANGER_KILLED; fi
        kill "$stranger" 2>/dev/null
        wait 2>/dev/null
        exit 0
    """)
    assert "STRANGER_ALIVE" in out, out


def test_a_reaped_slot_is_never_killable_even_when_the_pid_answers(tmp_path):
    """A reaped entry's pid is FREE — the OS may have handed it to anyone.

    The entry is marked P_DONE and its slot holds a live marker whose REAL
    identity is recorded, so this is the maximum-suspicion case: every
    identity check would happily pass, yet a done slot must not be killed,
    because the thing it used to point at is gone and whatever answers now
    is a stranger by construction. (The pack cannot leak: a leg wrapper
    exits only after its pytest returned, so a reaped slot has nothing of
    ours left to chase.)
    """
    out = _run_harness(tmp_path, """\
        sleep 0.05 &
        dead=$!
        wait "$dead"            # deterministic reap — no race
        sleep 300 &
        marker=$!
        P_PID[0]=$marker
        P_START[0]="$(ps -o lstart= -p "$marker" | tr -s ' ')"
        P_DONE[0]=1             # slot 0 has been reaped
        P_NEXT=1
        _kill_live_legs
        if _alive "$marker"; then echo MARKER_ALIVE; else echo MARKER_KILLED; fi
        kill "$marker" 2>/dev/null
        wait 2>/dev/null
        exit 0
    """)
    assert "MARKER_ALIVE" in out, out


def test_an_unrecorded_live_process_is_left_alone(tmp_path):
    """Fail-closed: a slot with NO recorded identity can never be killed.

    This is the launch-race posture (the child died between `$!` and the
    recording `ps`, or `ps` failed). A never-verifiable pid is a stranger we
    cannot distinguish from a stranger we should not kill, so the answer is
    always the survivor's side: a leaked leg costs CPU on this host; a kill
    into a reuse victim costs someone else's card.
    """
    out = _run_harness(tmp_path, """\
        sleep 300 &
        unrecorded=$!
        P_PID[0]=$unrecorded
        P_START[0]=""           # identity never captured
        P_NEXT=1
        _kill_live_legs
        if _alive "$unrecorded"; then echo UNRECORDED_ALIVE; else echo UNRECORDED_KILLED; fi
        kill "$unrecorded" 2>/dev/null
        wait 2>/dev/null
        exit 0
    """)
    assert "UNRECORDED_ALIVE" in out, out


def test_a_verified_still_owned_leg_still_dies_group_and_all(tmp_path):
    """No over-correction: the kill still does its t_6c2123f9 job.

    A leg in flight with a matching identity must die, AND the group kill
    must reach a live GRANDCHILD in the leg's group — the reason the group
    kill exists at all (a leg that shells out leaves a runaway otherwise).
    The subshell is a group leader under `set -m`; only a GROUP kill reaches
    the inner sleep, so a bare-kill-only loop would leave the grandchild
    alive and this test red.
    """
    out = _run_harness(tmp_path, """\
        gcfile="$1"
        ( sleep 300 & echo "$!" > "$gcfile"; wait ) &
        leg=$!
        gc=""
        for _i in 1 2 3 4 5 6 7 8 9 10; do
          gc="$(cat "$gcfile" 2>/dev/null)" && [ -n "$gc" ] && break
          sleep 0.1
        done
        [ -n "$gc" ] || { echo "GRANDCHILD_MISSING"; exit 1; }
        P_PID[0]=$leg
        P_START[0]="$(ps -o lstart= -p "$leg" | tr -s ' ')"
        P_NEXT=1
        _kill_live_legs
        if _alive "$leg"; then echo LEG_ALIVE; else echo LEG_DEAD; fi
        if _alive "$gc"; then echo GRANDCHILD_ALIVE; else echo GRANDCHILD_DEAD; fi
        kill "$leg" "$gc" 2>/dev/null
        wait 2>/dev/null
        exit 0
    """, args=[str(tmp_path / "grandchild.pid")])
    assert "LEG_DEAD" in out, out
    assert "GRANDCHILD_DEAD" in out, out


def test_verified_leg_survives_only_while_the_kill_honours_identity(tmp_path):
    """Mutation pin: the survivor tests above only mean something if the
    kill fires on a POSITIVE match. Prove the identity string is load-bearing
    — change ONE character of the recorded identity on an otherwise-owned
    live leg and the kill must refuse it."""
    out = _run_harness(tmp_path, """\
        sleep 300 &
        leg=$!
        real="$(ps -o lstart= -p "$leg" | tr -s ' ')"
        # Same length, one character off: a stale reading, not an empty one.
        stale="${real%?}X"
        P_PID[0]=$leg
        P_START[0]="$stale"
        P_NEXT=1
        _kill_live_legs
        if _alive "$leg"; then echo SURVIVES_ON_ONE_CHAR_DIFF; else echo KILLED_ANYWAY; fi
        kill "$leg" 2>/dev/null
        wait 2>/dev/null
        exit 0
    """)
    assert "SURVIVES_ON_ONE_CHAR_DIFF" in out, out


# ── wiring of the shipped runner ───────────────────────────────────────────
# These read run_tests.sh as TEXT, like the other runner guards: the kill loop
# moved to a sourced file, and a source in the WRONG place is the bug back
# again — a trap that fires before the source would call a function that does
# not exist yet and the pack dies un-cleaned (or, worse, a future edit
# re-inlines a blind kill).


def _runner_text():
    return RUNNER.read_text()


def test_the_runner_sources_the_kill_helper_before_arming_any_trap():
    src = _runner_text()
    src_line = next((i for i, l in enumerate(src.splitlines())
                     if re.search(r'^\.\s+"\$ROOT/scripts/leg_kill\.sh"', l)), None)
    assert src_line is not None, "run_tests.sh no longer sources scripts/leg_kill.sh"
    first_trap = next((i for i, l in enumerate(src.splitlines())
                       if re.match(r"^trap\s+\S+", l)), None)
    assert first_trap is not None, "run_tests.sh arms no traps??"
    assert src_line < first_trap, (
        f"the kill helper is sourced at line {src_line + 1}, after the first "
        f"trap at line {first_trap + 1} — a signal in that window calls a "
        "function that does not exist yet")


def test_the_pack_records_an_identity_for_every_leg_it_launches():
    src = _runner_text()
    assert re.search(
        r'P_START\[\$P_NEXT\]="\$\(ps -o lstart= -p \$! 2>/dev/null \| tr -s \' \'\)"',
        src), "the pack stopped recording each leg's launch-time identity (P_START)"
    assert "declare -a P_PID P_START" in src, "P_START is not a declared pack array"


def test_no_blind_kill_of_a_window_entry_survives_anywhere():
    """The two literals this card removed must not come back, in either file."""
    for path in (RUNNER, KILL_HELPER):
        src = path.read_text()
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert not re.search(r'kill\s+--\s+"-\$\{P_PID', line), (
                f"{path.name} kills a window pid without going through the "
                f"verified loop: {line}")
            assert not re.search(r'(?<![-\w])kill\s+"\$\{P_PID', line), (
                f"{path.name} issues a bare kill on a window pid: {line}")


def test_the_name_sweep_rule_still_holds():
    """t_6bb29d46's RULE survives this fix unchanged: no name-based sweep is
    added on the way to making the pid kills safe.

    Command POSITION, not substring: the runner PRINTS the literal
    `pkill -f run_tests.sh` in its SIGTERM forensic line (naming the prime
    suspect is the whole point of that message), and a guard that flags the
    quote would either force that message to stop naming the killer or get
    deleted as noise.
    """
    assert "NEVER stop a suite with a name-based sweep" in _runner_text()
    for path in (RUNNER, KILL_HELPER):
        for line in path.read_text().splitlines():
            if line.strip().startswith("#"):
                continue
            assert not re.match(r"\s*pkill\b", line), (
                f"{path.name} invokes a name-based sweep: {line}")
