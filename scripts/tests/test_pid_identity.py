"""The identity guard must be able to say NO — pinned deterministically.

The race these guards exist for cannot be reproduced on command (t_ffae6728:
pid reuse is a lottery, minutes-wide on a busy host, unforcible on demand).
What CAN be pinned is the GUARD: with a recorded pid whose identity does not
match, no kill-runner may be reached; with a matching one, the kill must go
through. Every case here uses a real, live process of this test's own as the
pid under test, and an injected kill-runner as the would-be weapon — so a
regression that reopens the #876 gate reaper (t_6d8f3c14) reddens this file,
not a queue retry.
"""

import datetime
import os
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pid_identity


def _tagged_sleeper(seconds=30):
    """A live, unreaped child with a unique token in its argv (a burner shape).

    Two details load_burners.sh already knew: the tag goes in argv as `$0`
    (a comment after a single simple command vanishes when sh execs it —
    measured here), and the script is two statements so the shell STAYS as
    the process holding that argv while its sleep runs.
    """
    tag = "hscc-pidguard-%s" % uuid.uuid4().hex
    proc = subprocess.Popen(["/bin/sh", "-c", "sleep %d; :" % seconds, tag],
                            start_new_session=True)
    return proc, tag


def _wait_identity(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ident = pid_identity.identity_of(pid)
        if ident is not None:
            return ident
        time.sleep(0.02)
    raise AssertionError("ps never answered for pid %d" % pid)


def _kill_child(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def _recorder(sink):
    """A kill-runner-shaped recorder: never signals, only records."""
    def kill(pgid_sig0, sig1=None):
        sink.append((pgid_sig0, sig1))
    return kill


def test_identity_of_answers_for_a_live_process_and_none_for_a_gone_one():
    proc, tag = _tagged_sleeper()
    try:
        lstart, command = _wait_identity(proc.pid)
        assert tag in command, "argv identity must carry the spawn token"
    finally:
        _kill_child(proc)
    assert pid_identity.identity_of(proc.pid) is None, (
        "a reaped pid must answer as gone — an empty identity is the "
        "already-dead case every caller skips on")


def test_a_width_capped_ps_still_carries_the_spawn_token():
    """The #894 red 'leg scripts' pin: procps truncates COMMAND at 80 columns.

    On the ubuntu runners the ps width is 80, the stat+lstart prefix costs
    30 of them, and the full 47-char tag crosses the line exactly: procps
    cut it mid-token, the needle failed against our OWN process, and every
    guarded kill was skipped — five failures across three files, one cause,
    green on macOS because BSD ps does not truncate a pipe. _ps asks for
    unlimited width (`-ww`) for this reason; this case recreates the runner
    condition (COLUMNS=80) so dropping the flag reddens on Linux, and is a
    no-op pin on macOS, where no width cap applies.
    """
    previous = os.environ.get("COLUMNS")
    os.environ["COLUMNS"] = "80"
    try:
        proc, tag = _tagged_sleeper()
        try:
            _wait_identity(proc.pid)
            assert pid_identity.identity_confirms(proc.pid, argv_needles=(tag,)), (
                "a width-capped ps lost the spawn token: the guard would "
                "skip its own survivors")
        finally:
            _kill_child(proc)
    finally:
        if previous is None:
            del os.environ["COLUMNS"]
        else:
            os.environ["COLUMNS"] = previous


def test_a_recorded_pid_with_the_wrong_lstart_is_never_signalled():
    """THE regression (t_ffae6728): mismatch = treat as already-dead, skip.

    The child here is real, alive, and killable; only the RECORDED identity
    is wrong — exactly the state of a recycled pid from a trace file. Neither
    the group kill nor the single-kill fallback may be reached.
    """
    killpg_calls, kill_calls = [], []
    proc, _tag = _tagged_sleeper()
    try:
        lstart, _command = _wait_identity(proc.pid)
        wrong = _shift_year(lstart)
        assert wrong != lstart
        delivered = pid_identity.kill_recorded_group(
            proc.pid, signal.SIGKILL, expected_lstart=wrong,
            kill_runner=_recorder(killpg_calls),
            kill_single_runner=_recorder(kill_calls))
        assert delivered is False
        assert killpg_calls == [], "killpg reached a mismatched identity"
        assert kill_calls == [], "the fallback kill reached a mismatched identity"
        assert proc.poll() is None, "the guard let a kill through a mismatch"
    finally:
        _kill_child(proc)


def test_a_recorded_pid_that_still_matches_is_signalled():
    """Non-vacuity for the guard above: a MATCH must reach the kill runner."""
    killpg_calls = []
    proc, _tag = _tagged_sleeper()
    try:
        lstart, _command = _wait_identity(proc.pid)
        delivered = pid_identity.kill_recorded_group(
            proc.pid, signal.SIGKILL, expected_lstart=lstart,
            kill_runner=_recorder(killpg_calls))
        assert delivered is True
        assert killpg_calls == [(proc.pid, signal.SIGKILL)]
    finally:
        _kill_child(proc)


def test_the_single_kill_fallback_only_runs_after_a_permitted_killpg():
    killpg_calls, kill_calls = [], []

    def killpg(pgid, sig):
        killpg_calls.append((pgid, sig))
        raise PermissionError  # BSD: killpg on a gone group answers EPERM

    def kill_single(pid, sig):
        kill_calls.append((pid, sig))

    proc, _tag = _tagged_sleeper()
    try:
        lstart, _ = _wait_identity(proc.pid)
        assert pid_identity.kill_recorded_group(
            proc.pid, signal.SIGKILL, expected_lstart=lstart,
            kill_runner=killpg, kill_single_runner=kill_single) is True
        assert killpg_calls == [(proc.pid, signal.SIGKILL)]
        assert kill_calls == [(proc.pid, signal.SIGKILL)]

        # …and a mismatched identity never reaches either runner.
        killpg_calls.clear()
        kill_calls.clear()
        assert pid_identity.kill_recorded_group(
            proc.pid, signal.SIGKILL, expected_lstart=_shift_year(lstart),
            kill_runner=killpg, kill_single_runner=kill_single) is False
        assert killpg_calls == [] and kill_calls == []
    finally:
        _kill_child(proc)


def test_current_group_kill_requires_the_argv_token_at_kill_time():
    """The pgrep→killpg window, pinned: a pid that lost our token is skipped."""
    killpg_calls = []
    mine, tag = _tagged_sleeper()
    stranger = subprocess.Popen(["/bin/sh", "-c", "sleep 30"],
                                start_new_session=True)
    try:
        _wait_identity(mine.pid)
        _wait_identity(stranger.pid)

        assert pid_identity.kill_current_group_of(
            mine.pid, signal.SIGKILL, argv_needles=(tag,),
            kill_runner=_recorder(killpg_calls)) is True
        # burners lead their own group: the pgid taken is the pid itself
        assert killpg_calls == [(mine.pid, signal.SIGKILL)]

        # A live pid that never carried the tag — what a recycled pid reads
        # like from a stale survivors list — must not be resolved, killed,
        # or reported as delivered.
        assert pid_identity.kill_current_group_of(
            stranger.pid, signal.SIGKILL, argv_needles=(tag,),
            kill_runner=_recorder(killpg_calls)) is False
        assert killpg_calls == [(mine.pid, signal.SIGKILL)], (
            "a stranger pid was routed to the kill runner")
    finally:
        for proc in (mine, stranger):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


def test_current_group_kill_skips_a_pid_that_died_before_getpgid():
    """ESRCH from getpgid is the already-dead case: skip, no exception."""
    gone = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
    gone.wait(timeout=5)
    assert pid_identity.kill_current_group_of(
        gone.pid, signal.SIGKILL, argv_needles=(),
        kill_runner=lambda pgid, sig: None) is False


def test_a_zombie_pid_is_dead_to_the_guard():
    """State Z: a kill is a no-op and the pid is one reap away from reuse.

    Pinned while migrating from the pre-guard `_alive()`, which excluded Z
    for the same reason: every observed victim of the #876 reaper started
    as a pid whose "liveness" was really a corpse awaiting a reap.
    """
    marker = Path(tempfile.mkdtemp(prefix="hscc-pidguard-")) / "born"
    proc = subprocess.Popen(["/bin/sh", "-c", ": > '%s'; exit 0" % marker])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.02)
        assert marker.exists(), "the child never reached its marker"
        time.sleep(0.2)  # reach the exit; never polled, so the child stays Z
        calls = []
        assert pid_identity.identity_of(proc.pid) is None, (
            "a zombie must answer as gone, not with a killable identity")
        assert pid_identity.kill_recorded_group(
            proc.pid, signal.SIGKILL, kill_runner=_recorder(calls)) is False
        assert calls == []
    finally:
        proc.wait(timeout=5)
        # t_176572a3: hscc-pidguard-* leaked per zombie-arm case.
        shutil.rmtree(marker.parent, ignore_errors=True)


def _shift_year(lstart):
    """A plausible-looking lstart one year off — a mismatch, not a format error."""
    fmt = "%a %b %d %H:%M:%S %Y"
    day = lstart.split()
    dt = datetime.datetime.strptime(
        "%s %s %s %s %s" % tuple(day), fmt)
    return dt.replace(year=dt.year + 1).strftime(fmt)
