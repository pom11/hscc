"""Auto-recovery for a wedged serving unit (operator-approved ACTING automation).

v1.14.1 shipped ``check_engine_wedge`` (E stream): it probes EVERY unit in
serving.json with a real generation and treats a 200-with-no-returned-text as a
wedge. That probe only ALERTS (via the ``state.engine_wedge.degraded`` trigger
rule). This module is the operator-approved ACTING half: when a unit has been
wedged for N consecutive checks it restarts JUST that unit, using the same
``hscc cluster stop <container_id>`` + ``hscc cluster up`` wrappers the operator
used by hand on 2026-08-27.

It is deliberately a sibling of the probe, and does NOT touch
``check_engine_wedge``'s detection logic. It CONSUMES the probe's verdict (the
latest ``state.engine_wedge`` stream's ``wedged`` list) and applies its own
guards on top.

Guards (the point of this card — not decoration):
  * fire only after ``RECOVER_CONSECUTIVE_WEDGES`` (default 3) CONSECUTIVE
    checks report the unit wedged; never on a single stall.
  * ``RECOVER_COOLDOWN_SECONDS`` (default 30 min) between recovery attempts on
    a unit, so a unit that wedges again immediately is not restart-looped.
  * ``RECOVER_MAX_ATTEMPTS`` (default 3) consecutive-attempt cap; after it we
    STOP acting, keep alerting, and record ``gave_up`` — never restart forever.
  * never act while ``~/.hscc/watchdog-block.json`` has
    ``intentional == "autodown"``, and never while a unit is still LOADING (the
    probe's ``wedged`` list already excludes loading units — respected here).
  * act on ONLY the wedged workload's container (``hscc cluster stop <id>``);
    a healthy sibling unit is never stopped.
  * reuse autodown's O_EXCL exclusivity lockfile, so a recovery and an
    autodown teardown/wake can NEVER run concurrently.
  * every action logged: which unit, why it fired, attempt number, outcome.

External side-effects are injectable (stream state, container-id resolver,
stop/up runners, lock acquire/release, intentional-window check, clock, state
file path) so tests run with fakes and ZERO real subprocess/HTTP calls and
never touch live operator state.
"""

import json
import os
import sys
import time

from . import heal_lease
from .daemon_ops import log
from .state import now_iso

RECOVER_STATE_FILE = os.path.expanduser("~/.hscc/recover.json")

# N CONSECUTIVE wedge detections before the recovery fires. Default 3: the
# probe already debounces (ENGINE_WEDGE_THRESHOLD) before declaring a wedge, so
# this is a SECOND, recovery-specific debounce — several consecutive declared
# wedges across separate checks, not a single stall.
RECOVER_CONSECUTIVE_WEDGES = int(
    os.environ.get("HSCC_RECOVER_CONSECUTIVE_WEDGES", "3"))
# Min seconds between recovery attempts on the same unit (default 30 min).
RECOVER_COOLDOWN_SECONDS = int(
    os.environ.get("HSCC_RECOVER_COOLDOWN_SECONDS", "1800"))
# Max consecutive recovery attempts on a unit before we give up acting and only
# keep alerting.
RECOVER_MAX_ATTEMPTS = int(
    os.environ.get("HSCC_RECOVER_MAX_ATTEMPTS", "3"))

# How often the daemon recovery thread runs (seconds). Must match the
# engine_wedge probe cadence so each recovery "check" corresponds to one probe
# check.
RECOVER_CHECK_INTERVAL = int(
    os.environ.get("HSCC_RECOVER_CHECK_INTERVAL", "60"))

# In-memory per-unit consecutive-wedge streak, keyed by unit id (same key the
# probe uses). Lives only for the daemon process: a restart re-probes and
# re-counts, consistent with the probe's own in-memory `_engine_wedge_units`.
# This is the N-consecutive-detections guard's counter. It is NOT persisted —
# cooldown/attempts live in recover.json, which survives restart.
_recover_units = {}

# Cached loaded hscc-cluster engine (load once, reuse across ticks).
_cluster_engine = None


def _unit_key(u):
    """Stable key mirroring the probe's `health._engine_wedge_unit_key`."""
    if isinstance(u, dict):
        uid = u.get("unit") or u.get("id")
        if uid:
            return str(uid)
        node = u.get("node") or u.get("nodes") or ""
        node = node[0] if isinstance(node, (list, tuple)) else node
        return f"{node}:{u.get('port', '?')}"
    return str(u)


# ── Cluster wrapper hooks (call the hscc wrappers, never raw sparkrun) ───
def _load_cluster_engine():
    """Load the hscc-cluster plugin's hscc.py as a library.

    Same mechanism as ``hscc_daemon/hscc.py:_load_cluster_engine``. The
    recovery acts through the ops wrapper's ``cmd_cluster_status`` /
    ``cmd_stop`` / ``cmd_cluster_up`` functions (which shell out to sparkrun),
    the way autodown does — it never builds raw sparkrun commands. Returns the
    module, or None (callers abort: without the wrappers we cannot act safely).
    """
    global _cluster_engine
    if _cluster_engine is not None:
        return _cluster_engine
    from pathlib import Path
    import importlib.util
    cluster_dir = Path(__file__).resolve().parent.parent / "hscc-cluster"
    cluster_hscc = cluster_dir / "hscc.py"
    if not cluster_hscc.is_file():
        return None
    if str(cluster_dir) not in sys.path:
        sys.path.insert(0, str(cluster_dir))
    spec = importlib.util.spec_from_file_location(
        "hscc_cluster_engine", str(cluster_hscc))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _cluster_engine = mod
    return mod


def _normalise_identity_entries(data):
    """Normalise a structured sparkrun status ``to_dict()`` into matchable
    identity entries: ``[{container_id, hosts, port, model, recipe}, ...]``.

    Covers BOTH shapes of ``ClusterStatusResult.to_dict()``: ``groups``
    (multi-host jobs, keyed by cluster id) and ``solo_entries`` (one host
    per entry — the live fleet's shape). ``hosts`` prefers the OBSERVED
    placement host (``entry.host``) over the intent-recorded ``meta.hosts``;
    ``port`` prefers the applied ``meta.overrides.port`` over the recipe's
    default ``meta.port`` (an overridden port is the one the probe hit).
    Anything missing degrades to empty — never raises.
    """
    entries = []
    if not isinstance(data, dict):
        return entries
    groups = data.get("groups")
    if isinstance(groups, dict):
        for cid, group in groups.items():
            if not isinstance(group, dict):
                continue
            meta = group.get("meta") or {}
            hosts = meta.get("hosts") or [
                c.get("host") for c in (group.get("containers") or [])
                if isinstance(c, dict) and c.get("host")]
            overrides = meta.get("overrides") or {}
            entries.append({
                "container_id": str(cid or ""),
                "hosts": [h for h in (hosts or []) if h],
                "port": overrides.get("port") or meta.get("port"),
                "model": meta.get("model") or "",
                "recipe": meta.get("recipe") or "",
            })
    for e in (data.get("solo_entries") or []):
        if not isinstance(e, dict):
            continue
        meta = e.get("meta") or {}
        hosts = [e["host"]] if e.get("host") else (meta.get("hosts") or [])
        overrides = meta.get("overrides") or {}
        entries.append({
            "container_id": e.get("cluster_id") or "",
            "hosts": [h for h in (hosts or []) if h],
            "port": overrides.get("port") or meta.get("port"),
            "model": meta.get("model") or "",
            "recipe": meta.get("recipe") or "",
        })
    return entries


def _entry_identity_matches(entry, node, port):
    """True iff this identity entry is the unit's container: the unit's node
    is one of the entry's hosts AND the ports agree (string-compared — the
    probe's port may be an int, ``serve_cmd`` may carry a string)."""
    hosts = entry.get("hosts") or []
    if isinstance(hosts, str):
        hosts = [hosts]
    if node not in [str(h).strip() for h in hosts]:
        return False
    ep = entry.get("port")
    return ep not in (None, "") and str(ep).strip() == port


def _match_by_identity(entries, unit):
    """Resolve a unit to its container id by node+port identity.

    The wedged entry the probe writes carries ``node`` + ``port`` (that is
    what the HTTP probe hit), and structured sparkrun status reports those
    same two fields per running workload. They are the ONLY stable per-unit
    identity in a uniform-pool fleet, where model and recipe are shared by
    every unit (measured in docs/audits/t_873590dd_engine-wedge-inert.md:
    four serving units, one recipe, one model — name matching is 0/4).

    SAFETY mirrors the legacy rule exactly: a UNIQUE match is required; zero
    OR multiple matches return None (fail-safe — a healthy sibling is never
    at risk of being stopped by a misidentified container).
    """
    if not isinstance(unit, dict):
        return None
    node = unit.get("node") or ""
    port = unit.get("port")
    if not node or port in (None, ""):
        return None
    node = str(node).strip()
    port = str(port).strip()
    matches = [e for e in entries if _entry_identity_matches(e, node, port)]
    if len(matches) != 1:
        return None
    cid = str(matches[0].get("container_id") or "").strip()
    if cid and cid != "?":
        return cid
    return None


def _resolve_container_id(status_result, unit):
    """Best-effort map a wedged unit to its sparkrun container id.

    TWO strategies, in order of trust:

    1. IDENTITY (node+port): when the status carries identity entries
       (key ``identity``, or a raw structured ``to_dict()`` with
       ``groups``/``solo_entries`` — both normalised via
       ``_normalise_identity_entries``), the unit's ``node``+``port`` select
       its container. This is the production path: the probe's wedged entry
       carries node+port and NOTHING else, and on a uniform pool the model/
       recipe name is shared by every unit, so name matching cannot work
       (t_873590dd: resolution returned None 2/2 with zero stops ever).
    2. LEGACY name-substring: for status shapes without identity (the
       ``cmd_cluster_status()`` text-parse shape ``{workloads:[{name,
       container_id}]}``), the unit's concrete model id or recipe filename
       stem must appear in EXACTLY one workload name.

    SAFETY in BOTH: a unique match is required. Zero OR multiple matches
    (ambiguous) return None — the caller records "cannot resolve container"
    and issues NO stop.
    """
    if not isinstance(status_result, dict):
        return None
    entries = status_result.get("identity")
    if not entries:
        entries = _normalise_identity_entries(status_result)
    # Only entries that actually carry usable host+port can take part in an
    # identity decision; if none do, the shape is legacy after all. When the
    # unit lacks node/port, identity cannot decide either — fall through to
    # the legacy name contract instead of failing it.
    usable = [e for e in entries
              if e.get("hosts") and e.get("port") not in (None, "")]
    if usable and isinstance(unit, dict) and unit.get("node") \
            and unit.get("port") not in (None, ""):
        return _match_by_identity(usable, unit)

    workloads = (status_result or {}).get("workloads") or []
    if not workloads:
        return None
    needle = None
    model = (unit.get("model") or "").strip() if isinstance(unit, dict) else ""
    if model:
        needle = model
    else:
        recipe = (unit.get("recipe") or "").strip() if isinstance(unit, dict) else ""
        if recipe:
            needle = os.path.splitext(os.path.basename(recipe))[0]
    if not needle:
        return None
    matches = [w for w in workloads if needle in (w.get("name") or "")]
    if len(matches) == 1:
        cid = (matches[0].get("container_id") or "").strip()
        if cid and cid != "?":
            return cid
    return None


def fetch_identity_entries():
    """Identity entries from the structured sparkrun status query.

    The sanctioned fleet transport (t_b543e530): the SAME
    ``health._SPARKRUN_STATUS_SCRIPT`` under sparkrun's own venv python that
    the DGX check already uses — no second transport, no raw ssh/docker.
    Returns ``[]`` on ANY failure (unresolvable venv python, non-zero exit,
    unparsable JSON): the caller then falls back to the legacy text-parse
    status shape, i.e. exactly today's behaviour, never worse.
    """
    from . import health as _health
    from .util import run_cmd
    try:
        venv_py = _health._sparkrun_venv_python()
        if not venv_py:
            return []
        res = run_cmd([venv_py, "-c", _health._SPARKRUN_STATUS_SCRIPT],
                      timeout=_health.SPARKRUN_STATUS_TIMEOUT)
        if not res or not res.get("ok") or not res.get("output"):
            return []
        return _normalise_identity_entries(json.loads(res["output"]))
    except Exception as e:  # never let a status read break the guard pass
        log(f"Engine-wedge recovery: identity status query failed ({e}) — "
            "falling back to the legacy status shape", "WARN")
        return []


# ── Persistent recovery state (recover.json): cooldown + attempt cap ─────
def _load_recover_state(state_file=None):
    """Load persistent recovery state from ``state_file`` (or default)."""
    path = state_file or RECOVER_STATE_FILE
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("units"), dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"units": {}}


def _save_recover_state(state, state_file=None):
    """Atomically persist recovery state (tmp + os.replace). Never raises."""
    path = state_file or RECOVER_STATE_FILE
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2, default=str)
        os.replace(tmp, path)
    except OSError:
        pass


# ── The guarded recovery pass ────────────────────────────────────────────
def recover_engine_wedge(stream_state=None, resolve_container=None,
                         status_fn=None, stop_fn=None, up_fn=None,
                         identity_fn=None,
                         lock_acquire=None, lock_release=None,
                         intentional_fn=None, now=None, state_file=None):
    """One guarded recovery pass. Returns a dict (never raises).

    Consumes ``stream_state`` (the latest ``state.engine_wedge`` stream; if
    None it is read from disk), and for every unit the probe declared wedged,
    applies the guards then — if all pass — restarts ONLY that unit's container
    via the hscc wrappers.

    Injectable hooks (defaults go to the real cluster wrappers / autodown
    lock / lifecycle block, so production just calls
    ``recover_engine_wedge()`` and tests pass fakes without touching the live
    cluster):

      * ``stream_state``  — the engine_wedge stream dict (default: read_state).
      * ``status_fn``     — ``hscc cluster status`` wrapper → {workloads:[...]}.
      * ``resolve_container(status_result, unit) -> str|None`` — container id
        for a wedged unit (default: ``_resolve_container_id``).
      * ``stop_fn(cid)``  — ``hscc cluster stop <cid>`` wrapper → result dict.
      * ``up_fn()``       — ``hscc cluster up`` wrapper → result dict.
      * ``identity_fn()`` — structured identity entries
        (``[{container_id, hosts, port}, ...]``) from the sanctioned
        sparkrun status query (default on the production path:
        ``fetch_identity_entries``; when the caller injects the status/stop/up
        fakes it stays None unless explicitly passed, so tests never shell
        out). Merged into the status result under ``identity`` so
        ``_resolve_container_id`` can match by node+port — the only identity
        a uniform-pool fleet has (t_873590dd).
      * ``lock_acquire``/``lock_release`` — autodown's O_EXCL lock functions
        (defaults: ``autodown._acquire_lock`` / ``_release_lock``).
      * ``intentional_fn`` — True iff an intentional autodown is in effect
        (default: read ``lifecycle.load_watchdog_block``).
      * ``now``           — wall clock for cooldown math (default: time.time).
      * ``state_file``    — persist path for cooldown/attempts (default:
        ``RECOVER_STATE_FILE``).

    Returns ``{"result": ...}`` where result is one of:
      ``skipped`` (intentional autodown / lock busy),
      ``none-wedged`` (no unit crossed the N-consecutive threshold),
      ``suppressed`` (candidates existed but every one was held back by a
        guard — cooldown / gave_up / unresolvable container),
      ``recovered`` (one or more units restarted), or
      ``gave-up`` (attempt cap reached — stopped acting).
    """
    now = now if now is not None else time.time()

    # Read the probe's verdict (the latest engine_wedge stream).
    if stream_state is None:
        from .state import read_state as _read
        from .health import ENGINE_WEDGE_STREAM, check_engine_wedge  # noqa
        stream_state = _read(ENGINE_WEDGE_STREAM)
    stream = stream_state or {}

    # -- Guard: intentional autodown -------------------------------------
    # Never act while an intentional autodown is in effect — the serving layer
    # (or a wake) is operator-managed; an automated restart would fight it.
    if intentional_fn is None:
        from .lifecycle import load_watchdog_block as _lwb
        def _default_intentional():
            block = _lwb()
            return bool(block) and block.get("intentional") == "autodown"
        intentional_fn = _default_intentional
    if intentional_fn():
        log("Engine-wedge recovery: intentional autodown in effect — skipping")
        return {"result": "skipped", "reason": "intentional autodown",
                "actions": []}

    wedged = stream.get("wedged") or []
    wedged_keys = {_unit_key(u) for u in wedged}

    # -- Consume-on-new-stamp: the streak counts fresh probe DETECTIONS,
    # never recovery TICKS (AUDIT t_c8abf13d F1). A check is a PROBE check
    # (:17, 49-54) and the loop interval only "must match the probe cadence"
    # (:63-65) — the two 60 s loops are independent threads, so a stream
    # frozen by a probe that never completed its write would otherwise be
    # consumed once per recovery tick and fire a stop off ONE verdict. Only
    # a stream whose last_check stamp is newer than the last stamp consumed
    # for that unit (recorded on the same _recover_units record, so a daemon
    # restart / fixture clear resets it with the streaks) may advance or
    # reset a streak. A stream carrying no stamp cannot be deduped and is
    # treated as fresh — a missing stamp must never silently block recovery.
    stamp = stream.get("last_check")
    reported_other = set()
    for lst in ("ok_units", "loading", "down"):
        for u in (stream.get(lst) or []):
            reported_other.add(_unit_key(u))

    def _fresh(rec):
        return stamp is None or rec.get("last_stamp") != stamp

    # Increment every wedged unit on a fresh stamp; reset every unit the
    # probe reported in ANY other status (reset wins on a contradictory
    # stream, as before).
    for key in wedged_keys - reported_other:
        rec = _recover_units.setdefault(key, {"wedge_streak": 0})
        if _fresh(rec):
            rec["wedge_streak"] += 1
            rec["last_stamp"] = stamp
    for key in reported_other:
        rec = _recover_units.setdefault(key, {"wedge_streak": 0})
        if _fresh(rec):
            rec["wedge_streak"] = 0
            rec["last_stamp"] = stamp

    # Candidate units that crossed the N-consecutive threshold THIS tick.
    candidates = []
    for u in wedged:
        key = _unit_key(u)
        streak = _recover_units.get(key, {}).get("wedge_streak", 0)
        if streak >= RECOVER_CONSECUTIVE_WEDGES:
            candidates.append((key, u, streak))

    # -- Reset persisted gave_up/attempts for units observed HEALTHY ------
    # A unit the probe now streams fine has healed (whether from a recovery or
    # on its own): give it a fresh attempt budget + clear any gave_up so a LATER
    # distinct failure starts from zero. Done here (not just under the lock)
    # because this must run even when there are no candidates this tick.
    ok_units = stream.get("ok_units") or []
    healthy_keys = {_unit_key(u) for u in ok_units}
    if healthy_keys:
        state = _load_recover_state(state_file)
        dirty = False
        for key in healthy_keys:
            unit_state = state["units"].get(key)
            if unit_state and (unit_state.get("gave_up")
                               or unit_state.get("attempts")):
                unit_state["gave_up"] = False
                unit_state["gave_up_at"] = None
                unit_state["attempts"] = 0
                dirty = True
        if dirty:
            _save_recover_state(state, state_file)

    if not candidates:
        return {"result": "none-wedged",
                "message": "no unit has N consecutive wedge detections yet",
                "actions": []}

    # -- Guard: exclusivity lock ------------------------------------------
    # Reuse autodown's O_EXCL lockfile so a recovery can never run concurrently
    # with an autodown teardown/wake (they hold the same lock).
    if lock_acquire is None or lock_release is None:
        from . import autodown as _ad
        lock_acquire = _ad._acquire_lock
        lock_release = _ad._release_lock
    if not lock_acquire(now=now):
        log("Engine-wedge recovery: autodown lock held (teardown/wake in "
            "flight) — skipping this pass")
        return {"result": "skipped", "reason": "lock held", "actions": []}
    # -- Guard: single-flight repair lease (F2, HEAL_CASCADE 2026-10-14) ----
    # The autodown lock above excludes autodown teardown/wake, but NOT the
    # other three repair paths — check_workers relaunch, the proxy relaunch and
    # template auto-heal all act without it. That is exactly the 2026-10-14
    # shape: this recovery stopped the unit and ran `hscc cluster up` while
    # check_workers relaunched the same unit and auto-heal force-recreated the
    # whole template. The lease covers all four; unlike the autodown lock it
    # never blocks and always expires, so it cannot wedge recovery.
    #
    # Order is deliberate: the blocking lock first, the non-blocking lease
    # second. A lease can never be held while we wait on the lock, so no
    # acquirer can be starved by this path.
    lease_ok, holder = heal_lease.acquire(
        "engine-wedge-recovery",
        ",".join(sorted({str(c[0]) for c in candidates})) or "wedged unit")
    if not lease_ok:
        log(f"Engine-wedge recovery: deferred — heal in progress: "
            f"{heal_lease.describe(holder)}", "WARN")
        lock_release()
        return {"result": "skipped", "reason": "heal lease held", "actions": []}
    try:
        return _recover_locked(candidates, resolve_container=resolve_container,
                               status_fn=status_fn, stop_fn=stop_fn,
                               up_fn=up_fn, now=now, state_file=state_file,
                               identity_fn=identity_fn)
    finally:
        heal_lease.release("engine-wedge-recovery")
        lock_release()


def _recover_locked(candidates, resolve_container=None,
                    status_fn=None, stop_fn=None, up_fn=None, now=None,
                    state_file=None, identity_fn=None):
    """The recovery sequence, run while holding the autodown O_EXCL lock.

    Split out of ``recover_engine_wedge`` so the O_EXCL lock acquisition +
    release live in exactly one wrapper (begin / ``finally``), mirroring
    ``autodown.teardown``. All gates and per-unit logic live here, under the
    lock — so no concurrent autodown/wake can interleave with the stops.

    Each candidate unit is handled independently, so a healthy sibling unit is
    never stopped (only each wedged unit's own container is stopped, then one
    fleet ``hscc cluster up`` relaunches the wedged/missing units).
    """
    now = now if now is not None else time.time()
    state = _load_recover_state(state_file)

    if resolve_container is None:
        resolve_container = _resolve_container_id
    if status_fn is None or stop_fn is None or up_fn is None:
        cl = _load_cluster_engine()
        if cl is None:
            log("Engine-wedge recovery: cannot load hscc-cluster wrappers — "
                "no stop issued")
            return {"result": "failed", "reason": "cluster engine unavailable",
                    "actions": []}
        if status_fn is None:
            status_fn = cl.cmd_cluster_status
        if stop_fn is None:
            stop_fn = cl.cmd_stop
        if up_fn is None:
            up_fn = cl.cmd_cluster_up
        # Production path only (all three wrappers un-injected): the identity
        # overlay is what makes resolution possible on a uniform-pool fleet.
        # When a caller injects any wrapper fake, identity stays off unless
        # explicitly passed — tests never shell out.
        if identity_fn is None:
            identity_fn = fetch_identity_entries

    # Resolve container ids for all candidate units in ONE status call, so a
    # healthy sibling is never in the stop set. The structured identity
    # entries (node+port per container) are merged into the status result so
    # the resolver can match by identity; when the identity query is
    # unavailable the legacy text-parse shape alone is used, exactly as
    # before (t_873590dd).
    status_result = status_fn()
    if identity_fn is not None:
        try:
            entries = identity_fn() or []
        except Exception as e:
            log(f"Engine-wedge recovery: identity lookup failed ({e})", "WARN")
            entries = []
        if entries:
            status_result = dict(status_result or {})
            status_result["identity"] = entries
    by_key = {}
    for key, u, streak in candidates:
        cid = resolve_container(status_result, u)
        by_key[key] = cid
        log(f"Engine-wedge recovery: unit {key!r} streak={streak} — "
            f"resolved container_id={cid!r}")

    actions = []
    stop_ids = []
    gave_up_any = False
    acted_any = bool(candidates)

    for key, u, streak in candidates:
        unit_state = state["units"].setdefault(key, {
            "attempts": 0, "last_recovery_at": 0.0, "gave_up": False,
            "gave_up_at": None,
        })

        # -- Guard: max consecutive-attempt cap (gave up) -------------------
        if unit_state["gave_up"]:
            log(f"Engine-wedge recovery: unit {key!r} GAVE UP after "
                f"{unit_state['attempts']} attempts — keeping alerting, not "
                "acting")
            actions.append({"unit": key, "action": "skip",
                            "reason": "gave_up",
                            "attempt": unit_state["attempts"]})
            continue

        # -- Guard: cooldown window ------------------------------------------
        last = unit_state.get("last_recovery_at") or 0.0
        since = now - last
        if last and since < RECOVER_COOLDOWN_SECONDS:
            log(f"Engine-wedge recovery: unit {key!r} inside cooldown "
                f"({since:.0f}s < {RECOVER_COOLDOWN_SECONDS}s) — suppressing")
            actions.append({"unit": key, "action": "skip",
                            "reason": "cooldown",
                            "attempt": unit_state["attempts"]})
            continue

        # -- Attempt cap check (pre-increment) --------------------------------
        if unit_state["attempts"] >= RECOVER_MAX_ATTEMPTS:
            unit_state["gave_up"] = True
            unit_state["gave_up_at"] = now_iso()
            log(f"Engine-wedge recovery: unit {key!r} reached "
                f"{RECOVER_MAX_ATTEMPTS} attempts — GIVING UP (stop acting, "
                "keep alerting)")
            gave_up_any = True
            actions.append({"unit": key, "action": "gave_up",
                            "reason": "max_attempts",
                            "attempt": unit_state["attempts"]})
            continue

        # -- Act: stop ONLY the wedged unit's container, then fleet up -------
        cid = by_key[key]
        if not cid:
            log(f"Engine-wedge recovery: unit {key!r} — no container_id "
                "resolved; no stop issued (fail-safe)")
            actions.append({"unit": key, "action": "skip",
                            "reason": "no_container_id",
                            "attempt": unit_state["attempts"]})
            continue

        stop_result = stop_fn(cid)
        stop_ok = bool(stop_result) and (
            stop_result.get("success", stop_result.get("ok", False)))
        unit_state["attempts"] += 1
        unit_state["last_recovery_at"] = now
        actions.append({"unit": key, "action": "stop",
                        "container_id": cid, "attempt": unit_state["attempts"],
                        "stop_ok": stop_ok,
                        "output": (stop_result or {}).get("output", "")})
        log(f"Engine-wedge recovery: stopped unit {key!r} "
            f"(container {cid!r}, attempt {unit_state['attempts']}, "
            f"stop_ok={stop_ok})")
        if cid not in stop_ids:
            stop_ids.append(cid)

    # One fleet `hscc cluster up` — re-derives every unit's serve command and
    # carries --served-model-name, so aliases survive (exactly what the operator
    # ran by hand). Only run when we actually stopped something.
    up_out = None
    if stop_ids and up_fn:
        log("Engine-wedge recovery: relaunching missing units via "
            "`hscc cluster up`")
        up_result = up_fn()
        up_ok = bool(up_result) and (
            up_result.get("success", up_result.get("ok", False)))
        up_out = {"ok": up_ok, "output": (up_result or {}).get("output", "")}
        actions.append({"action": "up", "result": up_out})
    elif stop_ids and not up_fn:
        log("Engine-wedge recovery: up_fn unavailable — units stopped but not "
            "relaunched")
        up_out = {"ok": False, "reason": "up_fn unavailable"}

    _save_recover_state(state, state_file)

    if gave_up_any:
        result = "gave-up"
    elif any(a.get("action") == "stop" for a in actions):
        result = "recovered"
    elif acted_any:
        # Candidates crossed the N-consecutive threshold but every one was
        # suppressed by a guard (cooldown / gave_up / loading / no container).
        result = "suppressed"
    else:
        result = "none-wedged"
    return {"result": result, "actions": actions, "up": up_out}
