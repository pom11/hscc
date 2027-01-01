"""HSCC `gateway-leak` verb — the operator surface for the gateway leak guard.

The guard (``hscc_daemon.gateway_leak``) is ON by default; this command is
how its limits are SEEN and CHANGED:

  hscc gateway-leak status [--json]     read-only footprint/threads/uptime,
        every limit with its value and source (default | file |
        file-invalid), last restart, last refusal, next attempt
  hscc gateway-leak set <key> <value>   validate + write ~/.hscc/gateway-
        leak.json atomically (unknown key or sub-floor value REFUSED,
        with the allowed range — a bad hand-edit used to become the
        default silently)
  hscc gateway-leak unset <key>         drop one key back to its default

No daemon restart is needed: the tick re-reads the file each tick
(pinned by test_tick_rereads_the_file_each_tick_no_restart_needed).

`status` is READ-ONLY — it samples the gateway through the guard's own
probe seams (launchctl/ps/footprint/sysctl reads, every one bounded) and
never restarts, holds or releases anything. `set`/`unset` write ONLY the
guard's own config file; the state record stays daemon-owned.

Help is intercepted BEFORE any read or write (the group rule set by
api/autodown): a help token anywhere in the tail cannot touch a file.
"""

import json
import os
import sys
import time

from hscc_daemon import gateway_leak as gl

VALID_SUBCOMMANDS = ("status", "set", "unset")
SUB_HELP = ("--help", "-h")

GROUP_HELP = """\
hscc gateway-leak <subcommand> [args]

The gateway leak guard (on by default): restarts a leaked gateway,
drained, rate-limited. Limits are per-installation, stored in
~/.hscc/gateway-leak.json — the daemon re-reads it every tick, so
changes here take effect WITHOUT a daemon restart.

  status [--json]   gateway footprint/threads/uptime, every limit with
                    its value and source, last restart/refusal, and
                    when the next attempt is possible (read-only)
  set <key> <value> write one limit (validated; refuses unknown keys
                    and values under the floor, with the allowed range)
  unset <key>       drop one limit back to its default

Run 'hscc gateway-leak <subcommand> --help' for one verb."""

SUBCOMMAND_HELP = {
    "status": """\
hscc gateway-leak status [--json]

Read-only: samples the live gateway (pid, threads, footprint, uptime),
prints every limit with its value and where it comes from (default,
file, or file-invalid = a hand-written value that the floor rejected,
so the DEFAULT is in force), the last restart, the last refusal, and
when the next attempt is possible.

Never restarts, holds, or writes anything. Pass --json for
machine-readable output.""",
    "set": """\
hscc gateway-leak set <key> <value>

Write one guard limit into ~/.hscc/gateway-leak.json (atomic merge
write; other keys keep their values).

  <key>    one of: enabled (true|false) or a numeric knob — run
           status to list them all
  <value>  a number >= that knob's floor (status --json prints each
           floor). Unknown keys and sub-floor values are REFUSED with
           the allowed range; the file is left untouched.

Takes effect on the daemon's next tick — no restart needed.""",
    "unset": """\
hscc gateway-leak unset <key>

Remove one key from ~/.hscc/gateway-leak.json — that limit returns to
its default on the daemon's next tick. An unknown key is refused.""",
}


# --------------------------------------------------------------------------
# Knob grammar (shared by set / unset / status floor printing)
# --------------------------------------------------------------------------

def parse_knob(key, raw):
    """``(ok, value_or_error)`` for a CLI-supplied knob value.

    The module's ``_coerce_knob`` falls back to the default; THIS
    refuses — silent defaulting on a typo was the trap the card names.
    """
    if key not in gl.CONFIG_DEFAULTS:
        return False, (f"unknown knob '{key}' — allowed: "
                       + ", ".join(sorted(gl.CONFIG_DEFAULTS)))
    default = gl.CONFIG_DEFAULTS[key]
    if key == "enabled":
        low = str(raw).strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True, True
        if low in ("false", "no", "off", "0"):
            return True, False
        return False, f"enabled takes true|false (got '{raw}')"
    floor = gl._KNOB_FLOOR[key]
    try:
        value = float(raw)
    except ValueError:
        return False, (f"{key} wants a number >= {floor} (default "
                       f"{default}); got '{raw}'")
    if value != value or value in (float("inf"), float("-inf")):
        return False, f"{key} wants a finite number (got '{raw}')"
    if value < floor:
        return False, (f"{key} must be >= {floor} (got {value}); default "
                       f"is {default}")
    if key in ("threads_threshold", "quiet_running_max") \
            and float(value).is_integer():
        return True, int(value)
    return True, value


def write_config(path=None, updates=None, drop=None):
    """Merge ``updates`` / drop ``drop`` in the guard config file.

    Atomic (mkstemp + fsync + os.replace). Other keys keep their
    values. An EXISTING file that is not a valid JSON object is
    REFUSED rather than silently replaced — the file may be a
    hand-edit the operator still means to fix. Returns the resulting
    document.
    """
    import tempfile
    file = gl.config_path(path)
    doc = {}
    if os.path.exists(file):
        try:
            with open(file) as f:
                existing = json.load(f)
        except ValueError as e:
            raise ValueError(
                f"{file} is not valid JSON ({e}) — fix or remove it "
                "first; refusing to overwrite") from None
        if not isinstance(existing, dict):
            raise ValueError(
                f"{file} is not a JSON object — fix or remove it first; "
                "refusing to overwrite")
        doc = existing
    for key, value in (updates or {}).items():
        doc[key] = value
    for key in (drop or []):
        doc.pop(key, None)
    final_dir = os.path.dirname(file) or "."
    os.makedirs(final_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=final_dir, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, file)
    except Exception:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise
    return doc


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def _sample_gateway(pid_fn=None, threads_fn=None, footprint_fn=None,
                    uptime_fn=None):
    """One read-only sample through the guard's own seams. Any read that
    cannot run is None (UNKNOWN) — status prints 'unknown', never 0."""
    pid_fn = pid_fn or gl._default_pid
    threads_fn = threads_fn or gl._default_threads
    footprint_fn = footprint_fn or gl._default_footprint_gb
    uptime_fn = uptime_fn or gl._default_uptime_s
    pid = pid_fn()
    return {
        "pid": pid,
        "threads": threads_fn(pid) if pid is not None else None,
        "footprint_gb": (footprint_fn(pid) if pid is not None else None),
        "uptime_s": uptime_fn(pid) if pid is not None else None,
    }


def next_attempt(cfg, record, now):
    """``(allowed_at, wait_s)`` — the same two gates run_restart obeys.

    A real restart gates for rate_limit_s; a refusal for
    refused_retry_s; when both are on record the LATER one wins. A
    garbage timestamp opens its gate (the run_restart posture)."""
    gates = []
    for key, knob in (("last_restart_at", "rate_limit_s"),
                      ("last_refused_at", "refused_retry_s")):
        ts = record.get(key)
        try:
            ts = float(ts) if ts else None
        except (TypeError, ValueError):
            continue
        if ts is not None:
            gates.append(ts + float(cfg[knob]))
    allowed = max(gates) if gates else now
    return allowed, max(0.0, allowed - now)


def _fmt_dur(s):
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d{h:02d}h{m:02d}m"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{s:02d}s"


def _fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def status_view(cfg, sources, record, sample, now):
    """Machine-readable status (the --json payload, and the source of
    every human-rendered line)."""
    limits = {}
    for key in sorted(cfg):
        limits[key] = {
            "value": cfg[key],
            "source": sources.get(key, "default"),
            "default": gl.CONFIG_DEFAULTS[key],
            "floor": None if key == "enabled" else gl._KNOB_FLOOR[key],
        }
    allowed, wait = next_attempt(cfg, record, now)
    fp = sample.get("footprint_gb")
    return {
        "enabled": cfg["enabled"],
        "config_path": gl.config_path(),
        "gateway": {
            "pid": sample.get("pid"),
            "threads": sample.get("threads"),
            "footprint_gb": (round(fp, 2) if fp is not None else None),
            "uptime_s": sample.get("uptime_s"),
        },
        "limits": limits,
        "last_restart_at": record.get("last_restart_at"),
        "last_restart_reason": record.get("last_restart_reason"),
        "last_refused_at": record.get("last_refused_at"),
        "last_refused_reason": record.get("last_refused_reason"),
        "last_refused_kind": record.get("last_refused_kind"),
        "next_attempt_at": round(allowed, 1),
        "next_attempt_in_s": round(wait, 1),
        "holds_present": record.get(gl.HOLDS_KEY) is not None,
    }


def _fmt_val(v):
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def _render_status(view):
    print("gateway leak guard — "
          + ("ENABLED" if view["enabled"] else "DISABLED")
          + f"  (config {view['config_path']})")
    g = view["gateway"]
    fp = g["footprint_gb"]
    up = g["uptime_s"]
    print(f"gateway: pid {g['pid'] if g['pid'] is not None else 'unknown'}"
          f"  threads {g['threads'] if g['threads'] is not None else 'unknown'}"
          f"  footprint {'unknown' if fp is None else f'{fp:.2f} GB'}"
          f"  uptime {'unknown' if up is None else _fmt_dur(up)}")
    print("limits (value  source  default  floor):")
    for key, ent in view["limits"].items():
        note = ""
        if ent["source"] == "file-invalid":
            note = "   <- file value rejected, default in force"
        floor = "" if ent["floor"] is None else f"  {_fmt_val(ent['floor'])}"
        print(f"  {key:<26} {_fmt_val(ent['value']):<10} "
              f"{ent['source']:<13} {_fmt_val(ent['default'])}"
              f"{floor}{note}")
    for label, at, reason, kind in (
            ("last restart", view["last_restart_at"],
             view["last_restart_reason"], None),
            ("last refusal", view["last_refused_at"],
             view["last_refused_reason"], view["last_refused_kind"])):
        if at:
            tail = f" ({kind})" if kind else ""
            print(f"{label}: {_fmt_ts(at)}  {reason or ''}{tail}")
        else:
            print(f"{label}: never")
    wait = view["next_attempt_in_s"]
    if wait > 0:
        print(f"next attempt: {_fmt_ts(view['next_attempt_at'])} "
              f"(in {_fmt_dur(wait)})")
    else:
        print("next attempt: allowed now")
    if view["holds_present"]:
        print("note: a drain holds trail is on record (ready cards held; "
              "the daemon releases it as each episode ends)")


def cmd_status(argv):
    json_mode = False
    for tok in argv:
        if tok == "--json":
            json_mode = True
        else:
            print(f"gateway-leak status: unexpected argument '{tok}'",
                  file=sys.stderr)
            return 2
    cfg, sources = gl.load_config_with_sources()
    record = gl._load_record()
    view = status_view(cfg, sources, record, _sample_gateway(), time.time())
    if json_mode:
        print(json.dumps(view, indent=2, sort_keys=True))
    else:
        _render_status(view)
    return 0


def cmd_set(argv):
    if len(argv) != 2:
        print("usage: hscc gateway-leak set <key> <value>", file=sys.stderr)
        return 2
    key, raw = argv
    ok, value_or_error = parse_knob(key, raw)
    if not ok:
        print(f"REFUSED: {value_or_error}", file=sys.stderr)
        return 1
    try:
        write_config(updates={key: value_or_error})
    except (ValueError, OSError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    print(f"{key} = {str(value_or_error).lower() if isinstance(value_or_error, bool) else value_or_error}"
          f"  -> {gl.config_path()}")
    print("takes effect on the daemon's next tick — no restart needed")
    return 0


def cmd_unset(argv):
    if len(argv) != 1:
        print("usage: hscc gateway-leak unset <key>", file=sys.stderr)
        return 2
    key = argv[0]
    if key not in gl.CONFIG_DEFAULTS:
        print(f"REFUSED: unknown knob '{key}' — allowed: "
              + ", ".join(sorted(gl.CONFIG_DEFAULTS)), file=sys.stderr)
        return 1
    # was it on file at all? (the answer after the drop cannot tell us —
    # the key is gone by then)
    existed = False
    file = gl.config_path()
    if os.path.exists(file):
        try:
            with open(file) as f:
                existing = json.load(f)
            existed = isinstance(existing, dict) and key in existing
        except ValueError:
            pass    # a broken file is refused by write_config anyway
    try:
        write_config(drop=[key])
    except (ValueError, OSError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    state = "removed" if existed else "not present — nothing to remove"
    print(f"{key}: {state}  ({gl.config_path()})")
    print("takes effect on the daemon's next tick — no restart needed")
    return 0


def cmd_gateway_leak(argv):
    """Top-level dispatch (``hscc.py:main()``). Returns the rc."""
    # Help before ANYTHING: no read, no write, for a help token anywhere
    # in the tail (the raw-argv shape the daemon verbs use).
    if not argv or argv[0] in SUB_HELP:
        print(GROUP_HELP)
        return 0
    verb, tail = argv[0], argv[1:]
    if verb in VALID_SUBCOMMANDS and any(a in SUB_HELP for a in tail):
        print(SUBCOMMAND_HELP[verb])
        return 0
    if verb not in VALID_SUBCOMMANDS:
        print(f"Unknown gateway-leak subcommand: {verb} — expected one of: "
              + ", ".join(VALID_SUBCOMMANDS), file=sys.stderr)
        return 1
    if verb == "status":
        return cmd_status(tail)
    if verb == "set":
        return cmd_set(tail)
    return cmd_unset(tail)
