"""CLI commands and entry point for the HSCC daemon.

Command OUTPUT (a result the user asked for) is rendered through the shared
Rich theme module (``hscc_daemon.cli_theme``) so it matches the Hermes default
palette. Lines a background daemon writes to stdout during its live loop (the
``stream_watcher`` tail inside ``cmd_watch``, the ``log()`` calls inside
``cmd_start_daemon``) are NOT restyled — see the per-command notes.

``--json`` machine output is a hard invariant: any command whose output is
parsed by the daemon / scripts / ios console stays byte-identical. Rich only
decorates the human path, and Rich's Console auto-degrades to plain text (no
ANSI) when stdout is not a tty, which the no-ANSI regression test pins.
"""

import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from .cli_theme import (
    esc,
    make_console,
    make_panel,
    make_status_panel,
    make_table,
)
from .util import unblock_stop_signals


def _console(**kwargs):
    """A themed Console; theme auto-detects (dark/light) at render time.

    Pass ``file=`` from tests to capture output; a non-tty ``file`` makes Rich
    degrade to plain text (no ANSI escapes), which the regression tests pin.
    """
    return make_console(**kwargs)


def _detach_stdio():
    """Point stdin/stdout/stderr at /dev/null in the daemonised child (F6).

    WHY: ``cmd_start`` double-forks but never redirected the standard streams,
    so the daemon inherited the caller's terminal. Two consequences, both real:

      1. the daemon (and any sparkrun/docker child it spawns) could write into
         the operator's terminal whenever it liked;
      2. the daemon HELD the caller's stdout open. A caller that waits for its
         stdout to close — ``hscc start | cat``, a tool capturing output, an
         editor's shell integration — blocked forever even though ``hscc start``
         had already printed its panel and returned.

    Redirecting to DEVNULL rather than ``os.close(1)``: closing fd 1 leaves the
    descriptor free, and the next ``open()`` anywhere in the daemon silently
    takes fd 1 — after which its file content is written into the caller's pipe,
    which is strictly worse than today. A device keeps fd 1 valid and inert.

    Best-effort by design: this runs after fork and before the loop, and a
    failure here must not kill a daemon that is otherwise fine, so every step is
    guarded and any error is swallowed (logged if logging still works).
    """
    try:
        fd = os.open(os.devnull, os.O_RDWR)
    except OSError:
        try:
            f = open(os.devnull, "r+")
        except OSError:
            return
        try:
            for std in (0, 1, 2):
                os.dup2(f.fileno(), std)
        except OSError:
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass
        return
    try:
        for std in (0, 1, 2):
            os.dup2(fd, std)
    except OSError:
        pass
    finally:
        if fd > 2:
            try:
                os.close(fd)
            except OSError:
                pass


# Upper bound on how long the `hscc start` parent waits for the grandchild's
# single-instance verdict (t_52bd498e). Normal path: verdict arrives in ms.
# The bound only matters when the grandchild dies before writing one — and
# it must EXCEED the contender's own wait (daemon_singleton.
# CONTEND_WAIT_SECONDS=30) plus slack, so a refusing contender still gets
# its verdict reported instead of the parent timing out into the classic
# "started" panel. conftest pins it to 0 for fork-emulating tests.
_START_VERDICT_TIMEOUT = 40.0


def _read_start_verdict(rfd, timeout=None):
    """Read the grandchild's single-instance verdict from the pipe, at most
    ``timeout`` seconds. Returns the verdict string or None (timeout / EOF /
    any error ⇒ None, and the caller falls back to the classic panel).

    Bounded by contract: `hscc start` must never block on a daemon it already
    detached from (the F6 lesson), so this is a select() + single read, not a
    blocking readline. The verdict is tiny (< 4 KB) so one read suffices.
    ``_START_VERDICT_TIMEOUT`` is a module constant precisely so the test
    suite can pin it to 0 (conftest): fork-emulating tests must never sit in
    a real select(), while production waits the full window so a contending
    grandchild (which itself waits up to CONTEND_WAIT_SECONDS) still gets
    its verdict reported.
    """
    import select
    if timeout is None:
        timeout = _START_VERDICT_TIMEOUT
    try:
        ready, _, _ = select.select([rfd], [], [], timeout)
        if not ready:
            return None
        data = os.read(rfd, 4096)
        return data.decode("utf-8", "replace") or None
    except (OSError, ValueError):
        return None


def cmd_start():
    """Start the daemon in the background."""
    from .daemon_ops import get_pid, save_pid, write_stopped
    from . import log
    from .state import ensure_state_dir
    from .daemon_ops import run_daemon_loop

    console = _console()

    existing_pid = get_pid()
    if existing_pid:
        try:
            os.kill(existing_pid, 0)
            console.print(
                make_status_panel(
                    f"Daemon already running (PID {existing_pid})",
                    status="warn", title="start",
                )
            )
            # An idempotent end state — the daemon runs, which is what a
            # start asked for (finding 11, card t_90f3e980). bootstrap and
            # restart_daemon.sh lean on THIS staying 0: only a REFUSED or
            # FAILED verb turns red.
            return 0
        except OSError:
            write_stopped()

    console.print("Starting hscc_daemon...")
    log("Daemon starting")

    # Verdict pipe (t_52bd498e): the grandchild now claims the single-instance
    # lock BEFORE serving, and its claim verdict ("ok" / "refused\t<why>") is
    # written here so the parent can report the TRUTH instead of always
    # printing "started". The parent reads with a bounded select so a
    # verdict-less daemon (old crash window, pipe write failure) still gets
    # the classic success panel — behaviour only gets more honest, never
    # slower or blocking. Created BEFORE the first fork so both children
    # inherit both ends; every branch closes what it does not use.
    try:
        _rfd, _wfd = os.pipe()
    except OSError:
        _rfd = _wfd = None

    # Fork into background
    pid = os.fork()
    if pid > 0:
        # Parent: the children hold their own inherited write end, so ours is
        # closed immediately — if the grandchild dies before writing, the
        # parent sees EOF (→ None → classic panel) instead of waiting out the
        # full bound, and no fd leaks per start invocation.
        if _wfd is not None:
            try:
                os.close(_wfd)
            except OSError:
                pass
        verdict = _read_start_verdict(_rfd) if _rfd is not None else None
        if _rfd is not None:
            try:
                os.close(_rfd)
            except OSError:
                pass
        if verdict and verdict.startswith("refused"):
            reason = verdict.split("\t", 1)[1] if "\t" in verdict else "unknown"
            # Rich markup: reason is our own text but can carry paths — esc().
            console.print(
                make_status_panel(
                    f"start refused — {esc(reason)}",
                    status="error", title="start",
                )
            )
            # Finding 11 (card t_90f3e980): a printed error used to exit 0 —
            # every script/chainer downstream saw a successful start.
            return 1
        started_pid = pid
        if verdict and verdict.startswith("ok"):
            _rest = verdict.split(None, 1)
            if len(_rest) > 1 and _rest[1].strip().isdigit():
                started_pid = int(_rest[1].strip())  # the real daemon pid
        try:
            console.print(
                make_status_panel(
                    f"hscc_daemon started (PID {started_pid})",
                    status="ok", title="start",
                )
            )
        except Exception:
            console.print(
                make_status_panel(
                    f"hscc_daemon started (child PID {started_pid})",
                    status="ok", title="start",
                )
            )
        return 0

    # Child — become daemon
    os.setsid()
    signal.signal(signal.SIGTERM, _sigterm_handler)
    signal.signal(signal.SIGINT, _sigterm_handler)
    # Both children inherit the caller's signal MASK, and a mask survives the
    # forks: a disposition without an unblocked signal never dispatches, so
    # `hscc stop` would SIGTERM a daemon that can never answer (t_81e00872).
    unblock_stop_signals()

    os.chdir(os.path.expanduser("~"))

    # Re-fork so no controlling terminal
    pid2 = os.fork()
    if pid2 > 0:
        if _rfd is not None:
            try:
                os.close(_rfd)
            except OSError:
                pass
        if _wfd is not None:
            try:
                os.close(_wfd)
            except OSError:
                pass
        os._exit(0)

    # Grandchild. Detach the standard streams BEFORE anything else runs: this
    # is the point after which nobody owns the caller's terminal any more, and
    # leaving fd 0/1/2 attached is what made `hscc start` hold the caller's
    # pipe open (F6) and let the daemon write into the operator's terminal.
    # The verdict pipe fds (>=3) are deliberately NOT detached fds and stay
    # valid across the dup2s.
    _detach_stdio()
    if _rfd is not None:
        try:
            os.close(_rfd)
        except OSError:
            pass

    # SINGLE-INSTANCE CLAIM (t_52bd498e) BEFORE any pid-file bookkeeping.
    # This grandchild is the process that would actually serve, so it is the
    # process that must own the claim — and it must own it BEFORE save_pid():
    # the 2026-10 twin incident began exactly here (an orphaned fork whose
    # save_pid was later clobbered by launchd's write_stopped+save_pid, while
    # the orphan kept serving). If the claim is refused a live loop already
    # holds supervision: exit 3 loudly WITHOUT touching the pid file (the
    # holder's label stays intact and `hscc status` keeps telling the truth).
    # run_daemon_loop re-asserts the same idempotent claim as its unbypassable
    # backstop, so no future caller can skip this by invoking the loop
    # directly. Claiming only AFTER the second fork is deliberate: a claim
    # taken by the parent/first child would record a pid that is microseconds
    # from death and open a break-the-lock race against a concurrent start.
    from . import daemon_singleton as _singleton
    ok, why = _singleton.hold_daemon_loop_lock_fail_open()
    _verdict = (f"ok {os.getpid()}" if ok else f"refused\t{why}")
    if _wfd is not None:
        try:
            os.write(_wfd, _verdict.encode("utf-8", "replace"))
        except OSError:
            pass
        finally:
            try:
                os.close(_wfd)
            except OSError:
                pass
    if not ok:
        log(f"hscc start refused: {why}", "ERROR")
        os._exit(3)
    if why:
        log(f"hscc start single-instance WARN: {why}", "WARN")

    # Grandchild — write the PID exactly ONCE here, after the final fork, so
    # ~/.hscc/daemon.pid reflects the ONE process that actually serves (the
    # grandchild). The parent branch above does NOT save_pid(): writing it
    # there too makes the file a race between the short-lived first child and
    # the long-lived grandchild, and whichever wins may point at the wrong
    # (already-exited) process — the stale-pid class of bug that made
    # `hscc status` / `hscc stop` trust a dead pid. The grandchild is the
    # single owner, matching cmd_start_daemon (the launchd path), so start,
    # stop, status and launchd agree on one ownership model.
    save_pid()

    try:
        run_daemon_loop()
    except SystemExit as e:
        # Control flow (a refusal from the loop's own backstop claim, or a
        # deliberate exit) — not a crash we should paper over. We never
        # became the holder in the refusal case, and release_daemon_lock is
        # ownership-gated anyway.
        try:
            from . import daemon_singleton as _s
            _s.release_daemon_lock()
        except Exception:
            pass
        os._exit(e.code if isinstance(e.code, int) else 1)
    except Exception as e:
        log(f"Daemon crashed: {e}", "ERROR")
        write_stopped()
        try:
            from . import daemon_singleton as _s
            _s.release_daemon_lock()
        except Exception:
            pass
        os._exit(1)


def _sigterm_handler(signum, frame):
    """Handle SIGTERM for graceful shutdown."""
    from .daemon_ops import write_stopped
    from . import log
    log(f"Received signal {signum}, shutting down...")
    write_stopped()
    # The claim (t_52bd498e) is ownership-gated and this handler can fire
    # BEFORE the grandchild took the claim (signal between forks) — release
    # is a no-op then, and correct when we already hold it.
    try:
        from . import daemon_singleton as _s
        _s.release_daemon_lock()
    except Exception:
        pass
    os._exit(0)


def _run_event_driven_daemon(stop_event):
    """Event-driven daemon loop (placeholder — needs event_driven.py)."""
    pass


def cmd_stop():
    """Stop the daemon."""
    from .daemon_ops import get_pid, write_stopped
    from . import log

    console = _console()

    pid = get_pid()
    if not pid:
        console.print(
            make_status_panel(
                "Daemon is not running", status="warn", title="stop"
            )
        )
        write_stopped()
        # Finding 11 (card t_90f3e980): 0 on purpose — a stop against a
        # stopped daemon is the end state requested; restart scripts chain
        # on it staying green.
        return 0

    console.print(f"Stopping hscc_daemon (PID {pid})...")
    log("Daemon stop requested")

    rc = 0
    try:
        os.kill(pid, signal.SIGTERM)
        for i in range(10):
            time.sleep(1)
            try:
                os.kill(pid, 0)
            except OSError:
                console.print(
                    make_status_panel(
                        f"hscc_daemon stopped (PID {pid})",
                        status="ok", title="stop",
                    )
                )
                return 0
        os.kill(pid, signal.SIGKILL)
        console.print(f"hscc_daemon force-killed (PID {pid})")
    except ProcessLookupError:
        console.print("hscc_daemon already stopped")
    except Exception as e:
        # Exception text is DATA (an OSError message can carry a path with
        # arbitrary brackets) — escape before it reaches Rich markup.
        console.print(f"Error stopping daemon: {esc(e)}")
        # Finding 11 (card t_90f3e980): this printed error used to exit 0 —
        # a FAILED stop must be red for every caller.
        rc = 1
    finally:
        write_stopped()
    return rc


# Streams shown in `hscc status`, in a stable order. Only streams with state on
# disk (or the ones the daemon knows about) are listed; "heartbeat"/"nas" etc.
# fall through to a "never" row when the daemon hasn't written them yet.
# "proxy" joined LAST (t_9c8528df): the 2026-12-21 outage ran 1h44m with
# :4000 dead while this table showed every stream OK — the proxy verdict
# stream existed on disk and was simply never rendered here. A management-
# plane entrypoint outage must never be representable as "all streams OK".
_STATUS_STREAMS = ["dgx", "gateway", "local", "heartbeat", "nas", "watchdog",
                   "triggers", "engine_wedge", "dispatcher", "gateway_leak",
                   "proxy",
                   # t_a51cbbed: the disk watermarks. A full volume is the
                   # one fault that kills EVERY worker class identically and
                   # leaves no per-stream fingerprint — it earns its own row.
                   "disk"]


def _open_proxy_alarm(proxy_state):
    """The raised-at stamp of an OPEN proxy stall alarm, or None (t_9c8528df).

    ``stall_alerted_at`` is the durable throttle stamp of
    ``health._proxy_stall_alert``; the healthy recovery write drops it (the
    healthy branch rewrites the row WITHOUT the stamp — health.py). So a
    stamp present while ``ok`` is not True is the honest signal that the
    alarm is still OPEN — service has not been observed healthy since. An
    absent/unknown ``ok`` counts as OPEN: when in doubt this surface names
    the alarm, it never buries one.
    """
    if not isinstance(proxy_state, dict):
        return None
    stamp = proxy_state.get("stall_alerted_at")
    if stamp and proxy_state.get("ok") is not True:
        return stamp
    return None


def _status_for(state):
    """Derive a human status string + ok sign from a stream state row.

    ``ok`` is a boolean contract (AUDIT t_f73d5f21 F2): a stream that is
    healthy but wants to NAME a degradation keeps ``ok: True`` and puts
    the episode in a top-level field whose value starts with "WARN: "
    (the same warn shape the cron-watcher / proxy-router verify rows
    use). Such a stamp reads WARN here — the episode was invisible the
    moment it left ``ok``; only ever when the stamp is NOT stale, the
    same law disk_pressure applies to its watermark rows.
    """
    ok = state.get("ok", state.get("blocked", "?"))
    if state.get("blocked"):
        return "BLOCKED", "▌"
    if ok is True:
        if not _status_stamp_stale(state.get("timestamp")):
            for val in state.values():
                if isinstance(val, str) and val.startswith("WARN: "):
                    return "WARN", "!"
        return "OK", "✓"
    if ok is False:
        return "FAIL", "✗"
    return str(ok), "—"


def _status_stamp_stale(ts, max_age_s=900):
    """True when a status stamp's own ``timestamp`` is older than ~2
    gateway_leak-class ticks (the table refreshes every 60s; 900s is a
    generous floor). A stale stamp is UNKNOWN, not a live WARN — an
    old episode must not haunt a recovered stream forever. Unparseable
    or missing: treated as fresh, so a stamp that cannot date itself
    still names its WARN (naming beats burying)."""
    if not ts:
        return False
    try:
        t = datetime.fromisoformat(str(ts))
    except (ValueError, TypeError):
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t > timedelta(seconds=max_age_s)


def cmd_status():
    """Show daemon status and last check results.

    RUNNING is reported ONLY when the durable ``daemon_liveness()`` signal
    confirms the daemon is genuinely alive: the pid file exists AND that pid
    is a live process AND the heartbeat is fresh. If the pid is gone OR the
    heartbeat is stale, we report NOT-RUNNING — never "RUNNING alive" — and
    surface the unexpected-exit so the operator can see a dead daemon at a
    glance rather than being told it is alive.
    """
    from .daemon_ops import daemon_liveness
    from .state import read_all_states

    console = _console()

    liv = daemon_liveness()
    liv_state = liv["state"]

    # Keep the panel line concise: panels clip a single long line at the
    # terminal width, and the unexpected-exit/pid detail must NOT be lost to
    # that clipping. We print the short status in the panel, then surface any
    # dead/stale detail as its own distinct wrapped line below it.
    detail = None
    if liv_state == "running-fresh":
        # Genuinely alive: pid present + alive + fresh heartbeat.
        status, note = "RUNNING", f"alive (PID {esc(liv['pid'])})"
    elif liv_state == "running-stale-heartbeat":
        # Process present but the durable heartbeat stopped advancing — the
        # operator's dead-daemon case. Surface it loudly, never "RUNNING".
        status, note = "STOPPED", "stale heartbeat"
        detail = (f"possible unexpected exit / stale heartbeat — Heartbeat "
                  f"last advanced {esc(liv['last_heartbeat'])} (older than "
                  f"HEARTBEAT_STALE_AFTER); PID {esc(liv['pid'])} still present but "
                  "not supervised, treat as dead daemon.")
    elif liv_state == "running-no-heartbeat":
        # Pid alive but no heartbeat written yet — the pid file alone cannot
        # durably confirm the daemon, so report NOT-RUNNING (errs safe).
        status = "STOPPED"
        note = f"pid alive but no durable heartbeat (PID {liv['pid']})"
        detail = "The pid file exists but no heartbeat has ever been written — " \
                 "cannot confirm the daemon is alive; treat as not running."
    else:  # pid-gone
        # pid file absent ⇒ clean stop; pid present but not alive ⇒ stale PID file.
        if liv["pid_file_present"]:
            status, note = "STOPPED", "stale PID file"
            detail = (f"PID file names {liv['pid']} but that process is not "
                      "alive — possible unexpected exit; pid file cleaned up.")
        else:
            status, note = "STOPPED", ""

    state_role = "ok" if status == "RUNNING" else "warn"
    console.print(
        make_status_panel(
            f"HSCC Daemon Status — {status} {note}".strip(),
            status=state_role, title="status",
        )
    )
    if detail:
        # The operator's glance-line for a dead daemon: a distinct wrapped
        # line that cannot be clipped like a single-line panel body.
        console.print(f"[warn]  ! {detail}[/warn]")
        console.print()

    # TWIN-LOOP SURFACE (t_52bd498e): the 2026-10 incident was TWO full
    # daemon loops serving side-by-side for 2+ days while status cheerfully
    # reported the pid-file owner. The single-instance lock now refuses a
    # twin at startup, but status still reports one (an old build's fork, a
    # manual loop bypassing the CLI) whenever the process scan finds >1
    # loop-entry-point process. This line is a REPORT, never an action:
    # status must not be able to kill anything.
    try:
        from . import daemon_singleton
        inst = daemon_singleton.daemon_instance_report()
        if inst.get("twin"):
            console.print(
                f"[error]  ! TWIN LOOP DETECTED: {esc(inst['loop_processes'])} "
                "daemon-loop processes are running (expected 1). The lock "
                f"holder is '{esc(inst['holder'] or 'unknown')}'. Inspect the "
                "pids (`ps -eo pid,ppid,lstart,command | grep hscc`), verify "
                "which owns the pid file, then SIGKILL the orphan (NOT the "
                "pid-file/launchd owner — a TERM'd twin deletes the holder's "
                "pid file via write_stopped).[/error]")
            console.print()
        elif inst.get("lock_stale_claim"):
            console.print(
                "[dim]  note: a stale daemon single-instance lock was found "
                "(holder dead); the next daemon start breaks it "
                "automatically.[/dim]")
    except Exception:
        # Same silence contract as _print_update_notice: a broken diagnostic
        # must never take the status surface down.
        pass

    # Update notice BEFORE the stream table (and before the "no state data"
    # early return below): a fresh machine whose daemon has written no state
    # yet should still see "a newer release is out", and the notice is the
    # one line on this surface that does not depend on stream state at all.
    _print_update_notice(console)

    # MEMORY-CAPTURE AGE (t_d1276904): the fleet ran memory-dead 4.5h with
    # every stream below green — capture is not a daemon stream, so this is
    # the one status line that looks at the memori store. Detect-only;
    # silence on an un-onboarded machine keeps every pre-existing status
    # assertion below byte-identical (hscc_daemon/memory_capture.py).
    try:
        from . import memory_capture
        memory_capture.render_status(console)
    except Exception as exc:
        # Same naming posture as the row itself: a broken diagnostic is
        # reported, never swallowed.
        console.print(f"[warn]  ! memory capture: check unavailable: {esc(exc)}[/warn]")

    states = read_all_states()

    if not states:
        console.print("  No state data yet (no checks have run)")
        # RT-1 self-audit (t_b6345dfc): the no-state path still runs the
        # audit — "nothing has ever verified" is precisely the UNCHECKED
        # posture the audit exists to name once it persists N passes.
        _print_self_audit(console, states)
        return

    stream_any = any(name in states for name in _STATUS_STREAMS)
    if stream_any:
        table = make_table("Check Streams")
        table.box = None  # borderless: row lines lead with the stream name
        table.add_column("Stream", justify="left")
        table.add_column("Status", justify="left")
        table.add_column("Last Check", justify="left")
        table.add_column(" ", justify="left")
        for stream_name in _STATUS_STREAMS:
            state = states.get(stream_name)
            if not state:
                table.add_row(stream_name, "—", "never", "—")
                continue
            ts = state.get("timestamp", "?")[:19]
            status_str, ok_char = _status_for(state)
            # An OPEN proxy stall alarm NAMED on its own row (t_9c8528df):
            # the table's FAIL alone buried the 2026-12-21 outage for 1h44m.
            alarm = (_open_proxy_alarm(state)
                     if stream_name == "proxy" else None)
            # t_a51cbbed: the disk watermark is a NAMED condition, never a
            # FAIL — the check is healthy, the volume is low. The row names
            # which watermark is current so `hscc status` reads as the same
            # episode the daemon log named once.
            wm = (state.get("watermark") if stream_name == "disk"
                  and isinstance(state, dict) else None)
            if alarm:
                row_status = "[error]FAIL (stall alarm)[/error]"
            elif wm in ("warn", "refuse"):
                row_status = f"[warn]WARN ({esc(wm)})[/warn]"
            elif wm == "unknown":
                row_status = "[warn]UNKNOWN (probe failed)[/warn]"
            elif status_str == "FAIL":
                row_status = f"[error]{status_str}[/error]"
            elif status_str == "WARN":
                # F2 warn-shape: named, colored — never silent, never FAIL.
                row_status = f"[warn]{status_str}[/warn]"
            elif status_str == "BLOCKED":
                row_status = f"[warn]{status_str}[/warn]"
            else:
                row_status = status_str
            # stream_name / timestamp come from files on disk — DATA.
            table.add_row(esc(stream_name), row_status, esc(ts), esc(ok_char))
        console.print(table)

        # OPEN proxy stall alarm: its own loud line, never just a table row
        # (t_9c8528df — the outage logged a stall alarm EVERY MINUTE while
        # no rendered surface named it). Carries the raised-at stamp and the
        # measured recovery order.
        alarm = _open_proxy_alarm(states.get("proxy"))
        if alarm:
            port = (states.get("proxy") or {}).get("port")
            console.print(
                f"[error]  ! proxy{f' :{esc(str(port))}' if port else ''}: "
                "OPEN stall alarm (raised "
                f"{esc(str(alarm))}) — the worker entrypoint is unhealthy and "
                "repair has not restored it. If sparkrun's state is stale "
                "(tracked PID dead), the measured recovery is "
                "`sparkrun proxy stop` then `sparkrun proxy start` with the "
                "fleet hosts.[/error]")

        # t_a51cbbed: the disk line is printed on EVERY posture, green
        # included — both watermarks belong on the surface BEFORE they bite
        # (an operator who first learns the trip points from a red row has
        # learned them one incident late).
        disk_state = states.get("disk")
        if disk_state:
            from . import disk_pressure as _dp
            console.print(f"[dim]{esc(_dp.status_detail(disk_state))}[/dim]")
        console.print()

    # GPU LOW-POWER WEDGE (t_b3264d8c): a declared episode gets its OWN
    # named node lines, measured — the 2026-12 incident class ran SEVEN
    # DAYS with every surface reading OK, so "a row somewhere in a table"
    # is not enough; each wedged node is named with its clock/W and the
    # fix. Reads the states dict ALREADY loaded above — no new IO, and
    # membership of _STATUS_STREAMS is the registration card's move.
    try:
        from . import gpu_low_power_wedge as _gw
        for _line in _gw.wedge_lines(states.get("gpu_low_power_wedge") or {},
                                     escape=esc):
            console.print(f"[error]  ! {_line}[/error]")
    except Exception:
        # Same silence contract as the twin-loop diagnostic: a broken
        # extra must never take the status surface down.
        pass
    console.print()

    wd_state = states.get("watchdog")
    if wd_state:
        # ``reason`` is the watchdog's own text — it can quote a log line, a
        # path, or tool output, so it is DATA and must never be markup-parsed.
        console.print(make_panel(
            "watchdog",
            f"Blocked:  {esc(wd_state.get('blocked', False))}\n"
            f"Reason:   {esc(wd_state.get('reason', ''))}\n"
            f"Restarts: {esc(wd_state.get('auto_restart_count', 0))}",
        ))
        console.print()

    tr_state = states.get("triggers")
    if tr_state:
        console.print(make_panel(
            "Trigger Engine",
            f"Rules:   {tr_state.get('rules_evaluated', 0)}\n"
            f"Actions: {tr_state.get('actions_fired', 0)}",
        ))

    # RT-1 self-audit (t_b6345dfc): blind rows, rendered after every
    # pre-existing line so the status surface's shape is unchanged while
    # nothing persists. Renders nothing on a clean fleet.
    _print_self_audit(console, states)

    # NESTED 07: gate-held cards stay `ready`, so no stream row would ever
    # name them — design demands the hold reason on `hscc status`. Reads the
    # dispatch_gated plane through gate_holds (the ONE reader); renders
    # nothing while no board answers a hold, and an honest UNKNOWN line when
    # a board cannot be read. A broken extra must never take the status
    # surface down (same silence contract as the wedge block above), EXCEPT
    # that a failed read is itself the named condition, so faults print.
    try:
        from . import gate_holds as _gh
        _held = _gh.collect_holds(registered_only=True)
        _lines = _gh.render_holds(_held["holds"], _held["errors"])
        if _lines:
            console.print(make_panel(
                "gate holds (ready, refused)",
                "\n".join(esc(l) for l in _lines),
            ))
    except Exception as e:                                     # noqa: BLE001
        console.print(f"[warn]gate holds: UNKNOWN (reader failed: {esc(e)})[/warn]")


def _print_self_audit(console, states):
    """Named findings for rows that have not verified anything for N passes.

    RT-1 (t_b6345dfc, REPORTING-TRUTH): a check that cannot see must never
    be read as a clean result. Streams whose stamp is stale, absent, or a
    non-verdict (``ok`` neither True nor False) count as blind passes;
    after ``threshold_runs`` (``~/.hscc/report-audit.json``, default 3 —
    see :mod:`hscc_daemon.report_audit`) consecutive blind passes the row
    is named on its own line:

    ``row <name> has not verified anything since <ts>: <reason>``

    Unlike ``_print_update_notice``, a FAILURE HERE IS NOT SILENCE: this
    surface's whole purpose is to report blindness, and a self-audit that
    goes quietly blind is the exact defect the REPORTING-TRUTH family
    exists to kill. A broken audit prints one warn line naming why.

    READ-ONLY (SEND-BACK 1061, RT-1c taken to its logical end): a status
    render evaluates IN MEMORY and never saves. An observer's read must
    not mutate the audit ledger — the daemon's
    :func:`report_audit.persist_pass` is the ledger's only writer, and a
    matured finding renders from the persisted ledger UNCHANGED here
    (rendering is decoupled from counting in ``evaluate``: once a row
    sits at N it names on every pass, advanced or not).
    """
    try:
        from . import report_audit
        threshold = report_audit.load_config()
        rows = report_audit.rows_from_states(states)
        findings, _counters_next = report_audit.evaluate(
            rows, report_audit.load_counters(), threshold=threshold)
    except Exception as exc:
        console.print(f"[warn]  ! self-audit unavailable: {esc(exc)}[/warn]")
        return
    for finding in findings:
        # Row name/reason come from state files on disk — DATA.
        console.print(f"[warn]  ! {esc(finding['text'])}[/warn]")


def _print_update_notice(console):
    """One dim INFO line when a newer release is cached (never anything else).

    Ambient surface (card t_a4055572): reads ``~/.hscc/update-check.json``
    ONLY — status must never block on the network or make status fail — and
    prints only when the cache says newer AND is inside the 24h window
    (spec: "status with stale cache (>24h) prints nothing"). Everything this
    could get wrong (no cache, corrupt cache, old cache, bad version strings,
    an unexpected exception in the module) lands in the same place: silence.
    Status' exit code and every pre-existing line are untouched (pinned by
    the byte-comparison tests in test_update_check.py).
    """
    try:
        from . import update_check
        notice = update_check.check_from_cache()
        if notice:
            console.print(f"[dim]update:[/dim] HSCC "
                          f"{esc(notice['latest_tag'])} available "
                          f"(installed {esc(notice['installed'])}); "
                          f"upgrade: {esc(notice['upgrade_cmd'])}")
    except Exception:
        # Quiet by contract. A broken update notice must never take the
        # status surface down — the daemon health table is what operators
        # read here; the update line is decoration at most.
        pass


def _extract_repo_flag(argv):
    """Pull ``--repo <path>`` / ``--repo=<path>`` and ``--json`` out of argv.

    Returns ``(repo_or_None, has_repo_flag, json_mode, rest)``. ``--repo`` with
    no value is an error the caller surfaces — silently defaulting to cwd would
    hide a typo in the one command whose whole point is the posture HERE.
    """
    repo = None
    has_repo = False
    json_mode = False
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            json_mode = True
            i += 1
            continue
        if a == "--repo":
            has_repo = True
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                repo = argv[i + 1]
                i += 2
                continue
            i += 1
            continue
        if a.startswith("--repo="):
            has_repo = True
            repo = a.split("=", 1)[1]
            i += 1
            continue
        rest.append(a)
        i += 1
    return repo, has_repo, json_mode, rest


def _refuse_check_argv(msg):
    """Refuse a malformed ``hscc check`` invocation: named, exit 2.

    Same refusal shape ``_cmd_check_repo``'s leftover-token branch already
    uses (``cli.py`` sys.exit(2)) — a usage error must never fall through
    into an executing branch (the rule the repo adopted post-incident;
    AUDIT-cli t_95a306d6).
    """
    _console().print(f"[error]{esc(msg)}[/error]")
    sys.exit(2)


def cmd_check(stream=None, *rest):
    """Run a single check cycle — or, with ``--repo``, the address-guard posture.

    Ad-hoc (from the terminal): prints the result only and NEVER writes the
    shared stream-state files the daemon owns. If a CLI-side check fails where
    the daemon succeeds (TCC, off-LAN laptop, a transient blip), `hscc status`
    must keep reporting what the daemon observes — a manual failure must not
    masquerade as a fleet failure.

    ``hscc check --repo <path>`` (t_5abdb13d): reports the commit-time address
    guard's TRUE posture for that checkout by calling ``posture()`` from the
    shipped ``hscc-bootstrap/install_hooks.py`` (via :mod:`hscc_daemon.guard_posture`
    — no logic duplicated here). Default path is the cwd's checkout. Exit code
    is 0 only for ``armed``; ``unarmed``, ``armed-but-absent`` (the fail-open
    line the operator asked to see: config advertises protection, this checkout
    resolves no runnable hook) and ``not-a-repo`` are all non-zero so
    scripts/cron can key off it. ``--json`` carries the posture dict verbatim.

    A plain (non-repo) check keeps the same rc discipline: 0 only when the
    checked stream(s) pass — a FAIL or an exploding probe exits 1
    (AUDIT t_95a306d6 F2).
    """
    from .state import persist_disabled

    argv = ([stream] if stream is not None else []) + [a for a in rest]
    repo, has_repo, json_mode, leftover = _extract_repo_flag(argv)
    if has_repo and repo is None:
        # F1 (AUDIT t_95a306d6): the extractor's own contract — `--repo`
        # with no value is an error the caller surfaces. Never let a
        # mistyped `hscc check --repo` read as the cwd's posture: this
        # command's whole point is the posture of the repo NAMED.
        _refuse_check_argv("check --repo needs a value — usage: "
                           "hscc check --repo <path>")
    if has_repo:
        with persist_disabled():
            return _cmd_check_repo(repo, json_mode, leftover)

    with persist_disabled():
        return _cmd_check_impl(*leftover, json_mode=json_mode)


def _cmd_check_repo(repo, json_mode, leftover):
    """Render the guard posture for one checkout; exits per the state contract.

    Kept inside persist_disabled() by the caller: this path must not touch the
    daemon's stream state any more than the other ad-hoc check paths do.
    """
    from . import guard_posture

    console = _console()
    if leftover:
        # A stream name alongside --repo is ambiguous — refusing beats
        # quietly dropping one of the two intents.
        console.print(f"[error]check --repo does not take a stream "
                      f"(got: {esc(' '.join(leftover))})[/error]")
        sys.exit(2)
    try:
        p = guard_posture.posture(repo)
    except guard_posture.GuardSourceError as exc:
        # Fail closed: a status line that cannot SEE the guard must not
        # advertise that it can. Non-zero, loudly.
        if json_mode:
            print(json.dumps({"state": "error", "detail": str(exc),
                              "repo": repo or os.getcwd()}))
        else:
            # exc text embeds candidate paths (operator-controlled); escape
            # the DATA, keep the [error] style the renderer chose.
            console.print(f"[error]guard posture UNVERIFIED — {esc(exc)}[/error]")
            console.print("[dim]next step: run hscc-bootstrap/bootstrap.sh "
                          "(installs hscc-bootstrap/) so the single-implementation "
                          "posture() is available[/dim]")
        sys.exit(1)

    if json_mode:
        # Machine contract: the dict EXACTLY as posture() produced it —
        # plain print, never Rich (same rule as `hscc verify --json`).
        print(json.dumps(p))
    else:
        role = guard_posture.status_role_for(p.get("state"))
        # The table title is the checkout path — user input. make_table escapes
        # titles; cell VALUES are not escaped by Rich, so every value below is.
        table = make_table(f"address-guard posture — {p.get('toplevel') or repo or os.getcwd()}")
        table.add_column("field", no_wrap=True)
        table.add_column("value")
        table.add_row("state", f"[{role}]{esc(p.get('state'))}[/]")
        table.add_row("core.hooksPath", esc(p.get("core_hooks_path")))
        table.add_row("hook present", "yes" if p.get("hook_present") else "no")
        table.add_row("hook executable", "yes" if p.get("hook_executable") else "no")
        table.add_row("detector present", "yes" if p.get("guard_present") else "no")
        table.add_row("detail", esc(p.get("detail")))
        console.print(table)
        hint = guard_posture.next_step_for(p)
        if hint:
            # Keep the exact "next step: <hint>" substring (automation greps it).
            console.print(f"[dim]next step: {esc(hint)}[/dim]")
    sys.exit(guard_posture.exit_code_for(p))


def _cli_watchdog_with_dgx():
    """CLI-only wrapper: run the DGX check, then the watchdog cycle.

    The live daemon's watchdog reads the DGX verdict the dgx stream published
    (proxy-stall c8-3) instead of running the check itself. `hscc check
    watchdog` runs in its own process with no dgx stream thread, so it would
    otherwise tick with no verdict at all. Running the check here publishes the
    verdict first and keeps the CLI's output exactly what it was — the operator
    asking for a watchdog check still gets a real DGX read behind it.

    Deliberately in cli.py and NOT inside pipeline_watchdog: the daemon must
    never regain a second in-process caller of the most expensive probe in the
    fleet, so the seed belongs on the CLI edge where a run is one-shot and
    cannot pile up. It also inherits the caller's persist_disabled() block, so
    this ad-hoc run still cannot clobber the daemon's state files.

    Skipped when a verdict is already published: `hscc check all` runs the dgx
    entry a moment before this one, so the watchdog entry reuses that sweep
    instead of paying for a second identical one (before this change those two
    entries ran two full sweeps back to back).
    """
    from .health import check_dgx, dgx_verdict
    from .lifecycle import pipeline_watchdog
    if dgx_verdict() is None:
        check_dgx()          # publishes the verdict the cycle is about to read
    return pipeline_watchdog()


def _cmd_check_impl(*streams, json_mode=False):
    """The actual check cycle; runs under persist_disabled().

    F3/F4 (AUDIT t_95a306d6): the non-flag argv reaches this function
    verbatim — zero or one token is a stream name, and anything else is
    refused as a usage error (rc 2) BEFORE any probe runs. An unknown
    stream is never allowed to fall through into the default DGX sweep
    ("the most expensive probe in the fleet"), and a consumed ``--json``
    is honoured on every branch instead of discarded on the human one.
    """
    from .health import check_dgx, check_gateway, check_local, check_heartbeat, check_nas, check_idle_monitor, check_workers, check_engine_wedge
    from .dispatcher_wedge import check_dispatcher_wedge
    from .trigger import trigger_engine
    from .state import read_state

    console = _console()

    check_map = {
        "dgx": check_dgx, "gateway": check_gateway, "local": check_local,
        "heartbeat": check_heartbeat, "nas": check_nas,
        # "watchdog" runs check_dgx FIRST, then the cycle (proxy-stall c8-3).
        # The live daemon's watchdog no longer runs the DGX check itself — it
        # reads the verdict the dgx STREAM published (health.dgx_verdict). A CLI
        # process has no dgx stream thread, so without this seed `hscc check
        # watchdog` would tick with no verdict and take the neutral pass: still
        # honest (and loudly WARNed), but no longer the check the operator asked
        # for. Seeding here reproduces exactly what the cycle did internally,
        # and keeps `check all` CHEAPER than before: the dgx entry above and the
        # watchdog entry used to each run a full sweep — now the watchdog
        # consumes the sweep the dgx entry already ran a moment earlier.
        "watchdog": _cli_watchdog_with_dgx, "triggers": trigger_engine,
        "idle": check_idle_monitor, "workers": check_workers,
        "engine_wedge": check_engine_wedge,
        "dispatcher": check_dispatcher_wedge,
    }

    # Refusals first — nothing runs for argv that never asked for it.
    if len(streams) > 1:
        _refuse_check_argv("check takes at most one stream (got: "
                           + " ".join(streams) + ")")
    stream = streams[0] if streams else None
    if stream is not None and stream != "all" and stream not in check_map:
        _refuse_check_argv("unknown check stream '" + stream + "' — streams: "
                           + " ".join(check_map) + " | all")

    if stream == "all":
        results = {}
        for name, fn in check_map.items():
            if not json_mode:
                console.print(f"Running {name}...")
            try:
                ok = fn()
                results[name] = ok
            except Exception as e:
                # A check's exception text can quote a path, a host, or tool
                # output — DATA, never markup. In --json the machine
                # contract holds: a failed check is RECORDED, not printed
                # (rc 1 is the signal).
                if not json_mode:
                    console.print(f"  Error: {esc(e)}")
                results[name] = False
        if json_mode:
            print(json.dumps(results))
            return 0 if all(results.values()) else 1
        console.print()
        table = make_table("Results")
        table.add_column("Check", justify="left")
        table.add_column("Status", justify="left")
        for name, ok in results.items():
            status = ("[ok]OK[/ok]" if ok
                      else "[error]FAIL[/error]")
            table.add_row(esc(name), status)
        console.print(table)
        # F2 (AUDIT t_95a306d6): a failed table is a failed run — scripts and
        # cron chain `hscc check all && …` and key on the rc.
        return 0 if all(results.values()) else 1

    if stream is not None:  # a name in check_map — anything else refused above
        fn = check_map[stream]
        if not json_mode:
            console.print(f"Running {stream} check...")
        ok = False
        msg = ""
        error = None
        try:
            ok = fn()
            state = read_state(stream)
            msg = (state or {}).get("message", "")
            if not json_mode:
                console.print(f"  Result: {'[ok]OK[/ok]' if ok else '[error]FAIL[/error]'}")
                if msg:
                    # The message is written by the check itself and commonly
                    # quotes command output — escape it.
                    console.print(f"  Detail: {esc(msg)}")
        except Exception as e:
            ok = False
            error = str(e)
            if not json_mode:
                console.print(f"  Error: {esc(e)}")
        if json_mode:
            payload = {"stream": stream, "ok": ok}
            if msg:
                payload["message"] = msg
            if error is not None:
                payload["error"] = error
            print(json.dumps(payload))
        # F2: FAIL/Error must be process-visible, not just printed (same
        # contract as the --repo lane's rc table and `hscc verify`).
        return 0 if ok else 1

    # No stream token at all: the historical default — the DGX check, now
    # reached ONLY because the caller asked for nothing else (F3: an unknown
    # name is refused above, it no longer lands here).
    if not json_mode:
        console.print("Running DGX check...")
    ok = False
    error = None
    try:
        ok = check_dgx()
        if not json_mode:
            console.print(f"  Result: {'[ok]OK[/ok]' if ok else '[error]FAIL[/error]'}")
    except Exception as e:
        ok = False
        error = str(e)
        if not json_mode:
            console.print(f"  Error: {esc(e)}")
    if json_mode:
        payload = {"dgx": ok}
        if error is not None:
            payload["error"] = error
        print(json.dumps(payload))
    return 0 if ok else 1


def cmd_watch(stream=None):
    """Tail check results in real-time.

    This delegates to ``daemon_ops.stream_watcher``, a live infinite-loop
    streaming tail whose output (including its own opening banner at
    daemon_ops.py:85) is background streaming — NOT restyled, per the shared
    design rule. Restyling here would duplicate the banner stream_watcher
    already prints. Left as a thin passthrough.
    """
    from .daemon_ops import stream_watcher
    stream_watcher(stream)


def cmd_triggers():
    """Show trigger engine status."""
    from .trigger import load_triggers, load_cooldowns
    from .state import read_state
    import datetime

    console = _console()

    rules = load_triggers()
    cooldowns = load_cooldowns()
    last_check = read_state("triggers")

    body = (
        f"Rules configured: {len(rules)}\n"
        f"Cooldowns: {len(cooldowns)} active"
    )
    if last_check:
        body += (
            f"\nLast run:   {last_check.get('timestamp', '?')[:19]}\n"
            f"Rules eval: {last_check.get('rules_evaluated', 0)}\n"
            f"Actions:    {last_check.get('actions_fired', 0)}"
        )
    else:
        body += "\nLast run:   no check results yet"

    console.print(make_panel("Trigger Engine Status", esc(body)))
    console.print()

    if rules:
        table = make_table("Configured Rules")
        table.add_column("", justify="left")  # enabled marker
        table.add_column("ID", justify="left")
        table.add_column("Cooldown", justify="right")
        table.add_column("Last fired", justify="left")
        for r in rules:
            # Rule ids + cooldown strings come from triggers.json — edited by
            # hand and by the trigger API, so both are DATA.
            rid = esc(r.get("id", "?"))
            enabled = "[ok]✓[/ok]" if r.get("enabled", True) else "✗"
            cooldown = r.get("cooldown_seconds", 0)
            last = cooldowns.get(r.get("id", "?"), "never")
            if isinstance(last, (int, float)):
                last = datetime.datetime.fromtimestamp(last).isoformat()[:19]
            else:
                last = str(last)[:19]
            table.add_row(enabled, rid, esc(f"{cooldown}s"), esc(last))
        console.print(table)
    else:
        console.print(make_status_panel(
            "No rules configured.", status="warn", title="triggers"
        ))


def cmd_notify(argv):
    """Post, list or acknowledge HSCC feed entries (``hscc notify``).

    The verb is the CLI face of ``/v1/alerts`` (see
    :mod:`hscc_daemon.notify_cli`), not a direct desktop notification: the
    feed is the durable record, and auth/dedupe/rate-limiting live in the one
    place every producer shares. A bare string is treated as the legacy
    one-argument message form; ``list`` and ``ack`` are subcommands.
    """
    from . import notify_cli

    if isinstance(argv, str):
        argv = [argv]
    return notify_cli.main(list(argv or []))


def cmd_heal(node=None, reason="", status_only=False):
    """Inspect or clear the per-node heal circuit breaker (F5).

    The breaker's alert tells the operator to run this after investigating, so
    it must exist — an alert pointing at a command that does not exist is worse
    than no alert. Default (no --status) CLEARS the node's strikes.
    """
    from . import heal_breaker
    console = _console()

    if status_only:
        rows = []
        # One read behind the CLI and the `heal_status` agent tool (t_14b86753):
        # `snapshot()` counts only strikes still inside the window and shares
        # its suspension arithmetic with `suspended()`. Reading `_load()`
        # directly here would print aged-out entries as if they still counted.
        for row in heal_breaker.snapshot()["nodes"]:
            remaining = row["suspended_s"]
            rows.append(
                f"  {row['node']:<16} {row['strikes']} action(s) in window  "
                + (f"SUSPENDED {int(remaining)}s more" if remaining > 0
                   else "healing allowed"))
        console.print(make_status_panel(
            "\n".join(rows) if rows
            else "No heal strikes recorded — all nodes healing normally.",
            status="ok", title="heal breaker"))
        return

    # Second line of defence (B4, card t_aeb982bc) — same shape as the
    # engine-side cmd_stop guard (B6, t_875c5019): the unified CLI intercepts
    # --help before dispatch, but a DIRECT caller (library import) used to be
    # able to land here with "--help" as the node name and CLEAR it (audit
    # EXEC_ECHO: "No strikes recorded for --help"). A help token can never
    # name a node, so it prints usage and touches no state.
    if node in ("-h", "--help"):
        console.print("Usage: hscc heal-clear <node> [reason...]   "
                      "(or: hscc heal-status)")
        return

    if not node:
        console.print("Usage: hscc heal-clear <node> [reason...]   "
                      "(or: hscc heal-status)")
        return
    cleared = heal_breaker.clear(node, reason or "cleared by operator")
    # A clear must un-silence the node too, so a later trip can alert again.
    heal_breaker.reset_alert(node)
    console.print(make_status_panel(
        (f"Cleared heal strikes for {node} — healing resumes now."
         if cleared else
         f"No strikes recorded for {node} (nothing to clear)."),
        status="ok" if cleared else "warn", title="heal breaker"))


def cmd_log():
    """Show daemon log output."""
    from .daemon_ops import get_daemon_log_tail

    console = _console()

    lines = get_daemon_log_tail(50)
    if not lines:
        console.print(
            make_status_panel(
                "No daemon log entries.", status="warn", title="log"
            )
        )
        return
    # Log lines are the daemon's own text — they quote tool output, paths and
    # subprocess errors, i.e. arbitrary brackets. Escape EVERY line before it
    # goes into the panel body (make_panel markup-parses its renderable).
    console.print(make_panel(
        "Daemon Log (last 50 lines)",
        "\n".join(esc(line.rstrip()) for line in lines),
    ))


def cmd_start_daemon():
    """Internal entry point: run the daemon loop directly (used by launchd/systemd).

    This is the supervised daemon entry point. Its only output is the
    daemon's own ``log()`` background-level lines — NOT command output the
    user asked for — so it is intentionally NOT restyled.

    SINGLE-INSTANCE CLAIM (t_52bd498e) FIRST, before ``write_stopped()``: the
    twin incident happened because this path re-labelled supervision as its
    own (write_stopped + save_pid) while a pre-existing loop kept serving —
    the pid file is a label, so overwriting it reaped nothing. A contender
    that finds a LIVE loop holding the claim exits 3 WITHOUT touching the pid
    file (the holder's label and log stay authoritative), and launchd
    KeepAlive (SuccessfulExit=false) retries until the holder releases. The
    refusal is logged loudly on every retry; run_daemon_loop re-asserts the
    same idempotent claim as the unbypassable backstop.
    """
    from .daemon_ops import get_pid, save_pid, write_stopped, run_daemon_loop
    from . import daemon_singleton, log
    from .state import ensure_state_dir

    log("start-daemon invoked (service-supervised mode)")
    ok, why = daemon_singleton.hold_daemon_loop_lock_fail_open()
    if not ok:
        log(f"start-daemon refused: {why}", "ERROR")
        raise SystemExit(3)
    if why:
        log(f"start-daemon single-instance WARN: {why}", "WARN")
    write_stopped()
    ensure_state_dir()
    save_pid()
    try:
        run_daemon_loop()
    except SystemExit:
        # A refusal raised from inside the loop (the backstop claim) or a
        # deliberate loop exit is control flow, not a crash: propagate as-is
        # (do not write_stopped a holder we never became).
        raise
    except Exception as e:
        log(f"start-daemon crashed: {e}", "ERROR")
        write_stopped()
        raise


# Event-driven commands (placeholder)
def cmd_ed_status():
    """Show event-driven mode status.

    Placeholder — event_driven.py is not present, so there is no real command
    surface to render. Left un-styled on purpose (see card decision).
    """
    print("Event-driven mode: not available (event_driven.py not found)")
    print("  Daemon will use polling fallback.")


def cmd_ed_install():
    """Install event-driven launchd jobs.

    Placeholder — event_driven.py is not present. Left un-styled on purpose.
    """
    print("Event-driven mode: not available (event_driven.py not found)")


def cmd_ed_uninstall():
    """Remove event-driven launchd jobs.

    Placeholder — event_driven.py is not present. Left un-styled on purpose.
    """
    print("Event-driven mode: not available (event_driven.py not found)")
