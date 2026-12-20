"""Gateway leak guard — sample the gateway's thread/footprint growth, restart it (drained) when a leak threshold is breached.

WHY THIS STREAM EXISTS
----------------------
The Hermes gateway leaks threads and SQLite handles per served profile
(known upstream defect, open across v1.0.4–v1.0.8). Measured on the
gateway host after ~3 days uptime: 34 GB footprint, 4489 threads, 3217
fds, nearly all swap consumed. A manual ``launchctl kickstart -k`` is the
operator's fix (post-restart: 850 MB, 40 threads) but nobody was watching
the growth curve, so the host reached swap exhaustion unannounced. This
stream closes the loop: sample every tick, and when the process has
clearly leaked, restart it *drained* — no new dispatch, running workers
given a bounded grace, kickstart, verify the gateway check is GREEN,
re-enable dispatch — then report (status row + event log).

It is a GUARD, not a fix: the leak is upstream. Deliberate design lines
shared with ``dispatcher_wedge`` / ``proxy_stall``:

  * Every sample path is an injectable seam; the defaults read the host
    (launchctl/ps/footprint/sysctl on macOS, /proc + systemctl on
    Linux). ``suite_fence.under_pytest()`` refuses the real kickstart
    seam, so a suite can NEVER restart a live gateway.
  * The gateway PID and the post-restart liveness verdict both come from
    the SINGLE gateway-liveness implementation (gateway_probe loader) —
    no second probe is introduced here.
  * Restart is RATE-LIMITED (default one per 6 h), persisted in the
    daemon's own state dir OUTSIDE ``state/`` (this is a record, not a
    periodic stream — see the hscc-new-state-file rule).
  * HARD CEILING: when free swap falls below the floor the drain wait is
    skipped — a host about to lose swap cannot afford to wait for
    workers — but the rate limit still applies (a crash-loop guard that
    kickstarts forever just thrashes the gateway faster).

Stream contract (verify-compatible): stamps
``~/.hscc/state/gateway_leak.json`` with ``ok`` + timestamp on EVERY
path (disabled, sampling-unavailable, healthy, breach outcomes), so a
quiet stream is a live stream and verify's per-stream rule keys off
``PERIODIC_INTERVALS["gateway_leak"]`` like any other stream.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from .daemon_ops import log
from .state import now_iso

#: Stream name — the state file under ``~/.hscc/state/`` and the
#: ``PERIODIC_INTERVALS`` key are BOTH this string (verify keys the
#: staleness math off the state-file name).
STREAM = "gateway_leak"

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
#
# Operator knobs live in ``~/.hscc/gateway-leak.json`` — the same
# one-JSON-file-per-feature convention as orch-waker.json /
# main-wakeups.json. Absent/corrupt file => defaults (fail-open to the
# guard ENABLED: a broken config must not silently disable leak
# protection — the opposite of autodown, whose default is OFF because
# its actions are destructive to fleet capacity; a kickstart of a
# 34 GB gateway is not).
CONFIG_DEFAULTS = {
    "enabled": True,
    # Threads / footprint: measured breach thresholds. Defaults sit far
    # above the healthy post-restart baseline (tens of threads, <1 GB)
    # and below the measured leaked state (4489 threads / 34 GB), so a
    # breach means "clearly leaked", never "one extra thread".
    "threads_threshold": 1500,        # absolute thread count
    "footprint_gb_threshold": 8.0,    # process footprint, GiB
    # Drain: bounded grace for RUNNING workers before the kickstart.
    "drain_timeout_s": 600.0,
    "drain_poll_s": 10.0,
    # Rate limit: never more than one leak restart per window (6 h).
    "rate_limit_s": 21600.0,
    # Hard ceiling: free swap below this => skip the drain, restart now
    # (still rate-limited).
    "swap_free_floor_mb": 500.0,
    # How long to wait for the gateway liveness check to go GREEN
    # after kickstart before declaring the restart failed.
    "restart_verify_timeout_s": 60.0,
}

#: Floors: a zero/negative threshold would make every tick a breach; a
#: zero drain timeout silently un-does the drain design; a sub-minute
#: rate limit re-opens the restart-loop failure class dispatcher_wedge
#: already paid for once.
_KNOB_FLOOR = {
    "threads_threshold": 100,
    "footprint_gb_threshold": 1.0,
    "drain_timeout_s": 0.0,
    "drain_poll_s": 1.0,
    "rate_limit_s": 60.0,
    "swap_free_floor_mb": 0.0,
    "restart_verify_timeout_s": 5.0,
}


def _hscc_file(name):
    """``~/.hscc/<name>``, resolved at CALL time (expanduser seal covers it)."""
    return os.path.join(os.path.expanduser("~/.hscc"), name)


def config_path(path=None):
    """The guard's config file. Injectable like every other config_path."""
    return path or _hscc_file("gateway-leak.json")


def state_path(path=None):
    """Persisted rate-limit record (NOT under state/ — a record, not a stream)."""
    return path or _hscc_file("gateway-leak-state.json")


def _coerce_knob(key, value):
    """A sane numeric for ``key`` or the default. Bools/NaN/inf rejected."""
    default = CONFIG_DEFAULTS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    if value < _KNOB_FLOOR[key]:
        return default
    return value


def load_config(path=None):
    """The guard's config merged over defaults — always COMPLETE, never raises.

    Absent file, unreadable file, invalid JSON, non-object document: all
    resolve to the defaults (guard ON, spec thresholds). Only keys in
    ``CONFIG_DEFAULTS`` are returned, so a stray hand-edit cannot reach
    the tick.
    """
    cfg = dict(CONFIG_DEFAULTS)
    file = config_path(path)
    try:
        with open(file) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        log(f"gateway-leak: config {file} unreadable ({e}) — using defaults",
            "WARN")
        return cfg
    if not isinstance(doc, dict):
        log(f"gateway-leak: config {file} is not an object — using defaults",
            "WARN")
        return cfg
    cfg["enabled"] = bool(doc.get("enabled", CONFIG_DEFAULTS["enabled"]))
    for key in CONFIG_DEFAULTS:
        if key == "enabled":
            continue
        cfg[key] = _coerce_knob(key, doc.get(key, CONFIG_DEFAULTS[key]))
    return cfg


# --------------------------------------------------------------------------
# Persisted record (rate-limit timestamps) — atomic write, outside state/
# --------------------------------------------------------------------------

def _load_record(path=None):
    try:
        with open(state_path(path)) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {}


def _save_record(record, path=None):
    """Persist the record. RAISES on failure — the whole job of this file
    is a promise to the operator (at most one restart per window), and a
    silently-lost write is a promise broken. Callers treat the raise as
    "the restart did not happen" and must not kickstart after one."""
    import tempfile
    final = state_path(path)
    os.makedirs(os.path.dirname(final) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(final), prefix=".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(record, f, indent=2, sort_keys=True, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
    except Exception:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


# --------------------------------------------------------------------------
# Sampling — platform paths, every read behind an injectable seam
# --------------------------------------------------------------------------

def _probe_argv(argv, timeout=10):
    """Run a read-only probe argv. Returns stdout, or None (= UNKNOWN).

    None is the ONLY failure answer — never "" is coerced into a verdict.
    """
    try:
        proc = subprocess.run([str(a) for a in argv], capture_output=True,
                              text=True, timeout=timeout)
    except Exception:  # noqa: BLE001 - a probe that cannot run is UNKNOWN
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    return proc.stdout or ""


_SIZE_SUFFIX = {"K": 1024.0, "M": 1024.0 ** 2, "G": 1024.0 ** 3,
                "T": 1024.0 ** 4, "B": 1.0}


def _parse_size(token):
    """'25.10M' / '8.0G' / '610K' / '1234B' -> float bytes, or None.

    The suffix is REQUIRED (bare "4096" -> None): every kB-based source
    (/proc/meminfo, /proc/status) multiplies its OWN extracted digits,
    and a unit-less bare number would silently land a kB figure in a
    bytes field — the 1024x understatement would suppress a real breach.
    """
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([KMGTB])", token or "",
                     re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1)) * _SIZE_SUFFIX[m.group(2).upper()]
    except ValueError:  # pragma: no cover - regex already bounds this
        return None


def _parse_swapusage_mac(text):
    """``sysctl -n vm.swapusage`` -> free-swap bytes, or None.

    Measured shape (one line):
      total = 25.60M  used = 25.10M  free = 500.00K
    A missing/garbage ``free`` field is None (UNKNOWN), never 0 — 0 free
    swap would trigger the hard ceiling on a parse failure, i.e. an
    unparseable answer would force-drain a healthy host. The unit suffix
    is REQUIRED for the same reason (see :func:`_parse_size`).
    """
    if not text:
        return None
    m = re.search(r"free\s*=\s*([0-9.]+[KMGTB])", text, re.IGNORECASE)
    return _parse_size(m.group(1)) if m else None


def _parse_meminfo_swapfree(text):
    """``/proc/meminfo`` -> SwapFree bytes, or None."""
    if not text:
        return None
    m = re.search(r"^SwapFree:\s+([0-9]+)\s*kB", text, re.MULTILINE)
    return int(m.group(1)) * 1024.0 if m else None


def _parse_linux_status(text):
    """``/proc/<pid>/status`` -> (threads, rss_bytes), each None when absent."""
    threads = rss = None
    m = re.search(r"^Threads:\s+(\d+)", text or "", re.MULTILINE)
    if m:
        threads = int(m.group(1))
    m = re.search(r"^VmRSS:\s+(\d+)\s*kB", text or "", re.MULTILINE)
    if m:
        rss = int(m.group(1)) * 1024.0
    return threads, rss


def _parse_footprint_cli(text):
    """``footprint -p <pid>`` output -> footprint bytes, or None.

    Tolerant by design: the SUMMARY line is anchored at column 0 (the
    table's region rows are indented and named, e.g. "    IOSurface:  ..."),
    and its size is the line's LAST token. A shape change returns None
    (= UNKNOWN, stream reports degradation) rather than a wrong number —
    a wrong 0 would suppress a real breach forever, a wrong big number
    would kickstart a healthy gateway on every tick.
    """
    if not text:
        return None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if line != stripped:          # indented = a table row, not the summary
            continue
        low = stripped.lower()
        if low.startswith("footprint:") or low.startswith("total"):
            tokens = stripped.replace(":", " ").split()
            for tok in reversed(tokens):
                size = _parse_size(tok)
                if size is not None and size > 0:
                    return size
    return None


def _proc_status(pid):
    try:
        with open(f"/proc/{int(pid)}/status") as f:
            return f.read()
    except (OSError, ValueError):
        return None


def _default_pid():
    """Gateway pid via the SINGLE gateway-liveness implementation, or None.

    macOS: the launchd job answers with a pid. Linux: the systemd unit
    answers loaded-only, so the argv scan of the same module supplies the
    pid. No new probe: both transports are gateway_liveness'.
    """
    try:
        from . import gateway_probe
        mod = gateway_probe.load_gateway_liveness()
        st = mod.gateway_states()
        return st.pid or st.argv_pid
    except Exception:  # noqa: BLE001 - no liveness source = UNKNOWN
        return None


def _default_threads(pid):
    """Thread count of ``pid``: macOS ``ps -M`` (one line per thread);
    Linux ``/proc/<pid>/status`` Threads field."""
    if pid is None:
        return None
    if sys.platform == "darwin":
        out = _probe_argv(["ps", "-M", "-p", str(int(pid))])
        if out is None:
            return None
        lines = [ln for ln in out.splitlines() if ln.strip()]
        # First line is the header (USER ...) when ps kept it; a thread
        # row never starts with the header words. Conservative: subtract
        # 1 when the first line looks like a header.
        if lines and lines[0].lstrip().upper().startswith(("USER", "PID")):
            lines = lines[1:]
        return len(lines) or None
    m = re.search(r"^Threads:\s+(\d+)", _proc_status(pid) or "",
                  re.MULTILINE)
    return int(m.group(1)) if m else None


def _default_footprint_gb(pid):
    """Footprint of ``pid`` in GiB: macOS ``footprint -p``; Linux VmRSS."""
    if pid is None:
        return None
    if sys.platform == "darwin":
        raw = _parse_footprint_cli(_probe_argv(
            ["footprint", "-p", str(int(pid))], timeout=20))
        return raw / 1024.0 ** 3 if raw is not None else None
    threads, rss = _parse_linux_status(_proc_status(pid))
    return rss / 1024.0 ** 3 if rss is not None else None


def _default_swap_free_mb():
    """Free swap in MB: macOS ``sysctl vm.swapusage``; Linux /proc/meminfo."""
    if sys.platform == "darwin":
        free = _parse_swapusage_mac(_probe_argv(["sysctl", "-n",
                                                 "vm.swapusage"]))
    else:
        free = None
        try:
            with open("/proc/meminfo") as f:
                free = _parse_meminfo_swapfree(f.read())
        except OSError:
            pass
    return free / 1024.0 ** 2 if free is not None else None


# --------------------------------------------------------------------------
# Liveness (reuse of the gateway health check) + kickstart (approved path)
# --------------------------------------------------------------------------

def _gateway_is_green():
    """Existing gateway health check, three-valued: True/False/None.

    ``job_is_alive`` is the daemon stream's own contract (UNKNOWN is a
    legal third answer) — the guard only accepts True as GREEN.
    """
    try:
        from . import gateway_probe
        mod = gateway_probe.load_gateway_liveness()
        alive, _detail = mod.job_is_alive()
        return alive
    except Exception:  # noqa: BLE001 - cannot ask = UNKNOWN
        return None


#: Banned substrings for a refusal message — mirrors the lesson from
#: t_e1c7c925: a restart-failure text containing "could not find"/
#: "not found" gets folded into "already fine" by callers, so a refusal
#: must never carry those phrases.
def _default_kickstart():
    """The operator-approved restart: ``launchctl kickstart -k gui/<uid>/
    <gateway>`` on macOS, ``systemctl --user restart <unit>`` on Linux.

    Never executed under pytest — ``suite_fence.under_pytest()`` refuses
    BEFORE the fork, returning the function's own failure channel (never
    a raise), so a forgotten seam reports a failed restart instead of
    bouncing a live gateway.
    """
    from . import suite_fence
    if suite_fence.under_pytest():
        return {"success": False,
                "error": "refused: suite must inject a restart_fn seam "
                         "(real kickstart is fenced)"}
    if sys.platform != "darwin":
        try:
            from . import gateway_probe
            mod = gateway_probe.load_gateway_liveness()
            unit = getattr(mod, "_GATEWAY_SYSTEMD_UNIT", "ai.hermes.gateway")
        except Exception:  # noqa: BLE001
            unit = "ai.hermes.gateway"
        return _run_argv(["systemctl", "--user", "restart", unit])
    # macOS: the exact operator-approved path.
    try:
        from .dispatcher_wedge import _default_restart_cmd
        cmd = _default_restart_cmd()
    except Exception:  # noqa: BLE001
        cmd = ["launchctl", "kickstart", "-k",
               f"gui/{os.getuid()}/ai.hermes.gateway"]
    return _run_argv(cmd)


def _run_argv(argv, timeout=30):
    """Bounded subprocess for the mutation path. Never raises."""
    try:
        proc = subprocess.run([str(a) for a in argv], capture_output=True,
                              text=True, timeout=timeout)
        ok = proc.returncode == 0
        return {"success": ok, "cmd": [str(a) for a in argv],
                "output": ((proc.stdout or "") + (proc.stderr or ""))[:400]}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "cmd": [str(a) for a in argv],
                "error": str(e)[:400]}


# --------------------------------------------------------------------------
# Dispatch gate (drain) — hold READY cards, never touch RUNNING ones
# --------------------------------------------------------------------------

def _enum_boards_ok():
    """``(ok, [board names])`` — ``ok=False`` means enumeration FAILED (UNKNOWN).

    Same empty-vs-error discipline as ``kanban_pause.list_cards_ok``
    (t_e97a0f2e): an operator with genuinely no boards is ``True, []`` —
    0 running cards is then a CONCLUDED answer — while a board store that
    cannot be opened must poison a running-count to UNKNOWN, not quietly
    read as "no boards, no workers, drain complete".
    """
    try:
        from .autodown import _enum_board_names, _load_kanban_db_or_default
        return True, list(_enum_board_names(_load_kanban_db_or_default()))
    except Exception:  # noqa: BLE001
        return False, []


def _enum_boards():
    """Board names through autodown's ONE enumeration (same boards every
    kanban surface fights over). [] when nothing resolves — callers that
    must not read a failed enumeration as "no boards" want
    :func:`_enum_boards_ok` instead."""
    _ok, boards = _enum_boards_ok()
    return boards


def _hold_board(board, reason, run_hermes):
    """Block READY cards on one board, RETURN the held ids.

    Deliberately NOT ``kanban_pause.pause``: pause RECLAIMS running
    cards (stops the workers) — a drain must leave running workers
    alone and only stop NEW dispatch. The board-pin refusal of the
    pause module applies to these writes, so a refusal holds nothing
    back (fail-open per board: the gateway restart still proceeds for
    the boards we could hold). A failed READ is the same fail-open
    shape, now NAMED (``list_cards_ok``): nothing can be held on a
    board we cannot inventory.
    """
    from . import kanban_pause
    held = []
    ok, cards = kanban_pause.list_cards_ok(board, run=run_hermes)
    if not ok:
        log(f"gateway-leak: board '{board}' could not be inventoried — "
            "no cards held on it", "WARN")
        return held
    for card in cards:
        if card.get("status") != "ready":
            continue
        why = kanban_pause.write_refusal(board)
        if why:
            log(f"gateway-leak: cannot write board '{board}' ({why}) — "
                "no cards held on it", "WARN")
            return held
        r = run_hermes(["--board", board, "block", "--kind", "dependency",
                        card["id"], reason])
        if getattr(r, "returncode", 1) == 0:
            held.append(card["id"])
    return held


def _default_hold_dispatch(reason):
    """Engage the dispatch gate: {board: [held ids]} across every board."""
    from . import kanban_pause
    held = {}
    for board in _enum_boards():
        ids = _hold_board(board, reason, kanban_pause._run_hermes)
        if ids:
            held[board] = ids
    return held


def _default_release_dispatch(held):
    """Release the gate: unblock exactly the ids we blocked."""
    from . import kanban_pause
    failed = []
    for board, ids in (held or {}).items():
        why = kanban_pause.write_refusal(board)
        if why:
            failed.extend(f"{board}/{cid}" for cid in ids)
            continue
        for cid in ids:
            r = kanban_pause._run_hermes(["--board", board, "unblock", cid])
            if getattr(r, "returncode", 1) != 0:
                failed.append(f"{board}/{cid}")
    return failed


def _default_running_workers():
    """Total RUNNING cards across all boards (drain progress signal).
    None = UNKNOWN (we cannot see); 0 = drained (every board ANSWERED).

    The empty-vs-error split lives at the SOURCE (t_e97a0f2e, PR 1033
    review): the old ``if not cards: return None`` read every EMPTY board
    as UNKNOWN, so any drain against an empty board burned the full
    ``drain_timeout_s`` for nothing. Now an empty board is 0 running — a
    concluded answer — and only a READ ERROR (``ok=False``, or a failing
    enumeration) poisons the total to UNKNOWN. The reverse shortcut is
    equally forbidden: a failed scan may never read as "drained", which
    would kickstart over live workers.
    """
    from . import kanban_pause
    ok, boards = _enum_boards_ok()
    if not ok:
        return None
    total = 0
    for board in boards:
        board_ok, cards = kanban_pause.list_cards_ok(
            board, run=kanban_pause._run_hermes)
        if not board_ok:
            return None
        total += sum(1 for c in cards if c.get("status") == "running")
    return total


# --------------------------------------------------------------------------
# Verdict (pure) — one decision table, unit-testable without fakes
# --------------------------------------------------------------------------

def evaluate_sample(threads, footprint_gb, swap_free_mb, cfg):
    """Decide from one sample. Pure; any None reading is UNKNOWN, not 0.

    Returns {sampling_ok, breach, ceiling, reasons[]} where:
      breach  = a configured threshold is exceeded (drained restart),
      ceiling = swap_free under the floor (restart WITHOUT drain),
      sampling_ok = at least one of threads/footprint was readable —
        with NOTHING readable the tick reports degradation and acts on
        nothing.
    """
    reasons = []
    breach = False
    if threads is not None and threads > cfg["threads_threshold"]:
        breach = True
        reasons.append(f"threads {threads} > {cfg['threads_threshold']}")
    if footprint_gb is not None and footprint_gb > cfg["footprint_gb_threshold"]:
        breach = True
        reasons.append(f"footprint {footprint_gb:.1f} GB > "
                       f"{cfg['footprint_gb_threshold']} GB")
    ceiling = (swap_free_mb is not None
               and swap_free_mb < cfg["swap_free_floor_mb"])
    return {
        "sampling_ok": threads is not None or footprint_gb is not None,
        "breach": breach,
        "ceiling": ceiling,
        "reasons": reasons,
    }


# --------------------------------------------------------------------------
# Restart sequence (mutation path) — every side effect behind a seam
# --------------------------------------------------------------------------

def run_restart(cfg, record, reason, *, now, ceiling,
                hold_fn=None, running_fn=None, release_fn=None,
                kickstart_fn=None, gateway_ok_fn=None, sleep_fn=None,
                emit_fn=None, save_fn=None, record_path=None):
    """One rate-limited, drained gateway restart. Never raises.

    Order is the SPEC order, and the seams make each step observable:
      0. rate-limit gate on ``record["last_restart_at"]``;
      1. persist the timestamp BEFORE acting — a crash mid-restart must
         still count against the window (the loop-forever class is the
         one both this guard and dispatcher_wedge exist to prevent);
      2. engage the dispatch gate (hold READY cards — never RUNNING);
      3. drain: wait for RUNNING -> 0, bounded by ``drain_timeout_s``.
         A hard ceiling SKIPS this step;
      4. kickstart via the operator-approved path (fenced under pytest);
      5. verify the EXISTING gateway health check is GREEN (bounded poll
         of the same probe the daemon's gateway stream uses);
      6. release the gate (unblock exactly what we held);
      7. emit the event-log row; persist history.
    """
    hold_fn = hold_fn or _default_hold_dispatch
    running_fn = running_fn or _default_running_workers
    release_fn = release_fn or _default_release_dispatch
    kickstart_fn = kickstart_fn or _default_kickstart
    gateway_ok_fn = gateway_ok_fn or _gateway_is_green
    sleep_fn = sleep_fn or time.sleep
    save_fn = save_fn or _save_record
    if emit_fn is None:
        from .desktop import emit_event
        emit_fn = emit_event

    last = record.get("last_restart_at") or 0.0
    try:
        since = now - float(last) if last else None
    except (TypeError, ValueError):
        since = None  # garbage timestamp: treat as "never", fail open to acting
    if since is not None and since < cfg["rate_limit_s"]:
        wait = cfg["rate_limit_s"] - since
        return {"action": "rate-limited", "seconds_until_next": round(wait, 1)}

    hold_reason = (f"DRAIN gateway-leak restart ({reason}) — do not "
                   "dispatch; resumes automatically")
    held = {}
    drain = "skipped-ceiling" if ceiling else "ok"
    try:
        # 1. claim the window first (promise-before-action, see docstring).
        # An un-writable promise means we must NOT act: a restart nobody can
        # rate-limit next time is exactly the loop class this guard exists
        # to prevent, so a failed save aborts the sequence, no kickstart.
        record = dict(record)
        record["last_restart_at"] = now
        record["last_restart_reason"] = reason
        try:
            save_fn(record, record_path)
        except OSError as e:
            log(f"gateway-leak: cannot persist the restart record ({e}) — "
                "NOT restarting (an un-ratelimited restart is the loop class)",
                "ERROR")
            return {"action": "restart-failed",
                    "error": f"record save failed: {e}"}

        # 2. engage the gate. NOTE the ceiling path engages the gate too:
        # it only skips WAITING for running work — a kickstart with ready
        # cards mid-dispatch just recreates the leak we are draining.
        try:
            held = hold_fn(hold_reason) or {}
        except Exception as e:  # noqa: BLE001 - gate failure must not stop
            log(f"gateway-leak: dispatch hold failed ({e}) — proceeding "
                "without the gate", "WARN")
            held = {}

        # 3. drain. The loop keeps its own VIRTUAL clock (each sleep_fn
        # call advances the budget by one poll): a real-time race has no
        # place in a bound we must be able to prove hermetically.
        if not ceiling:
            waited = 0.0
            while True:
                n = running_fn()
                if n == 0:
                    break
                if n is None and drain == "ok":
                    drain = "unknown"   # cannot see progress: bounded anyway
                if waited >= cfg["drain_timeout_s"]:
                    if drain == "ok":
                        drain = "timeout"
                    break
                sleep_fn(cfg["drain_poll_s"])
                waited += cfg["drain_poll_s"]

        # 4. kickstart
        outcome = kickstart_fn() or {}
        ok = bool(outcome.get("success"))

        # 5. verify GREEN through the existing check
        confirmed = None
        if ok:
            confirmed = _await_green(gateway_ok_fn, sleep_fn,
                                     cfg["restart_verify_timeout_s"])
    finally:
        # 6. the gate is ALWAYS released — a restart that died with the
        # gate engaged would freeze dispatch until a human noticed.
        try:
            release_failed = release_fn(held) or []
        except Exception as e:  # noqa: BLE001
            release_failed = [f"release-error: {e}"]
        if release_failed:
            log(f"gateway-leak: cards NOT released ({', '.join(release_failed[:8])}) "
                "— unblock them manually", "ERROR")

    restarted = ok and confirmed is not False
    record["history"] = (record.get("history") or [])[-19:] + [{
        "at": now_iso(), "reason": reason, "success": bool(ok),
        "confirmed_green": confirmed, "drain": drain, "ceiling": bool(ceiling),
    }]
    try:
        save_fn(record, record_path)
    except OSError as e:  # already restarted — losing history is logged only
        log(f"gateway-leak: history save failed ({e})", "WARN")

    try:
        emit_fn("gateway_leak_restart", {
            "reason": reason, "success": bool(ok),
            "confirmed_green": confirmed, "drain": drain,
            "ceiling": bool(ceiling), "held_boards": sorted(held),
            "kickstart": {k: outcome.get(k) for k in ("cmd", "error", "output")
                          if outcome.get(k)},
        }, severity="warn")
    except Exception:  # noqa: BLE001 - event log is best-effort
        pass

    action = ("confirmed-restart" if ok and confirmed is True
              else "unconfirmed-restart" if ok else "restart-failed")
    log(f"gateway-leak: {action} ({reason}, drain={drain}, "
        f"ceiling={bool(ceiling)}, confirmed_green={confirmed})")
    return {"action": action, "drain": drain, "held": held,
            "kickstart": outcome, "confirmed_green": confirmed}


def _await_green(gateway_ok_fn, sleep_fn, timeout_s):
    """Poll the EXISTING gateway check until True. True / False / None.

    None = the check never answered (UNKNOWN); a False at deadline is a
    confirmed NOT-green restart. VIRTUAL clock (each sleep_fn call
    advances the budget): the bound is exact under a fake sleep and
    honest in production, and the daemon thread can never wedge inside
    a restart — same rule every other recovery path in this package has.
    """
    waited = 0.0
    poll_s = 1.0
    last = None
    while True:
        last = gateway_ok_fn()
        if last is True:
            return True
        if waited >= timeout_s:
            return last
        sleep_fn(poll_s)
        waited += poll_s


# --------------------------------------------------------------------------
# The tick
# --------------------------------------------------------------------------

def check_gateway_leak(pid_fn=None, threads_fn=None, footprint_fn=None,
                       swap_free_fn=None, config_fn=None, executor_fn=None,
                       write_state_fn=None, load_record_fn=None,
                       emit_fn=None, now=None):
    """One guard tick (the ``gateway_leak`` CHECK STREAM). Never raises.

    Sample -> evaluate -> (on breach/ceiling) run the restart sequence
    through the rate limiter -> stamp the stream -> report.

    Fail-open policy (proxy_stall precedent): a sampling read that
    CANNOT run is UNKNOWN and acts on nothing; a breach whose action was
    rate-limited or failed leaves the stream RED, so `hscc verify` and
    the status row keep saying "still leaking" until a tick measures a
    healthy process again.
    """
    try:
        return _tick(pid_fn, threads_fn, footprint_fn, swap_free_fn,
                     config_fn, executor_fn, write_state_fn, load_record_fn,
                     emit_fn, now)
    except Exception as exc:  # pragma: no cover - stream must never die
        log(f"gateway-leak: unexpected {type(exc).__name__}: {exc} — "
            "fail open (no restart)", "ERROR")
        return True


def _tick(pid_fn, threads_fn, footprint_fn, swap_free_fn, config_fn,
          executor_fn, write_state_fn, load_record_fn, emit_fn, now):
    from .state import write_state, read_state
    if write_state_fn is None:
        write_state_fn = write_state
    if load_record_fn is None:
        load_record_fn = _load_record
    if config_fn is None:
        config_fn = load_config
    if pid_fn is None:
        pid_fn = _default_pid
    if threads_fn is None:
        threads_fn = _default_threads
    if footprint_fn is None:
        footprint_fn = _default_footprint_gb
    if swap_free_fn is None:
        swap_free_fn = _default_swap_free_mb
    if executor_fn is None:
        executor_fn = run_restart
    if now is None:
        now = time.time()

    cfg = config_fn()
    stamp = {"ok": True, "status": "ok", "thresholds": {
        "threads": cfg["threads_threshold"],
        "footprint_gb": cfg["footprint_gb_threshold"],
        "swap_free_floor_mb": cfg["swap_free_floor_mb"]}}

    if not cfg["enabled"]:
        stamp["status"] = "disabled"
        write_state_fn(STREAM, stamp)
        return True

    pid = pid_fn()
    threads = threads_fn(pid) if pid is not None else None
    footprint_gb = footprint_fn(pid) if pid is not None else None
    swap_free_mb = swap_free_fn()

    stamp.update({
        "pid": pid, "threads": threads,
        "footprint_gb": (round(footprint_gb, 2)
                         if footprint_gb is not None else None),
        "swap_free_mb": (round(swap_free_mb, 1)
                         if swap_free_mb is not None else None),
    })

    ev = evaluate_sample(threads, footprint_gb, swap_free_mb, cfg)
    if not ev["sampling_ok"]:
        # A pid we cannot sample, or a gateway whose every metric read
        # failed: degradation, named, fail-open. NEVER a restart on an
        # UNKNOWN.
        stamp["ok"] = True
        stamp["status"] = "sampling-unavailable"
        stamp["degradation"] = ("gateway pid unavailable" if pid is None
                                else "no metric readable for the gateway pid")
        write_state_fn(STREAM, stamp)
        return True

    if not (ev["breach"] or ev["ceiling"]):
        write_state_fn(STREAM, stamp)
        return True

    reason = "; ".join(ev["reasons"]) or (
        f"swap free {stamp['swap_free_mb']} MB < {cfg['swap_free_floor_mb']} MB")
    record = load_record_fn()

    # First breach of an episode gets an event row even if the rate
    # limiter keeps us from acting (the operator learns about the leak,
    # not just about restarts).
    if not record.get("breach_reported_at") or (
            now - (record.get("breach_reported_at") or 0) >= cfg["rate_limit_s"]):
        emit = emit_fn
        try:
            if emit is None:
                from .desktop import emit_event
                emit = emit_event
            emit("gateway_leak_breach", {
                "reason": reason, "pid": pid, "threads": threads,
                "footprint_gb": footprint_gb, "swap_free_mb": swap_free_mb,
                "ceiling": ev["ceiling"],
            }, severity="warn")
            record["breach_reported_at"] = now
            try:
                _save_record_throttled(record)
            except OSError:
                pass
        except Exception:  # noqa: BLE001 - reporting never blocks guarding
            pass

    outcome = executor_fn(cfg, record, reason, now=now, ceiling=ev["ceiling"])
    action = (outcome or {}).get("action", "restart-failed")
    stamp["action"] = action
    stamp["drain"] = (outcome or {}).get("drain")
    if action in ("confirmed-restart", "unconfirmed-restart"):
        stamp["status"] = "restarted"
        stamp["ok"] = True if action == "confirmed-restart" else False
        stamp["unconfirmed"] = action == "unconfirmed-restart"
    elif action == "rate-limited":
        stamp["status"] = "breach-rate-limited"
        stamp["ok"] = False
        stamp["wait_s"] = outcome.get("seconds_until_next")
    else:
        stamp["status"] = "restart-failed"
        stamp["ok"] = False
    write_state_fn(STREAM, stamp)
    return stamp["ok"]


def _save_record_throttled(record):
    """Save the record (raises propagate to the caller's swallow)."""
    _save_record(record)
