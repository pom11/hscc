"""Identity guard for every kill of a pid this process does not hold a handle to.

The incident this exists for (t_ffae6728, forensics on t_6d8f3c14, PR #876's
queue gate reaped 2026-12-07 21:48-22:40): a cleanup path kills a pid that was
RECORDED at spawn time — read back from a trace file, or from a pgrep run
seconds or minutes earlier — without re-asking the kernel who answers to that
pid NOW. Pid values are recycled, and on a host where the queue gate, worker
cards and opencode panes pack side by side, recycling is routine. A killpg on
a recycled pid does not fail: it delivers, to whatever process group the
stranger leads now. That is how #876's live gate — bash 99486 plus its
leg_heartbeat and pytest, one group — was reaped wholesale by a scripts/tests
cleanup; the output signature of such a death is a stream that ends
mid-progress with zero FAILED lines and zero trap lines.

The rule the call sites follow:

  * A pid with a retained, live, unreaped handle (our own child,
    ``poll() is None``) may be signalled unguarded — the kernel cannot
    recycle the pid of a child we have not reaped.

  * Every other kill — a pid re-resolved from a trace line, a stale pgrep
    answer, any pid that is not OUR unreaped child — must pass
    ``identity_confirms()`` first, as close to the signal as the API allows.
    A mismatch means "our process is gone and a stranger holds the pid":
    treat it as already-dead and SKIP. Skipping is never worse: a
    still-ours survivor stays visible to the next sweep, while a stranger's
    group, once SIGKILLed, is just gone.

Residual window, stated honestly: ``ps`` answers ``lstart`` at whole-second
resolution, so a re-confirmation is exact to the second plus the
ps-to-killpg gap. That is a window of seconds against an unguarded kill that
is a lottery for as long as the recorded pid can sit around — orders of
magnitude tighter, not zero, and nothing POSIX offers on macOS is zero.
"""

import os
import subprocess


def _norm_lstart(value):
    """`ps -o lstart=` renders a leading-space day (`Dec  8`); compare tokens."""
    return " ".join(value.split())


def _ps(fields, pid):
    """stdout of `ps -ww -o <fields> -p <pid>`, or None for 'no such pid'.

    The -ww is not cosmetic: procps-ng truncates the COMMAND column at the
    detected screen width (80 on the CI runners), and the 5-token lstart
    column plus a 47-char burner tag crosses exactly that line. A truncated
    tail cuts the tag in half, the needle check below fails against our OWN
    process, and every guarded kill is skipped — the shape of PR #894's red
    'leg scripts' leg (green on macOS, whose BSD ps does not truncate).
    -ww means 'unlimited width' on procps and is a documented no-op-ish
    (512-then-unlimited) on BSD ps, so the needle sees the whole argv on
    both platforms.
    """
    try:
        out = subprocess.run(["ps", "-ww", "-o", fields, "-p", str(pid)],
                             capture_output=True, text=True)
    except OSError:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def identity_of(pid):
    """``(lstart, command)`` of the LIVE process at pid; None unless one lives there.

    ``lstart`` cannot change during a process's life, so a pid answering with
    a different one is a different process. ``command`` is the full argv —
    stable identity for anything spawned with a unique token in it.

    A ZOMBIE answers as None. It exists in the kernel and ps still prints its
    fields, but a kill is a no-op against it and its pid is released on the
    very next reap — the moment a stale-kill could fire. "Not killable now,
    pid about to be recycled" is the already-dead case, so the guard says no
    (this is what the pre-guard `_alive()` already got right).
    """
    s = _ps("stat=,lstart=,command=", pid)
    if s is None:
        return None
    toks = s.split(None, 6)  # stat, 5 lstart tokens, then the argv
    if not toks or toks[0].startswith("Z"):
        return None
    if len(toks) < 6:
        return None  # not a ps we can read as identity — treat as unknown
    return _norm_lstart(" ".join(toks[1:6])), (toks[6] if len(toks) > 6 else "")


def identity_confirms(pid, expected_lstart=None, argv_needles=()):
    """Is the process answering to ``pid`` right now demonstrably the one meant?

    ``expected_lstart``: the lstart recorded while the process was still ours.
    ``argv_needles``: tokens that must still appear in argv — a run-uuid
    burner tag qualifies, a stranger cannot acquire it by accident.

    False means "not ours" (gone, or a stranger holds the pid). Callers that
    take this False MUST skip the kill, never retry or fall through.
    """
    ident = identity_of(pid)
    if ident is None:
        return False
    lstart, command = ident
    if expected_lstart is not None and lstart != _norm_lstart(expected_lstart):
        return False
    return all(needle in command for needle in argv_needles)


def kill_recorded_group(pid, signum, *, expected_lstart=None,
                        argv_needles=(), kill_runner=None,
                        kill_single_runner=None):
    """``killpg(pid, signum)`` — the group a RECORDED pid leads — only while
    pid is still demonstrably that process. True if a signal was delivered.

    The ``os.kill`` fallback answers the BSD quirk where killpg on an
    already-gone group raises PermissionError, not ProcessLookupError. Both
    runners are injectable so the guard can be pinned without killing
    anything (merge_queue's ``kill_runner=`` seam, same idea).
    """
    if not identity_confirms(pid, expected_lstart, argv_needles):
        return False
    kill = kill_runner or os.killpg
    kill_single = kill_single_runner or os.kill
    try:
        kill(pid, signum)
        return True
    except (ProcessLookupError, PermissionError):
        try:
            kill_single(pid, signum)
            return True
        except (ProcessLookupError, PermissionError):
            return False


def kill_current_group_of(pid, signum, *, argv_needles=(), kill_runner=None,
                          getpgid_runner=None):
    """Take whatever group ``pid`` currently leads, but only while pid still
    carries every ``argv_needles`` token — re-confirmed AFTER getpgid, i.e.
    as late as the API allows before killpg.

    For survivors found by an earlier ``pgrep -f tag``: the pgrep answer is a
    snapshot, and between it and this call the pid may have died and been
    handed to a stranger who then leads a stranger's group. The needle
    re-check at the last moment is what closes that; a pid that no longer
    carries our tag is, by the same definition pgrep used to find it, no
    longer one of ours.
    """
    if not identity_confirms(pid, None, argv_needles):
        return False
    getpgid = getpgid_runner or os.getpgid
    kill = kill_runner or os.killpg
    try:
        pgid = getpgid(pid)
    except OSError:
        return False  # died between the survivors query and now: already dead
    if not identity_confirms(pid, None, argv_needles):
        return False  # changed hands inside the getpgid window
    try:
        kill(pgid, signum)
        return True
    except (ProcessLookupError, PermissionError):
        return False
