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
given a bounded grace, kickstart ONLY once a final running-count reads
0 (a grace TIMEOUT or an UNKNOWN board read REFUSES the kickstart —
the 2026-12-24 11:43 kill proved a timed-out restart is a worker kill),
verify the gateway check is GREEN,
re-enable dispatch — then report (status row + event log). A drain only
STARTS at a quiet moment (at most ``quiet_running_max`` cards running)
or once the footprint is past ``URGENT_HOLD_MULTIPLIER`` x the
threshold; while it runs it HOLDS EVERY card, including those becoming
ready mid-drain (t_f4e7fb4a: holding only the READY-at-start cards
meant a busy cluster never drained, the limit had no effect until swap
was nearly empty, and the emergency path then killed every worker).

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
  * HARD CEILING: when free swap falls below the floor AND the gateway
    is a MATERIAL contributor (footprint >= ``swap_materiality_ratio``
    x ``footprint_gb_threshold``) the drain wait is skipped — a host
    about to lose swap cannot afford to wait for workers — but the rate
    limit still applies (a crash-loop guard that kickstarts forever just
    thrashes the gateway faster). Low swap with a NON-material gateway
    is HOST pressure, not a leak: a NAMED host-pressure WARN is stamped
    and NO restart happens (2.22.1 misfire — macOS never gives swap
    back, so bouncing a healthy small gateway fixed nothing and the
    ceiling would re-fire every rate window).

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
# main-wakeups.json. The COMMAND is the operator surface for that file:
# ``hscc gateway-leak status`` shows every limit with its value and
# source, ``hscc gateway-leak set <key> <value>`` / ``unset <key>`` write
# it (validated, atomic; no daemon restart — the tick re-reads it).
# Absent/corrupt file => defaults (fail-open to the guard ENABLED: a
# broken config must not silently disable leak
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
    # Planned drain: the bounded budget for ONE drain episode. A drain
    # only ever starts at a quiet moment (quiet_running_max) or past the
    # urgent bar (URGENT_HOLD_MULTIPLIER x footprint threshold), and
    # while it runs EVERY card is held — also the ones that become
    # ready mid-drain (t_f4e7fb4a: the old 600 s drain held only the
    # READY-at-start cards, a busy cluster kept dispatching, and the
    # restart never came). Both a sleep-sum and a real monotonic bound
    # stop the wait, whichever comes first (reviewer 2027-01-01 19:29:
    # 600 counted seconds of sleep carried 29 real minutes over ~30
    # boards per scan).
    "planned_drain_s": 3600.0,
    "drain_poll_s": 10.0,
    # Quiet moment: a breach holds the drain until at most this many
    # cards run. Over it (and under the urgent bar) the cluster keeps
    # working and the row says 'waiting-for-a-quiet-moment'.
    "quiet_running_max": 3,
    # Rate limit: never more than one leak restart per window (6 h).
    "rate_limit_s": 21600.0,
    # Hard ceiling: free swap below this => skip the drain, restart now
    # (still rate-limited).
    "swap_free_floor_mb": 500.0,
    # Materiality gate on that ceiling: the swap floor only indicts the
    # gateway when its footprint is at least this fraction of
    # ``footprint_gb_threshold`` (default 0.5 x 8 GB = a 4 GB bar).
    # Below the bar the low swap is HOST pressure, not a leaked
    # gateway — a named WARN is stamped and no restart is attempted.
    # An UNKNOWN footprint is never material (UNKNOWN acts on nothing).
    "swap_materiality_ratio": 0.5,
    # How long to wait for the gateway liveness check to go GREEN
    # after kickstart before declaring the restart failed.
    "restart_verify_timeout_s": 60.0,
    # A REFUSED kickstart (workers held the floor) retries after this,
    # not after the full rate_limit_s window: a refusal is not a
    # restart, and burning 6 h of blindness on one left the guard
    # silent while the gateway kept growing (t_3b31491c).
    "refused_retry_s": 1800.0,
}

#: Floors: a zero/negative threshold would make every tick a breach; a
#: zero drain timeout silently un-does the drain design; a sub-minute
#: rate limit re-opens the restart-loop failure class dispatcher_wedge
#: already paid for once.
_KNOB_FLOOR = {
    "threads_threshold": 100,
    "footprint_gb_threshold": 1.0,
    # A sub-minute planned drain is an un-drain: the workers on a real
    # board need minutes, and a drain that always times out re-blocks
    # the fleet every refused_retry_s for nothing.
    "planned_drain_s": 60.0,
    "drain_poll_s": 1.0,
    # 0 = only drain when NOTHING runs. Negative would make every tick
    # a quiet moment.
    "quiet_running_max": 0,
    "rate_limit_s": 60.0,
    "swap_free_floor_mb": 0.0,
    # A near-zero ratio would make every readable footprint "material"
    # and re-open the 2.22.1 misfire the gate exists to close.
    "swap_materiality_ratio": 0.05,
    "restart_verify_timeout_s": 5.0,
    # A sub-minute retry cadence on a refusal re-opens the drain-thrash
    # class (every tick would re-hold the ready cards for a fresh grace).
    "refused_retry_s": 300.0,
}

#: A footprint this far past ``footprint_gb_threshold`` is URGENT: the
#: planned drain starts at ANY running count (new cards still hold,
#: workers still finish — never a kill). Below it, the drain waits for a
#: quiet moment (``quiet_running_max``) so a busy cluster keeps working
#: while a merely-leaky gateway is not worth freezing 10 workers for
#: (t_f4e7fb4a, wanted-rule 3).
URGENT_HOLD_MULTIPLIER = 1.5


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
# Config provenance — the reader behind `hscc gateway-leak status`
# --------------------------------------------------------------------------

def load_config_with_sources(path=None):
    """``(cfg, sources)`` — load_config plus WHERE each value came from.

    ``sources[key]`` is one of:
      * ``"default"``      — the file does not carry the key,
      * ``"file"``         — the file value survived coercion as written,
      * ``"file-invalid"`` — the file CARRIES the key but the value is
        wrong (bad type, NaN/inf, or under the floor), so the value in
        force is the DEFAULT. "A bad value silently becomes the
        default" was the operator trap; the CLI refuses such values at
        the door, and status names the ones a hand-edit already left
        behind.
    """
    cfg = load_config(path)
    sources = {key: "default" for key in CONFIG_DEFAULTS}
    file = config_path(path)
    try:
        with open(file) as f:
            doc = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        doc = None
    if isinstance(doc, dict):
        for key in CONFIG_DEFAULTS:
            if key not in doc:
                continue
            value = doc[key]
            if key == "enabled":
                sources[key] = "file"
                continue
            bad = (isinstance(value, bool)
                   or not isinstance(value, (int, float))
                   or value != value
                   or value in (float("inf"), float("-inf"))
                   or value < _KNOB_FLOOR[key])
            sources[key] = "file-invalid" if bad else "file"
    return cfg, sources


# --------------------------------------------------------------------------
# Declared worst-case tick duration (AUDIT gateway-leak F5)
# --------------------------------------------------------------------------
#: The kickstart subprocess call's own ceiling: ``_default_kickstart`` runs
#: through ``_run_argv``, whose default ``timeout=30`` is the most that
#: step can spend. Named here, next to the code that spends it.
_KICKSTART_BUDGET_S = 30.0


def worst_case_tick_s(cfg=None):
    """The config-bounded worst case of one legal tick, in seconds.

    A mutation tick spends, ALL of it before the tail stamp lands
    (``_tick`` -> ``run_restart``): ``planned_drain_s`` waiting for
    RUNNING workers to reach 0, up to ``_KICKSTART_BUDGET_S`` for the
    kickstart subprocess, and ``restart_verify_timeout_s`` polling for
    green (``_await_green``). With CONFIG_DEFAULTS that is
    3600 + 30 + 60 = 3690 s — past verify's flat 600 s floor, which is
    how a guard performing its one designed duty read STALE
    mid-sequence (AUDIT t_f73d5f21 F5). The drain row stays FRESH
    through the wait (t_f4e7fb4a rule 4 rewrites the state file every
    poll), so the widened limit shields a drain in progress, not a
    silent stream.

    What is deliberately NOT declared: the hold/release gate
    bookkeeping — one ``hermes kanban`` CLI call per held card, bounded
    only by the fleet's card count. verify's per-stream jitter margin
    is its allowance; a gate-heavy tick that exceeds this sum PLUS that
    margin reads stale on purpose — a bound that quietly absorbed
    unbounded work would hide the one stall class this guard must keep
    visible. The default config declares the bound: a hand-boosted
    ``planned_drain_s`` is an operator choice whose staleness consequence
    stays visible rather than silently widening a consumer's tolerance.

    Consumers (``daemon_ops.declared_worst_cases`` ->
    ``verify.check_daemon_streams`` / ``report_audit.rows_from_states``)
    read a duration, never a cadence: a cadence says how often a stream
    WAKES; this says how long one legal run may TAKE.
    """
    if cfg is None:
        cfg = CONFIG_DEFAULTS
    return (float(cfg["planned_drain_s"]) + _KICKSTART_BUDGET_S
            + float(cfg["restart_verify_timeout_s"]))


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
                "T": 1024.0 ** 4, "B": 1.0,
                # Measured 2026 macOS shapes: ``footprint -p`` prints
                # ``Footprint: 3933 MB`` — two-letter units, space after
                # the number. The one-letter family stays (both shapes
                # exist across releases; see _parse_size pins).
                "KB": 1024.0, "MB": 1024.0 ** 2, "GB": 1024.0 ** 3,
                "TB": 1024.0 ** 4}


def _parse_size(token):
    """'25.10M' / '8.0G' / '3933 MB' / '610K' / '1234B' -> float bytes, or None.

    The suffix is REQUIRED (bare "4096" -> None): every kB-based source
    (/proc/meminfo, /proc/status) multiplies its OWN extracted digits,
    and a unit-less bare number would silently land a kB figure in a
    bytes field — the 1024x understatement would suppress a real breach.
    """
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([KMGT]?B|[KMGT])",
                     token or "", re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1)) * _SIZE_SUFFIX[m.group(2).upper()]
    except ValueError:  # pragma: no cover - regex already bounds this
        return None


def _parse_swapusage_mac_total(text):
    """``sysctl -n vm.swapusage`` -> TOTAL swap bytes, or None (UNKNOWN).

    The capacity reading is what separates "swap is exhausted" from "this
    host has no swap configured" — see :func:`_default_swap_free_mb`
    (AUDIT F1/F3). Same unit-required law as the free field.
    """
    if not text:
        return None
    m = re.search(r"total\s*=\s*([0-9.]+[KMGTB])", text, re.IGNORECASE)
    return _parse_size(m.group(1)) if m else None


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


def _parse_meminfo_swarptotal(text):
    """``/proc/meminfo`` -> SwapTotal bytes, or None (UNKNOWN).

    A zero-swap host prints ``SwapTotal: 0 kB``; that is CAPACITY, not
    an exhausted pool (AUDIT F1/F3, see :func:`_default_swap_free_mb`).
    """
    if not text:
        return None
    m = re.search(r"^SwapTotal:\s+([0-9]+)\s*kB", text, re.MULTILINE)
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


#: Measured 2026 macOS shape (this host, live dry-run): the summary is a
#: COLUMN-0 header with the label MID-line —
#:   ``python3 [41850]: 64-bit    Footprint: 3933 MB (16384 bytes per page)``
#: The lookbehind keeps ``phys_footprint`` (and any other *_footprint)
#: from anchoring if such a line ever lands unindented.
_FOOTPRINT_ANCHOR = re.compile(
    r"(?<![A-Za-z_])Footprint:\s*([0-9]*\.?[0-9]+\s*[KMGT]?B|[0-9]*\.?[0-9]+\s*[KMGT])",
    re.IGNORECASE)


def _parse_footprint_cli(text):
    """``footprint -p <pid>`` output -> footprint bytes, or None.

    Tolerant by design: the anchor is a NON-INDENTED line carrying
    ``Footprint: <size>`` — the measured header (above) has the label
    mid-line, the older shape anchored it at column 0. The table's
    region rows are indented and named, so the indent rule excludes
    them, and ``TOTAL`` table rows (which lead with the DIRTY column,
    not a labelled size) are never parsed. A shape change returns None
    (= UNKNOWN, stream reports degradation) rather than a wrong number —
    a wrong 0 would suppress a real breach forever, a wrong big number
    would kickstart a healthy gateway on every tick.
    """
    if not text:
        return None
    for line in text.splitlines():
        if line != line.strip():        # indented = a table row, not a header
            continue
        m = _FOOTPRINT_ANCHOR.search(line)
        if m:
            size = _parse_size(m.group(1))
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
    """Free swap in MB: macOS ``sysctl vm.swapusage``; Linux /proc/meminfo.

    A host with NO swap configured is UNKNOWN (None), never 0.0
    (AUDIT t_f73d5f21 F1/F3). "Free swap" describes a pool that exists;
    ``total = 0.00M used = 0.00M free = 0.00M`` and ``SwapTotal: 0 kB /
    SwapFree: 0 kB`` are CAPACITY readings, and reading them as an
    exhausted pool makes the swap arm permanently true — on main that
    kickstarted a healthy gateway WITHOUT the drain every rate window,
    and under the materiality gate it still indicts a 4-8 GB gateway.
    UNKNOWN is this module's own "acts on nothing" answer, so the arms
    simply do not exist on a zero-swap host.
    """
    if sys.platform == "darwin":
        text = _probe_argv(["sysctl", "-n", "vm.swapusage"])
        free = _parse_swapusage_mac(text)
        total = _parse_swapusage_mac_total(text)
    else:
        free = total = None
        try:
            with open("/proc/meminfo") as f:
                text = f.read()
        except OSError:
            text = None
        if text:
            free = _parse_meminfo_swapfree(text)
            total = _parse_meminfo_swarptotal(text)
    if total is not None and total <= 0:
        return None               # no swap configured, not swap exhausted
    return free / 1024.0 ** 2 if free is not None else None


# --------------------------------------------------------------------------
# Uptime — read-only, for `hscc gateway-leak status`
# --------------------------------------------------------------------------

def _parse_etime(text):
    """``ps -o etime=`` -> whole seconds, or None (UNKNOWN).

    Shapes (BSD and GNU agree): ``MM:SS``, ``HH:MM:SS``, ``DD-HH:MM:SS``.
    A bare number or anything unparseable is None — status prints
    "unknown" rather than a guessed uptime.
    """
    if not text:
        return None
    m = re.fullmatch(r"(?:(\d+)-)?(\d+):(\d+)(?::(\d+))?",
                     text.strip())
    if not m:
        return None
    days, a, b, c = m.groups()
    if c is None:                       # MM:SS
        return int(a) * 60 + int(b)
    return (int(days or 0) * 86400 + int(a) * 3600 + int(b) * 60
            + int(c))


def _default_uptime_s(pid):
    """Elapsed time of ``pid`` in seconds, or None (UNKNOWN)."""
    if pid is None:
        return None
    out = _probe_argv(["ps", "-o", "etime=", "-p", str(int(pid))])
    return _parse_etime(out.strip() if out else None)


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

#: Every card this guard blocks carries a reason starting with this
#: prefix, and ONLY cards whose current blocked-reason starts with it are
#: ever released. The prefix is a contract (grep before renaming): the
#: daemon-start recovery and the release paths decide "ours vs
#: third-party" from it.
HOLD_REASON_PREFIX = "DRAIN gateway-leak restart"

#: Key of the crash-durable holds entry inside
#: ``gateway-leak-state.json`` (t_e97a0f2e, PR 1033 review DEFECT 2).
HOLDS_KEY = "holds"


def _holds_doc(reason, plan):
    """The persisted holds entry: WHICH reason was written, WHICH cards
    it was written for, WHEN. Written BEFORE the first block, cleared
    AFTER the release — everything in between is a replayable trail."""
    return {"reason": reason, "armed_at": now_iso(),
            "boards": {b: sorted(ids) for b, ids in plan.items() if ids}}


def _merge_holds_doc(existing, doc):
    """Union a new plan with a KEPT (unreleased) trail — AUDIT F4.

    ``_default_hold_dispatch`` used to overwrite ``record["holds"]``
    outright, which destroyed exactly what the release path promises when
    a release FAILS: "the holds entry is KEPT, so the next daemon start
    retries the same list". Episode 2's plan-persist plus a daemon kill
    before its tail save therefore stranded episode 1's cards forever —
    blocked on a reason that ends "resumes automatically", with no trail
    left to replay (and the replay then CLEARS the entry, because
    nothing it could see had failed).

    An episode may never drop names from a trail it does not own, so the
    boards UNION. Keeping the trail's own ``reason``/``armed_at`` keeps
    its identity (the release path only ever touches cards still carrying
    the DRAIN prefix, and a third-party block is KEPT, so a merged trail
    stays safe to replay).

    Returns None when the existing entry is not ours to merge with — a
    foreign or malformed entry is never rewritten, and an un-persistable
    plan blocks NOTHING (the forever-block class again, see the caller).
    """
    if existing is None:
        return doc
    if not isinstance(existing, dict) or not isinstance(
            existing.get("boards"), dict):
        return None                                # malformed: not ours
    if not str(existing.get("reason") or "").startswith(HOLD_REASON_PREFIX):
        return None                                # foreign: not ours
    merged = dict(doc)
    merged["reason"] = existing.get("reason") or doc["reason"]
    merged["armed_at"] = existing.get("armed_at") or doc["armed_at"]
    boards = {b: sorted(set(ids) | set(doc["boards"].get(b, [])))
              for b, ids in existing["boards"].items()}
    for b, ids in doc["boards"].items():
        boards.setdefault(b, sorted(ids))
    merged["boards"] = {b: ids for b, ids in boards.items() if ids}
    return merged


def _clear_holds(path=None):
    """Drop the holds entry from the record (leave every other key)."""
    record = _load_record(path)
    if HOLDS_KEY not in record:
        return
    record.pop(HOLDS_KEY, None)
    _save_record(record, path)


def _default_hold_dispatch(reason, *, run_hermes=None, record_path=None,
                           load_fn=None, save_fn=None):
    """Engage the dispatch gate: {board: [held ids]}, crash-durably.

    Deliberately NOT ``kanban_pause.pause``: pause RECLAIMS running
    cards (stops the workers) — a drain must leave running workers
    alone and only stop NEW dispatch.

    Order is the point (DEFECT 2): inventory every board, PLAN the
    holds, PERSIST the plan into the state record, and only then write
    the first block. A daemon killed anywhere in between leaves a
    trail naming exactly the cards that may carry our reason, and
    :func:`release_recorded_holds` finishes the job at the next start —
    instead of leaving cards blocked FOREVER on a reason that promises
    "resumes automatically". A plan that cannot be persisted blocks
    NOTHING (an untracked hold is the forever-block class).

    Per-board failure stays fail-open as it has always been here: a
    board we cannot inventory, or cannot write (the pause module's
    board-pin refusal), contributes no holds and a WARN — the restart
    still proceeds for the boards we could hold.
    """
    from . import kanban_pause
    run = run_hermes or kanban_pause._run_hermes
    load_fn = load_fn or _load_record
    save_fn = save_fn or _save_record
    ok, boards = _enum_boards_ok()
    plan = {}
    for board in (boards if ok else []):
        board_ok, cards = kanban_pause.list_cards_ok(board, run=run)
        if not board_ok:
            log(f"gateway-leak: board '{board}' could not be inventoried — "
                "no cards held on it", "WARN")
            continue
        ids = [c["id"] for c in cards if c.get("status") == "ready"]
        if ids:
            plan[board] = ids
    if not plan:
        return {}
    try:
        record = load_fn(record_path)
        merged = _merge_holds_doc(record.get(HOLDS_KEY),
                                 _holds_doc(reason, plan))
        if merged is None:
            log("gateway-leak: an existing holds entry is on record and is "
                "not ours to merge with — NO cards blocked (rewriting a "
                "trail we do not own is the forever-block class)", "ERROR")
            return {}
        record[HOLDS_KEY] = merged
        save_fn(record, record_path)
    except OSError as e:
        log(f"gateway-leak: holds plan not persisted ({e}) — NO cards "
            "blocked (an untracked hold is the forever-block class)",
            "ERROR")
        return {}
    held = {}
    for board, ids in plan.items():
        why = kanban_pause.write_refusal(board)
        if why:
            log(f"gateway-leak: cannot write board '{board}' ({why}) — "
                "no cards held on it", "WARN")
            continue
        got = []
        for cid in ids:
            r = run(["--board", board, "block", "--kind", "dependency",
                     cid, reason])
            if getattr(r, "returncode", 1) == 0:
                got.append(cid)
        if got:
            held[board] = got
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


def _read_block_reason(board, cid, run):
    """The LATEST ``blocked`` event's reason for one card; None = UNKNOWN.

    ``list --json`` rows do not carry block reasons — a task's EVENTS
    do — so the keep-vs-release decision reads ``show --json`` per
    candidate card. Only the latest blocked event counts: a re-block
    supersedes ours, and releasing a card somebody else parked under a
    different reason is the exact harm this read exists to prevent.
    """
    from . import kanban_pause
    argv = ["--board", board, "show", cid, "--json"]
    child_env, blocked = kanban_pause.read_child_env(board, run)
    if blocked:
        return None
    try:
        r = run(argv) if child_env is None else run(argv, env=child_env)
    except Exception:  # noqa: BLE001 - cannot ask = UNKNOWN = untouched
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    try:
        doc = json.loads(r.stdout or "")
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    reason = None
    for ev in doc.get("events") or []:
        if isinstance(ev, dict) and ev.get("kind") == "blocked":
            payload = ev.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = None
            reason = (payload.get("reason")
                      if isinstance(payload, dict) else None)
    return reason if isinstance(reason, str) else None


def release_recorded_holds(path=None, run=None):
    """Replay a drain the last daemon never finished (daemon-start hook).

    Reads the persisted holds entry. For every recorded card: a card
    that is GONE or has MOVED ON is skipped; a card still ``blocked``
    whose current blocked-reason carries OUR prefix (this episode's
    exact string, or an older drain this guard also owns) is unblocked;
    a card blocked by ANYBODY ELSE is KEPT; a card whose reason we
    cannot READ is left alone (UNKNOWN never mutates). The entry is
    cleared only once nothing FAILED — a failure means the next start
    retries the same list.

    Never raises. Returns ``{released, kept, skipped, failed}``.
    """
    from . import kanban_pause
    run = run or kanban_pause._run_hermes
    report = {"released": [], "kept": [], "skipped": [], "failed": []}
    record = _load_record(path)
    doc = record.get(HOLDS_KEY)
    if doc is None:
        return report                                   # the normal boot
    if not isinstance(doc, dict) or not isinstance(doc.get("boards"), dict):
        log("gateway-leak: malformed holds entry — leaving it untouched, "
            "releasing nothing", "WARN")
        report["failed"].append("malformed-entry")
        return report
    reason = str(doc.get("reason") or "")
    if not reason.startswith(HOLD_REASON_PREFIX):
        log("gateway-leak: holds entry names a foreign reason — leaving it "
            "untouched, releasing nothing", "ERROR")
        report["failed"].append("foreign-entry")
        return report
    for board, ids in sorted(doc["boards"].items()):
        why = kanban_pause.write_refusal(board)
        if why:
            report["failed"].extend(f"{board}/{cid}" for cid in ids)
            continue
        ok, cards = kanban_pause.list_cards_ok(board, run=run)
        if not ok:
            # Cannot inventory: every recorded card on this board is
            # undecidable — fail the leg, keep the entry for a retry.
            report["failed"].extend(f"{board}/{cid}" for cid in ids)
            continue
        by_id = {c["id"]: c for c in cards}
        for cid in [str(i) for i in (ids or [])]:
            tag = f"{board}/{cid}"
            row = by_id.get(cid)
            if row is None or row.get("status") != "blocked":
                report["skipped"].append(tag)           # gone / moved on
                continue
            br = _read_block_reason(board, cid, run)
            if br is None:
                report["failed"].append(tag)            # UNKNOWN: untouched
            elif not br.startswith(HOLD_REASON_PREFIX):
                report["kept"].append(tag)              # third-party block
            else:
                r = run(["--board", board, "unblock", cid])
                if getattr(r, "returncode", 1) == 0:
                    report["released"].append(tag)
                else:
                    report["failed"].append(tag)
    if not report["failed"]:
        try:
            _clear_holds(path)
        except OSError as e:
            log(f"gateway-leak: holds entry not cleared after release "
                f"({e}) — the next daemon start replays it (safe: only "
                "cards still carrying the DRAIN reason are ever touched)",
                "WARN")
    if any(report.values()):
        log(f"gateway-leak: hold recovery — released {len(report['released'])}, "
            f"kept {len(report['kept'])}, skipped {len(report['skipped'])}, "
            f"failed {len(report['failed'])}"
            + (f" ({', '.join(report['failed'][:6])})" if report["failed"] else ""))
    return report


def release_holds_on_start_defensive():
    """Daemon-start hook (autodown.resume_from_restart_defensive precedent).

    NO-OP when nothing was recorded — the file read is the only work a
    normal boot pays. Everything else is fully guarded: a broken
    recovery can never keep the daemon from starting.
    """
    try:
        record = _load_record()
        if record.get(HOLDS_KEY) is None:
            return
        release_recorded_holds()
    except Exception as e:  # noqa: BLE001
        log(f"gateway-leak: startup hold-recovery error (daemon starting "
            f"anyway): {e}", "ERROR")


def _enum_boards_ok():
    """``(ok, [board names])`` — ``ok=False`` means enumeration FAILED (UNKNOWN).

    Same empty-vs-error discipline as ``kanban_pause.list_cards_ok``
    (t_e97a0f2e): an operator with genuinely no boards is ``True, []`` —
    0 running cards is then a CONCLUDED answer — while a board store that
    cannot be opened must poison a running-count to UNKNOWN, not quietly
    read as "no boards, no workers, drain complete".

    ``_enum_board_names`` answers the 2-tuple ``(boards, multi)`` and every
    other consumer unpacks it; wrapping the call in ``list()`` yielded the
    two-item poison list ``[<all slugs>, True]``, both entries of which
    fail every per-board read — so the 09:43:31Z drain went UNKNOWN from
    poll #0 and held nothing (t_c5a05226 forensics, fixed t_0eed59af).
    The legacy single-board answer ``[None]`` carries no NAME, so it
    resolves to hermes' own ``DEFAULT_BOARD_NAME`` here — the same slug
    ``autodown.board_db_paths`` and the ``--board`` CLI agree on — rather
    than reaching argv as ``None`` and reading as a permanent read error.
    """
    try:
        from .autodown import (DEFAULT_BOARD_NAME, _enum_board_names,
                               _load_kanban_db_or_default)
        boards, _multi = _enum_board_names(_load_kanban_db_or_default())
        return True, [b if b is not None else DEFAULT_BOARD_NAME
                      for b in boards]
    except Exception:  # noqa: BLE001
        return False, []


def _enum_boards():
    """Board names through autodown's ONE enumeration (same boards every
    kanban surface fights over). [] when nothing resolves — callers that
    must not read a failed enumeration as "no boards" want
    :func:`_enum_boards_ok` instead."""
    _ok, boards = _enum_boards_ok()
    return boards


def _default_running_workers():
    """Total RUNNING cards across all boards (drain progress signal).
    None = UNKNOWN (we cannot see); 0 = drained (every board ANSWERED).

    The empty-vs-error split lives at the SOURCE (t_e97a0f2e, PR 1033
    review): the old ``if not cards: return None`` read every EMPTY board
    as UNKNOWN, so any drain against an empty board burned the full
    ``planned_drain_s`` for nothing. Now an empty board is 0 running — a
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

    Returns {sampling_ok, breach, ceiling, host_pressure, reasons[]} where:
      breach  = a configured threshold is exceeded (drained restart),
      ceiling = swap_free under the floor AND the gateway MATERIAL —
        footprint >= swap_materiality_ratio x footprint_gb_threshold
        (restart WITHOUT drain),
      host_pressure = swap_free under the floor with a NON-material (or
        UNKNOWN — UNKNOWN acts on nothing) footprint. This is a NAMED
        host-level WARN, never a restart: the low swap is not
        attributable to this gateway, and macOS never gives swap back
        after a kickstart, so restarting a small healthy gateway
        restores nothing and would re-fire every rate window
        (2.22.1 live misfire).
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
    swap_low = (swap_free_mb is not None
                and swap_free_mb < cfg["swap_free_floor_mb"])
    materiality_gb = (cfg["swap_materiality_ratio"]
                      * cfg["footprint_gb_threshold"])
    material = (footprint_gb is not None
                and footprint_gb >= materiality_gb)
    ceiling = swap_low and material
    return {
        "sampling_ok": threads is not None or footprint_gb is not None,
        "breach": breach,
        "ceiling": ceiling,
        "host_pressure": swap_low and not material,
        "reasons": reasons,
    }


# --------------------------------------------------------------------------
# Restart sequence (mutation path) — every side effect behind a seam
# --------------------------------------------------------------------------

def run_restart(cfg, record, reason, *, now, ceiling,
                hold_fn=None, running_fn=None, release_fn=None,
                kickstart_fn=None, gateway_ok_fn=None, sleep_fn=None,
                emit_fn=None, save_fn=None, record_path=None,
                mono_fn=None, status_fn=None):
    """One rate-limited, drained gateway restart. Never raises.

    Order is the SPEC order, and the seams make each step observable:
      0. rate-limit gate on ``record["last_restart_at"]``;
      1. persist the timestamp BEFORE acting — a crash mid-restart must
         still count against the window (the loop-forever class is the
         one both this guard and dispatcher_wedge exist to prevent);
      2. engage the dispatch gate (hold READY cards — never RUNNING);
      3. drain: wait for RUNNING -> 0, bounded by ``planned_drain_s``
         on BOTH clocks — the counted sleeps AND a real monotonic
         reading (``mono_fn``), whichever expires first (reviewer
         2027-01-01 19:29: counting only sleeps let a 600 s bound run
         29 real minutes, because one ~30-board scan costs more than a
         poll). Each poll RE-HOLDS (t_f4e7fb4a): cards that become
         ready mid-drain are blocked too, or a busy cluster never
         drains and the episode just burns the gate for nothing. Each
         poll also refreshes the status row via ``status_fn``.
         A hard ceiling SKIPS this step. The bound expires the WAIT,
         not the gate: only a final, positive 0 releases the kickstart
         — a timeout (``workers-still-running``) or an UNKNOWN board
         read REFUSES it (t_c5a05226).
      4. kickstart via the operator-approved path (fenced under pytest);
      5. verify the EXISTING gateway health check is GREEN (bounded poll
         of the same probe the daemon's gateway stream uses);
      6. release the gate (unblock exactly what we held — every hold
         generation accumulated during the drain);
      7. emit the event-log row; persist history.
    """
    hold_fn = hold_fn or _default_hold_dispatch
    running_fn = running_fn or _default_running_workers
    release_fn = release_fn or _default_release_dispatch
    kickstart_fn = kickstart_fn or _default_kickstart
    gateway_ok_fn = gateway_ok_fn or _gateway_is_green
    sleep_fn = sleep_fn or time.sleep
    mono_fn = mono_fn or time.monotonic
    save_fn = save_fn or _save_record
    # The holds bookkeeping belongs to the DEFAULT gate path (the
    # production one): a test that injects hold_fn owns its own
    # tracking, and a test that injects one half of the gate would get
    # a half-wired trail — so the durable entry is written/cleared only
    # when the module's own dispatch is engaged (t_e97a0f2e).
    default_gate = hold_fn is _default_hold_dispatch
    if default_gate:
        _outer_hold = hold_fn

        def hold_fn(reason, _f=_outer_hold, _p=record_path):  # noqa: ANN001
            return _f(reason, record_path=_p)
    if emit_fn is None:
        from .desktop import emit_event
        emit_fn = emit_event

    last = record.get("last_restart_at") or 0.0
    waits = []
    try:
        if last:
            since = now - float(last)
            if since < cfg["rate_limit_s"]:
                # The window bounds the LOCKOUT too, not just re-entry
                # (AUDIT t_f73d5f21 F7): a clock step-back makes `since`
                # negative, and an unclamped wait would then be
                # rate_limit_s + skew — a 1 h step stretching the
                # guard's blind period to 7 h. The promise is "at most
                # one restart per 6 h", so 6 h is also the most it can
                # ever ask nobody to wait.
                waits.append(min(cfg["rate_limit_s"] - since,
                                 cfg["rate_limit_s"]))
    except (TypeError, ValueError):
        pass  # garbage timestamp: treat as "never", fail open to acting
    refused_at = record.get("last_refused_at") or 0.0
    try:
        if refused_at:
            since_r = now - float(refused_at)
            # t_3b31491c: a REFUSAL is its own, much shorter gate. The
            # 6 h window is spent only by a real restart attempt that
            # reached the kickstart; a drain that concluded
            # "workers-still-running" retries after refused_retry_s.
            # Same F7 clamp shape as the restart gate.
            if since_r < cfg["refused_retry_s"]:
                waits.append(min(cfg["refused_retry_s"] - since_r,
                                 cfg["refused_retry_s"]))
    except (TypeError, ValueError):
        pass  # garbage: that gate reads as "never refused"
    if waits:
        return {"action": "rate-limited",
                "seconds_until_next": round(max(waits), 1)}

    hold_reason = (f"{HOLD_REASON_PREFIX} ({reason}) — do not "
                   "dispatch; resumes automatically")
    held = {}
    drain = "skipped-ceiling" if ceiling else "ok"
    try:
        # 1. claim the window first (promise-before-action, see docstring).
        # An un-writable promise means we must NOT act: a restart nobody can
        # rate-limit next time is exactly the loop class this guard exists
        # to prevent, so a failed save aborts the sequence, no kickstart.
        record = dict(record)
        previous = {k: record[k] for k in
                    ("last_restart_at", "last_restart_reason") if k in record}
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

        # 3. drain. The loop bounds ITSELF on two clocks: a VIRTUAL one
        # (each sleep_fn call advances the counted budget by one poll —
        # a real-time race has no place in a bound we must be able to
        # prove hermetically) AND a real monotonic reading, stopping at
        # whichever comes first. The second clock is what the 19:09
        # episode proved necessary: every board scan costs real seconds
        # the counted sleeps never saw (reviewer 19:29: 29 wall-clock
        # minutes against a 600 s counted bound).
        refused = None
        if not ceiling:
            waited = 0.0
            t_start = mono_fn()
            budget = float(cfg["planned_drain_s"])
            n = None
            while True:
                n = running_fn()
                if status_fn is not None:
                    # Rule 4 (t_f4e7fb4a): the row stays FRESH through
                    # the drain — 'draining, N running, since HH:MM' —
                    # instead of sitting OK on the pre-drain sample.
                    try:
                        status_fn(n)
                    except Exception as e:  # noqa: BLE001 - a status row
                        log(f"gateway-leak: drain status write failed ({e})",
                            "WARN")           # never breaks a drain
                if n == 0:
                    break
                if n is None and drain == "ok":
                    drain = "unknown"   # cannot see progress: bounded anyway
                if (waited >= budget
                        or (mono_fn() - t_start) >= budget):
                    if drain == "ok":
                        drain = "timeout"
                    break
                sleep_fn(cfg["drain_poll_s"])
                waited += cfg["drain_poll_s"]
                # t_f4e7fb4a rule 1: HOLD, not just wait. The 19:09
                # episode held only the READY-at-start cards; the
                # dispatcher kept feeding workers and the running-count
                # never fell. Every poll re-engages the gate, so cards
                # that become ready mid-drain are blocked too. The
                # default gate merges its plan into the persisted
                # holds trail BEFORE blocking (the crash-durable law),
                # so a daemon restart mid-drain still replays EVERY
                # generation and releases exactly what was held.
                try:
                    more = hold_fn(hold_reason) or {}
                    for board, ids in more.items():
                        acc = held.setdefault(board, [])
                        acc.extend(i for i in ids if i not in acc)
                except Exception as e:  # noqa: BLE001 - the gate is
                    log(f"gateway-leak: mid-drain re-hold failed ({e}) — "
                        "continuing with the cards already held", "WARN")
            # THE GATE (t_c5a05226, the 2026-12-24 11:43 fleet-kill): the
            # grace bounds the WAIT, never the workers' right to finish.
            # Only a FINAL, POSITIVE running-count of 0 releases the
            # kickstart. n > 0 means workers ran past the grace; n None
            # means we never saw the boards at all (the 11:43 kill had
            # drain=unknown from poll #0 — the restart went out blind).
            # UNKNOWN is not "drained": the module's own doctrine — a
            # failed scan may never read as drained — now gates the
            # kickstart itself, not just the reading. The emergency
            # ceiling above is the ONE sanctioned bypass, unchanged.
            if n != 0:
                refused = ("workers-unknown" if n is None
                           else "workers-still-running")
                log(f"gateway-leak: kickstart REFUSED ({refused}): last "
                    f"running-count {n!r} past the "
                    f"{cfg['planned_drain_s']} s grace — NOT restarting "
                    "(workers hold the floor; the leak stays actionable "
                    "after the refusal-retry window)", "ERROR")
                # t_3b31491c: retire the claim. A refusal is NOT a
                # restart, so it must not spend the 6 h promise — the
                # durable record of this episode is last_refused_at,
                # retried after refused_retry_s (default 30 min, floor
                # 5 min). The claim stays on disk only until THIS save
                # lands, which is exactly the crash marker
                # claim-before-action exists to leave behind: a daemon
                # killed between the claim save and this one keeps the
                # full window (never a double restart). Read the FRESH
                # disk record — the holds trail written during this
                # episode is not in our in-memory copy, and clobbering
                # it here is the forever-block class (t_e97a0f2e).
                record = _load_record(record_path)
                record["last_refused_at"] = now
                record["last_refused_reason"] = reason
                record["last_refused_kind"] = refused
                record.pop("last_restart_at", None)
                record.pop("last_restart_reason", None)
                # The last REAL restart stays on record: status shows it.
                record.update(previous)
                try:
                    save_fn(record, record_path)
                except OSError as e:
                    log(f"gateway-leak: refusal state not persisted ({e}) "
                        "— the restart CLAIM stays on record, so the next "
                        "attempt waits the full rate window (the old "
                        "blindness, chosen over an unpersisted retry)",
                        "WARN")
                return {"action": "kickstart-refused", "drain": drain,
                        "refused": refused, "running": n, "held": held}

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
            log(f"gateway-leak: cards NOT released "
                f"({', '.join(release_failed[:8])}) — unblock them "
                "manually; the holds entry is KEPT, so the next daemon "
                "start retries the same list", "ERROR")
        elif default_gate:
            # 6b. the crash trail did its job only once the release ran
            # CLEAN (t_e97a0f2e): anything still blocked keeps the
            # entry, and a stale-but-harmless replay is safe by the
            # reason-match rule inside release_recorded_holds.
            try:
                _clear_holds(record_path)
            except OSError as e:
                log(f"gateway-leak: holds entry not cleared ({e}) — the "
                    "next daemon start replays the release (safe: only "
                    "cards still carrying the DRAIN reason are touched)",
                    "WARN")

    restarted = ok and confirmed is not False
    record["history"] = (record.get("history") or [])[-19:] + [{
        "at": now_iso(), "reason": reason, "success": bool(ok),
        "confirmed_green": confirmed, "drain": drain, "ceiling": bool(ceiling),
    }]
    if default_gate and HOLDS_KEY not in record:
        # This tail write is whole-record-shaped; the holds entry lives
        # only on disk until the release clears it. Refresh it from the
        # source of truth so a KEPT entry (failed release) is never
        # clobbered by the history write (t_e97a0f2e).
        disk = _load_record(record_path)
        if HOLDS_KEY in disk:
            record[HOLDS_KEY] = disk[HOLDS_KEY]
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
                       emit_fn=None, now=None, running_fn=None):
    """One guard tick (the ``gateway_leak`` CHECK STREAM). Never raises.

    Sample -> evaluate -> on breach, the QUIET GATE (t_f4e7fb4a): a
    cluster with more cards running than ``quiet_running_max`` is NOT
    held at all — the row says 'waiting-for-a-quiet-moment' with the
    footprint and the running count, and the gate is re-checked every
    tick; at (or under) the max, or once the footprint is past
    ``URGENT_HOLD_MULTIPLIER`` x the threshold, the planned drain runs
    and holds EVERY card for its duration. Then (breach action only)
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
                     emit_fn, now, running_fn)
    except Exception as exc:  # pragma: no cover - stream must never die
        log(f"gateway-leak: unexpected {type(exc).__name__}: {exc} — "
            "fail open (no restart)", "ERROR")
        return True


def _running_txt(running):
    return "unknown" if running is None else str(running)


def _drain_stamper(write_state_fn, stamp, now):
    """The ``status_fn`` handed to a legal drain: rewrite the stream
    state file EVERY poll so the row never sits 'OK' on a pre-drain
    sample (2027-01-01 19:09-19:25: the whole 29-minute drain reported
    the old green row). Rule 4: 'draining, N running, since HH:MM'."""
    since = time.strftime("%H:%M", time.localtime(now))

    def status_fn(running):
        st = dict(stamp)
        st["status"] = "draining"
        st["ok"] = True                     # honest work, not a failure
        st["running"] = running
        st["draining"] = (f"draining, {_running_txt(running)} running, "
                          f"since {since}")
        write_state_fn(STREAM, st)
    return status_fn


def _tick(pid_fn, threads_fn, footprint_fn, swap_free_fn, config_fn,
          executor_fn, write_state_fn, load_record_fn, emit_fn, now,
          running_fn=None):
    from .state import write_state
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
    if running_fn is None:
        running_fn = _default_running_workers
    if now is None:
        now = time.time()

    cfg = config_fn()
    stamp = {"ok": True, "status": "ok", "thresholds": {
        "threads": cfg["threads_threshold"],
        "footprint_gb": cfg["footprint_gb_threshold"],
        "swap_free_floor_mb": cfg["swap_free_floor_mb"],
        "swap_materiality_ratio": cfg["swap_materiality_ratio"]}}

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
        if ev["host_pressure"]:
            # NAMED host-pressure WARN (2.22.1, WARN-shape fixed for
            # AUDIT t_f73d5f21 F2): swap is under the floor but the
            # gateway is not a material contributor — restarting it
            # cannot restore host swap (macOS never gives it back) and
            # would bounce a HEALTHY small gateway every rate window.
            # The row names itself WARN/host-pressure so operators can
            # tell it apart from a guard breach; the event row is named
            # host_swap_pressure; NO executor is reached, so no restart
            # and no rate-limit claim.
            #
            # `ok` is a BOOLEAN contract (F2): verify's `ok is False`
            # sweep and trigger.py's `not ok` truth test both read a
            # string in `ok` as HEALTHY, so a "WARN" here used to make
            # the episode invisible on two of three surfaces. The WARN
            # now rides the established warn shape — ok stays True and
            # the detail field carries the "WARN:" prefix (same law as
            # the cron_watchers / proxy_router verify rows); the
            # daemon-streams sweep and `hscc status` surface such
            # "WARN:"-prefixed details by name.
            bar = (cfg["swap_materiality_ratio"]
                   * cfg["footprint_gb_threshold"])
            fp_txt = ("unknown" if footprint_gb is None
                      else f"{stamp['footprint_gb']} GB")
            stamp["ok"] = True
            stamp["status"] = "host-pressure-swap-low"
            stamp["host_pressure"] = (
                f"WARN: swap free {stamp['swap_free_mb']} MB < "
                f"{cfg['swap_free_floor_mb']} MB floor; gateway footprint "
                f"{fp_txt} is below the {bar:.1f} GB materiality bar — "
                "host pressure, not a gateway leak; no restart")
            record = load_record_fn()
            # One event per rate window (own key — a host-pressure
            # episode must not consume the breach episode's slot).
            if not record.get("host_pressure_reported_at") or (
                    now - (record.get("host_pressure_reported_at") or 0)
                    >= cfg["rate_limit_s"]):
                try:
                    emit = emit_fn
                    if emit is None:
                        from .desktop import emit_event
                        emit = emit_event
                    emit("host_swap_pressure", {
                        "reason": stamp["host_pressure"], "pid": pid,
                        "threads": threads, "footprint_gb": footprint_gb,
                        "swap_free_mb": swap_free_mb,
                    }, severity="warn")
                    record["host_pressure_reported_at"] = now
                    try:
                        _save_record_throttled(record)
                    except OSError:
                        pass
                except Exception:  # noqa: BLE001 - reporting never blocks
                    pass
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

    # ---- the quiet gate (t_f4e7fb4a) --------------------------------
    # A busy cluster never drains: the 19:09 episode proved a breach
    # over a working fleet only freezes cards, waits for a grace that
    # cannot end, and burns the refusal cycle. Wanted law:
    #   ceiling (swap emergency)  -> straight to the executor, drains
    #       are a luxury a host about to lose swap cannot afford
    #       (existing law, unchanged);
    #   footprint > 1.5x threshold -> planned drain at ANY running
    #       count (holds new cards, never kills a worker);
    #   running <= quiet_running_max -> planned drain now;
    #   otherwise                  -> NO hold, NO executor: the cluster
    #       keeps working and the row names the wait, re-checked every
    #       tick.
    if ev["ceiling"]:
        outcome = executor_fn(cfg, record, reason, now=now, ceiling=True)
    else:
        running = running_fn()
        stamp["running"] = running
        urgent = (footprint_gb is not None
                  and footprint_gb
                  > URGENT_HOLD_MULTIPLIER * cfg["footprint_gb_threshold"])
        quiet = (running is not None
                 and running <= cfg["quiet_running_max"])
        if not urgent and not quiet:
            stamp["status"] = "waiting-for-a-quiet-moment"
            stamp["ok"] = False             # leak unaddressed is RED
            stamp["waiting"] = (
                f"{reason}; {_running_txt(running)} running > "
                f"quiet_running_max {cfg['quiet_running_max']} — the "
                "cluster keeps working; no cards held; re-checked "
                "every tick")
            write_state_fn(STREAM, stamp)
            return False
        # A legal drain is ENTERED: the row says so, fresh, from the
        # first poll on (rule 4) — _drain_stamper rewrites the state
        # file inside run_restart's loop, this first write opens it.
        _drain_stamp = dict(stamp)
        _drain_stamp["status"] = "draining"
        _drain_stamp["draining"] = (
            f"draining, {_running_txt(running)} running, since "
            + time.strftime("%H:%M", time.localtime(now)))
        write_state_fn(STREAM, _drain_stamp)
        extra = {}
        if executor_fn is run_restart:
            # only the real executor knows the status_fn seam; injected
            # fakes keep their current shape
            extra["status_fn"] = _drain_stamper(write_state_fn, _drain_stamp,
                                                now)
        outcome = executor_fn(cfg, record, reason, now=now, ceiling=False,
                              **extra)
    action = (outcome or {}).get("action", "restart-failed")
    stamp["action"] = action
    stamp["drain"] = (outcome or {}).get("drain")
    if action == "kickstart-refused":
        # Leak unaddressed => RED, but NAMED: a refusal is not a failed
        # kick (none was attempted) — workers held the floor (t_c5a05226).
        stamp["status"] = "kickstart-refused"
        stamp["ok"] = False
        stamp["refused"] = (outcome or {}).get("refused")
    elif action in ("confirmed-restart", "unconfirmed-restart"):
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
