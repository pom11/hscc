"""Agent lifecycle management for the HSCC daemon."""

import json
import os
import re
import shutil
import time
import datetime

from .daemon_ops import log
from . import serving
# t_4ecbd9d0: the durable node-pause overlay. Stdlib-only and imports nothing
# from this package at module level (its daemon_ops import is lazy inside
# _warn), so this cannot join the health<->lifecycle cycle.
from . import node_pauses
from .state import now_iso, read_state
from .util import run_cmd


BRIDGE_FILE = os.path.expanduser("~/.hscc/bridge.json")
WORKER_MAX_RUNTIME_MINUTES = int(os.environ.get("HSCC_WORKER_MAX_RUNTIME_MINUTES", "360"))


def reconcile_lifecycle(agents):
    """Sync lifecycle.json to the authoritative agents.json status.

    Nothing transitions lifecycle running->idle on normal task completion, so
    lifecycle.json drifts to a stale 'running' while agents.json status (kept
    current by provision/heartbeat) already reads 'idle'. Converge the FSM to
    the authoritative field: when status is idle but lifecycle says running,
    write the idle transition. Only running->idle is reconciled — transitional
    states (spawning/ready/finished) are left untouched to avoid racing an
    in-flight spawn.
    """
    lc_file = os.path.expanduser("~/.hscc/lifecycle.json")
    if not os.path.exists(lc_file):
        return
    try:
        with open(lc_file) as f:
            lc_data = json.load(f)
    except (json.JSONDecodeError, IOError):
        return

    states = lc_data.get("agents", {})
    status_by_id = {a.get("id"): a.get("status") for a in agents}
    changed = []
    for aid, entry in states.items():
        if entry.get("state") == "running" and status_by_id.get(aid) == "idle":
            entry["state"] = "idle"
            entry["updated_at"] = now_iso()
            entry["reconciled"] = True
            changed.append(aid)

    if changed:
        lc_data["agents"] = states
        tmp = lc_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(lc_data, f, indent=2, default=str)
        os.replace(tmp, lc_file)
        log(f"Reconciled lifecycle: {len(changed)} agents updated")


def find_hermes_bin():
    """Find the hermes executable (in venv or PATH)."""
    hmdir = os.path.expanduser("~")
    candidates = [
        os.path.join(hmdir, ".hermes/hermes-agent/venv/bin/hermes"),
        shutil.which("hermes"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _kanban_task_status(task_id):
    """Get the status of a kanban task."""
    kanban_file = os.path.expanduser("~/.hermes/kanban.json")
    try:
        with open(kanban_file) as f:
            data = json.load(f)
        for task in data.get("tasks", []):
            if task.get("id") == task_id:
                return task.get("status")
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return "unknown"


def refresh_live_workers():
    """Update workers.json with live worker status."""
    workers_file = os.path.expanduser("~/.hscc/workers.json")
    workers = []

    # Check each node
    for node in os.environ.get("HSCC_NODES", "").split(","):
        node = node.strip()
        if not node:
            continue
        try:
            result = run_cmd(f"curl -s http://{node}:8080/health", timeout=5, shell=True)
            if result and result.get("ok"):
                workers.append({
                    "node": node,
                    "status": "online",
                    "last_check": now_iso(),
                })
            else:
                workers.append({
                    "node": node,
                    "status": "offline",
                    "last_check": now_iso(),
                })
        except Exception:
            workers.append({
                "node": node,
                "status": "unknown",
                "last_check": now_iso(),
            })

    tmp = workers_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"workers": workers}, f, indent=2)
    os.replace(tmp, workers_file)


# ── Pipeline Watchdog ────────────────────────────────────────────────────

WATCHDOG_BLOCK_FILE = os.path.expanduser("~/.hscc/watchdog-block.json")
VLLM_LOAD_GRACE_MINUTES = int(os.environ.get("HSCC_VLLM_LOAD_GRACE_MINUTES", "20"))
# After the breaker trips, back off this long, then auto-clear and resume trying.
# "Relentless, not infinite": repeated failures slow retries instead of stopping
# them forever, so a transient outage self-heals once the cluster recovers.
WATCHDOG_BACKOFF_MINUTES = int(os.environ.get("HSCC_WATCHDOG_BACKOFF_MINUTES", "10"))


def load_watchdog_block():
    """Load the block state file."""
    try:
        with open(WATCHDOG_BLOCK_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"blocked": False, "reason": "", "blocked_at": None, "failures": [], "auto_restart_count": 0}


def save_watchdog_block(data):
    """Save the block state file."""
    tmp = WATCHDOG_BLOCK_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp, WATCHDOG_BLOCK_FILE)


def cleanup_old_failures(failures, window_minutes=10):
    """Keep only failures within the last window_minutes."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=window_minutes)
    result = []
    for f in failures:
        ts = f.get("timestamp", "")
        if not ts:
            result.append(f)
            continue
        try:
            entry_time = datetime.datetime.fromisoformat(ts).replace(tzinfo=datetime.timezone.utc)
            if entry_time > cutoff:
                result.append(f)
        except (ValueError, TypeError):
            result.append(f)
    return result


# Post-launch serve verification (t_b72dce57 rule 4). sparkrun --no-follow
# returns the moment the container is CREATED — it never proves the engine
# inside serves anything. Incident proof: auto-restart #270 logged "success"
# for a container whose vllm never started (its port was already taken by the
# correct job); the hollow container sat for ~7h behind a lifetime counter
# nobody was watching. A verified probe is slow to arm (a model load takes
# minutes) — the daemon's 30s tick re-checks, and the load-grace window keeps
# the breaker quiet meanwhile.
VLLM_SERVE_VERIFY_TIMEOUT_S = float(os.environ.get("HSCC_VLLM_SERVE_VERIFY_TIMEOUT_S", "180"))
VLLM_SERVE_VERIFY_INTERVAL_S = float(os.environ.get("HSCC_VLLM_SERVE_VERIFY_INTERVAL_S", "5"))

# How long an unresolved launch (serve probe gave up) may sit unverified before
# the operator alarm fires — see _record_launch_verdict.
WATCHDOG_VERIFY_ALARM_AFTER = int(os.environ.get("HSCC_WATCHDOG_VERIFY_ALARM_AFTER", "2"))


# ── Node-pause overlay skip (t_4ecbd9d0) ───────────────────────────────────
#
# WHY THE WATCHDOG HAS TO ASK THE OVERLAY
#
# `hscc node pause` parks one node on purpose (first real use: giving a worker
# GPU to a training run) and touches no cluster setting — so from the
# watchdog's seat the serving layer simply stops answering, which is exactly
# what a real fault looks like. Without this seam the 30 s tick would
# (a) append a failure entry to WATCHDOG_BLOCK_FILE, (b) after three such ticks
# latch PIPELINE BLOCKED and send a critical desktop notification for a node the
# operator deliberately parked, and (c) call restart_vllm() — relaunching the
# parked model on top of whatever is now using that GPU. (c) is the one that
# destroys someone's training run, and it is also the reason the guard sits in
# TWO places: pipeline_watchdog is not the only caller of restart_vllm —
# trigger.fire_trigger_action (trigger.py) calls restart_vllm_fn() straight
# from the 15 s trigger loop, so a watchdog-only guard would leave that door
# open.
#
# ASK `covering`, NEVER `paused`
#
# node_pauses.paused(host) is host-keyed: a pause issued against one node of a
# tensor-parallel span lists the rest of the span only in that record's
# span_nodes. A seam that asked paused() would happily relaunch the *other*
# node of the unit the operator stopped as one thing. covering(host) follows
# span_nodes, which is what the parent module's docstring pins for every skip
# seam; test_span_sibling_node_pause_skips_the_heal is this file's half of that
# pin and goes red the moment someone swaps covering() for paused().
#
# WHICH NODE — and why this is not "skip the watchdog whenever anything is
# paused"
#
# The only node this pass can heal is serving.PRIMARY_NODE — the node
# restart_vllm() stops and relaunches. That is the node we ask about. A pause
# somewhere else in the fleet must NOT disarm the breaker: a gateway that dies
# for a real reason while an unrelated node is parked still has to latch and
# still has to page. Over-suppression would be the same class of bug as the
# fail-open liveness checks this package keeps removing.
#
# FAIL-OPEN DIRECTION
#
# node_pauses.load() returns "no pauses" (loudly WARNed) for a missing,
# unreadable or malformed overlay, and this seam inherits that: a broken
# overlay file must never become a reason the fleet stops healing itself. The
# fail-open half is pinned here so a later "harden it" edit cannot quietly
# invert it, and the WARN itself is node_pauses' own contract.
def _pause_covering_heal_target(directory=None):
    """The pause entry that parks the node this pass heals, or ``None``.

    ``directory`` is the node_pauses overlay-root seam — the only relocation
    seam that module has, and the reason this takes a parameter instead of
    reading an env var: the daemon (reader) and the CLI (writer) are different
    processes, so a root that is threaded through is a root both sides can
    agree on. ``None`` means the default ``~/.hscc``.
    """
    return node_pauses.covering(serving.PRIMARY_NODE, directory=directory)


def _pause_label(entry):
    """``" (reason)"`` for a pause entry, "" when it carries no reason."""
    reason = (entry or {}).get("reason") or ""
    return f" ({reason})" if reason else ""


def _registered_serving_unit(node, port):
    """The serving.json unit owning (node, port), or None when unregistered.

    serving.json IS the unit registry: `hscc cluster up` (fleet_up_plan) builds
    its whole launch plan from these units and `cluster down` stops exactly
    them — so a registered unit is cluster-up's EXCLUSIVE launch surface. The
    first orchestrator/unit whose own ``port`` matches wins; an orchestrator
    without an explicit unit port falls back to the serving-level port, then
    the VLLM_PORT default (the same precedence serving.orchestrator_endpoint
    uses, so the lookup cannot disagree with the endpoint the fleet advertises).
    """
    try:
        data = serving.load_serving()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        top_port = int(data.get("port") or serving.VLLM_PORT)
    except (TypeError, ValueError):
        top_port = serving.VLLM_PORT
    for u in (data.get("units") or []):
        if not isinstance(u, dict):
            continue
        if node not in (u.get("nodes") or []):
            continue
        try:
            uport = int(u.get("port") or top_port)
        except (TypeError, ValueError):
            uport = top_port
        if uport == port:
            return u
    return None


def _engine_serves(node, port, timeout):
    """True when the unit on (node, port) actually SERVES.

    THE same streaming probe engine-wedge uses — imported by NAME at call time
    (health does the same lazy dance against lifecycle at import, so a
    module-level import would deadlock on the cycle). A unit whose served model
    cannot be listed falls back to the probe's documented "x" placeholder.

    MEDIA EXCEPTION (F3, t_f0f93e87): when the serving.json unit owning this
    (node, port) declares ``kind: image|video``, the chat-stream probe is
    meaningless against a diffusion port and would report a healthy relaunch
    as a hollow one forever. A media unit is verified SERVED by the same
    reachability probe the engine_wedge media branch uses: GET /v1/models.
    """
    try:
        from .health import _probe_unit_generation, _probe_unit_models
    except ImportError:  # pragma: no cover — defensive, package imports cleanly
        return False
    unit = _registered_serving_unit(node, port)
    if unit is not None and (unit.get("kind") or "chat") in ("image", "video"):
        return bool(_probe_unit_models(node, port, timeout=timeout).get("ok"))
    res = _probe_unit_generation(node, port, timeout=timeout) or {}
    return bool(res.get("ok"))


def _verify_serves(node, port, probe_fn=None, timeout=None,
                   deadline_fn=None, sleep_fn=None):
    """Poll until the freshly-launched unit actually SERVES, or the budget ends.

    Returns True (serving — verified), False (deadline reached — hollow launch)
    or None (verification impossible: no probe available). False must never be
    counted as a successful restart; that gate is the whole point (rule 4).
    """
    timeout = VLLM_SERVE_VERIFY_TIMEOUT_S if timeout is None else float(timeout)
    if probe_fn is None:
        probe_fn = _engine_serves
    if deadline_fn is None:
        deadline_fn = lambda: time.monotonic() + timeout
    if sleep_fn is None:
        sleep_fn = time.sleep
    deadline = deadline_fn()
    while True:
        # Probe FIRST, even on a zero budget: a zero timeout means "one try,
        # no retrying", not "never look" (tests + degraded fast-fail).
        try:
            if probe_fn(node, port, timeout=max(1.0, VLLM_SERVE_VERIFY_INTERVAL_S)):
                return True
        except Exception as e:
            log(f"Watchdog: serve probe error for {node}:{port}: {e}", "WARN")
        if time.monotonic() >= deadline:
            return False
        sleep_fn(VLLM_SERVE_VERIFY_INTERVAL_S)


def _record_launch_verdict(block, verified, now_wall=None):
    """Fold a post-launch verification into the breaker block + decide the alarm.

    The counter was already incremented BEFORE the attempt, so an attempt is
    never lost — but an UNVERIFIED launch must not read as a success: it keeps
    `last_restart_verified` False and, after WATCHDOG_VERIFY_ALARM_AFTER
    consecutive unverified attempts, the caller alarms the operator ("hollow
    success" was invisible for ~7h in the 2026-10-18 incident). A verified
    launch resets the streak. Returns (verified_bool, alarm_bool).
    """
    now_wall = time.monotonic() if now_wall is None else now_wall
    block["last_restart_verified"] = bool(verified)
    block["last_restart_checked_at"] = now_wall
    if verified:
        block["unverified_restarts"] = 0
        return True, False
    streak = int(block.get("unverified_restarts", 0)) + 1
    block["unverified_restarts"] = streak
    return False, streak >= WATCHDOG_VERIFY_ALARM_AFTER


def restart_vllm(verify_fn=None, pause_directory=None):
    """Restart vLLM via sparkrun — never a paused node, TARGET'd stop, refuse
    cluster-up-owned units, abort on stop failure, verify the launch before
    calling it success.

    t_b72dce57 (the 2026-10-18 01:38 race) rewrote this function's contract;
    every rule below was separately violated in production:

      0. A node the operator parked with ``hscc node pause`` is NEVER
         relaunched (t_4ecbd9d0). This rule is checked here, at the single
         mutating relaunch surface, and NOT only in the watchdog, because
         restart_vllm has a second, independent caller —
         ``trigger.fire_trigger_action`` (trigger.py) calls it straight from
         the 15 s trigger loop. Guarding only the watchdog would leave that
         caller free to resurrect a paused unit, which is the one outcome the
         pause feature exists to make impossible.

      1. The heal lease (heal_lease.py — the SAME durable single-flight lease
         the proxy relaunch deferred on at 01:38:34) is consulted FIRST: while
         any repair is in flight this returns ``deferred`` and touches nothing.
         The watchdog fired its stop+launch 10 s after that WARN.
      2. ``sparkrun stop <TARGET>`` + launch is stop-then-launch — i.e. an
         independent restart — of a unit `hscc cluster up` owns (every unit
         registered in serving.json). That is refused outright: the correct
         relaunch surface is `hscc cluster up`, whose job (03fae933, with the
         served_model_name aliases) is what the watchdog raced.
      3. The stop MUST carry an explicit TARGET; a stop that fails ABORTS the
         restart. The old code logged "Error: Must specify TARGET or --all"
         and launched anyway, producing a second, hollow job on the port.
      4. A launch is only "success" when the unit actually serves: the same
         streaming probe engine-wedge uses gates the result. sparkrun's rc=0
         only means the container was created (rule 4).

    ``verify_fn(node, port, timeout)`` is injectable for tests/sandboxes.
    ``pause_directory`` is the node_pauses overlay-root seam for rule 0 — the
    same ``directory=`` seam every other node_pauses read takes, so a sandbox
    can point the guard at a temp overlay instead of the operator's
    ``~/.hscc/node_pauses.json``. ``None`` is the default root.
    """
    from . import heal_lease
    from .serving import VLLM_START_CMD

    result = {"ok": False, "output": "", "deferred": False, "refused": False,
              "paused": False, "stop_failed": False, "verified": None,
              "registered_unit": None}

    node = serving.PRIMARY_NODE

    # Rule 0 — the pause overlay, read BEFORE the lease and before anything
    # that could touch a unit: a skip must not even take a heal lease, because
    # taking one advertises "a repair is in flight" to every other repair path
    # for a repair we have decided not to perform. The read itself can only
    # fail OPEN (node_pauses returns "no pauses" and WARNs on a bad file), so
    # a corrupt overlay never freezes the fleet's ability to heal itself.
    pause = _pause_covering_heal_target(pause_directory)
    if pause is not None:
        msg = (f"vLLM restart skipped: {node} is paused{_pause_label(pause)} — "
               f"a paused node is not a fault and is never relaunched behind "
               f"the operator's back (no lease taken, no stop issued, no "
               f"launch)")
        log(f"Restarting vLLM via sparkrun: {msg}", "WARN")
        result.update(paused=True, output=msg)
        return result

    # Rule 1 — the heal lease. Held => log the deferral, touch nothing.
    held = heal_lease.read_lease()
    if held is not None:
        msg = (f"vLLM restart deferred — heal in progress: "
               f"{heal_lease.describe(held)}")
        log(f"Restarting vLLM via sparkrun: {msg}", "WARN")
        result.update(deferred=True, output=msg)
        return result

    port = serving.VLLM_PORT

    # Rules 2+3 resolve the stop target: the unit's recipe (same source as
    # VLLM_START_CMD's). A registered unit short-circuits — its target is only
    # resolved so the refusal log names the exact stop the watchdog is NOT
    # allowed to issue.
    recipe = ""
    try:
        cmd_recipe = VLLM_START_CMD[2]
        recipe = os.path.expanduser(cmd_recipe) if cmd_recipe else ""
    except (IndexError, TypeError):
        recipe = ""
    unit = _registered_serving_unit(node, port)
    # The stop mirrors VLLM_START_CMD — the exact argv this restart launches —
    # rather than re-deriving a target by hand (t_8ad06a53). sparkrun's `stop`
    # matches a workload by the INTENT HASH it recomputes from the recipe plus
    # --port/--served-model-name/--tp, so a stop that omits a flag the launch
    # passed matches NOTHING and answers "No running workload matches intent
    # …"; rule 3 then aborts the restart (and the pause verb, which shares the
    # builder, used to call that failure a stop). The flags are read back out of
    # the start argv, so start and stop cannot drift apart here either.
    stop_cmd = serving.vllm_stop_cmd(
        node=node, recipe=recipe,
        **serving.stop_flags_from_run_argv(VLLM_START_CMD))

    if unit is not None:
        msg = (f"vLLM restart refused: {node}:{port} is registered unit "
               f"{unit.get('id') or '?'} ({unit.get('role') or '?'}) — owned by "
               f"`hscc cluster up`; watchdog never launches cluster-up-owned "
               f"units (no stop issued: {stop_cmd or ['<no target — abort>']})")
        log(msg, "WARN")
        result.update(refused=True, output=msg, registered_unit=unit.get("id"))
        return result

    if stop_cmd is None:
        # Rule 3 without ever issuing the broken argv: no explicit TARGET can
        # be resolved, so there is nothing safe to stop — abort.
        msg = ("vLLM restart aborted: no explicit stop TARGET "
               "(no recipe in serving.json/cluster config); refusing "
               "'Must specify TARGET or --all' no-op stop")
        log(msg, "WARN")
        result.update(stop_failed=True, output=msg)
        return result

    # The lease is what makes stop-then-launch a *repair*, not a second launch
    # racing another repair: take it before the first mutating step and hold it
    # through verification, so engine-wedge recovery / auto-heal / proxy
    # relaunch back off against THIS restart exactly as they do against each
    # other. If a repair started between the check above and here, back off.
    lease_ok, holder = heal_lease.acquire("vllm-auto-restart", f"{node}:{port}")
    if not lease_ok:
        msg = (f"vLLM restart deferred — heal in progress: "
               f"{heal_lease.describe(holder)}")
        log(msg, "WARN")
        result.update(deferred=True, output=msg)
        return result
    try:
        log("Restarting vLLM via sparkrun...")
        try:
            # Rule 3 — the TARGET'd stop; a failed stop ABORTS. No stop means
            # no launch: launching onto a port the stop could not clear is
            # precisely the hollow duplicate job of the incident.
            stop_result = run_cmd(stop_cmd, timeout=30)
            if stop_result.get("ok"):
                log("vLLM stopped")
            else:
                msg = (f"vLLM stop failed ({' '.join(stop_cmd)}): "
                       f"{stop_result.get('output', '')} — aborting restart, "
                       f"no launch attempted")
                log(msg, "WARN")
                result.update(stop_failed=True, output=msg)
                return result

            start_result = run_cmd(VLLM_START_CMD, timeout=30)
            if not start_result.get("ok"):
                msg = f"vLLM start failed: {start_result.get('output', '')}"
                log(f"vLLM restart: failed — {msg}", "WARN")
                result.update(output=msg)
                return result

            # Rule 4 — rc=0 only proves the container was CREATED. Verify it
            # serves before anyone may call this a success.
            verified = _verify_serves(node, port, probe_fn=verify_fn)
            if verified:
                log(f"vLLM restart: success (unit serving on {node}:{port})")
                result.update(ok=True, verified=True,
                              output=start_result.get("output", ""))
            elif verified is None:
                msg = (f"vLLM launched on {node}:{port} but serve verification "
                       f"unavailable — not counted as success")
                log(msg, "WARN")
                result.update(output=msg)
            else:
                msg = (f"vLLM launched on {node}:{port} but never served "
                       f"(hollow launch) — not counted as success")
                log(msg, "WARN")
                result.update(verified=False, output=msg)
            return result
        except Exception as e:
            log(f"vLLM restart exception: {e}", "ERROR")
            result.update(output=str(e))
            return result
    finally:
        heal_lease.release("vllm-auto-restart")


def _dgx_signal_max_age():
    """Seconds a published DGX verdict may be called current by the watchdog.

    Derived from the SOT cadence (`PERIODIC_INTERVALS["dgx"]`), not a new
    literal — the same rule that keeps `hscc verify` from crying wolf on a
    healthy-but-slow stream: two full cadences plus a sweep's worth of slack.
    A sweep legitimately runs long (the 2026-10-31 episode had a 157.85 s one),
    so this is deliberately looser than the cadence itself.
    """
    from .daemon_ops import PERIODIC_INTERVALS
    return 2 * PERIODIC_INTERVALS.get("dgx", 60) + 30


def dgx_verdict_serving_ok():
    """The watchdog's default DGX signal: the published verdict, no shell-out.

    Returns the `serving_ok` value `check_dgx` returned when the dgx stream last
    ran it — the identical value the previous `check_dgx_fn = check_dgx` default
    produced, so every downstream branch (success reset, restart grace, failure
    count, block) sees exactly what it saw before. Costs one dict read.

    A MISSING verdict (the dgx stream has not completed a check in this process
    yet — the first ~60 s after daemon start, where the two threads race) is
    returned as `None`, the honest UNKNOWN signal, and it is the CALLER's job to
    fork on it — see the `dgx_ok is None` branch in pipeline_watchdog. Coercing
    it to a bool here is what would lose the distinction between "the fleet is
    down" and "nobody has looked yet".

    A STALE verdict (older than the cadence-derived window) is returned as-is
    with a WARN naming the age — carrying the last fact rather than inventing a
    failure. See `dgx_verdict`'s docstring for why staleness is not failure; the
    stream's liveness owner is verify's per-stream staleness rule, which goes
    RED on a dark dgx stream.
    """
    from .health import dgx_verdict

    verdict = dgx_verdict(max_age_s=_dgx_signal_max_age())
    if verdict is None:
        return None
    if verdict["stale"]:
        log(f"Watchdog: DGX verdict is {verdict['age_s']:.0f}s old (dgx stream "
            f"behind or dead) — carrying the last verdict rather than failing "
            f"on staleness; hscc verify flags the stream if it stays dark",
            "WARN")
    return verdict["serving_ok"]


def pipeline_watchdog(check_dgx_fn=None, check_gateway_fn=None,
                      restart_vllm_fn=None, send_macos_notification_fn=None,
                      pause_directory=None):
    """Watchdog cycle — one per watchdog tick (cadence =
    ``PERIODIC_INTERVALS["watchdog"]``, the SOT since GAP-B-6): check
    DGX+gateway, auto-restart vLLM, block on 3 failures.

    ``check_dgx_fn`` is a TEST seam only. It no longer defaults to
    ``health.check_dgx`` (proxy-stall c8-3): the default DGX signal is
    ``health.dgx_verdict``, the verdict the dgx stream published the last time
    IT ran the check. This cycle ticks every 30 s and ``check_dgx`` costs up to
    ~40 s of SSH + sparkrun sweeps, so calling it here multiplied the exact
    shell-out the daemon was already drowning in — see _DGX_VERDICT in health.py
    for the full reason, including why the dgx STATE FILE was not used instead
    (its ``ok`` is ``publish_ok``, a different value from the ``serving_ok``
    this cycle consumes).

    ``pause_directory`` (t_4ecbd9d0) is the node_pauses overlay-root seam this
    cycle consults before it decides anything is broken. ``None`` — what the
    daemon loop and ``hscc check`` pass — is the real ``~/.hscc``, where the
    CLI writes the pause.
    """
    from .health import check_gateway
    from .desktop import send_macos_notification
    from .state import write_state

    if not check_dgx_fn:
        # No shell-out: read the verdict the dgx stream published.
        check_dgx_fn = dgx_verdict_serving_ok
    if not check_gateway_fn:
        check_gateway_fn = check_gateway
    if not restart_vllm_fn:
        # Thread the overlay root into the real relaunch surface as well: a
        # sandbox that pointed the seam at a temp overlay must not end up with
        # a skip decided against the temp file and a relaunch that then reads
        # the DEFAULT root (t_4ecbd9d0).
        def _restart_with_pause_seam():
            return restart_vllm(pause_directory=pause_directory)
        restart_vllm_fn = _restart_with_pause_seam
    if not send_macos_notification_fn:
        send_macos_notification_fn = send_macos_notification

    log("Running PipelineWatchdog")

    block = load_watchdog_block()

    # Intentional-autodown fork (§5, C2): ``autodown.classify()`` is the single
    # decision-table for the serving layer; the watchdog consults its verdict
    # instead of re-deriving the rule. While an intentional autodown is in
    # effect the orchestrator unit is DOWN BY DESIGN — the watchdog must never
    # resurrect it (that is exactly the C2 mid-teardown-resurrection class this
    # file historically got wrong). Keepalive/other units are supervised by the
    # separate check_workers thread (health.py:791) which is intentionally NOT
    # here — so "don't resurrect the orchestrator" is NOT "do nothing".
    intentional = block.get("intentional") == "autodown"

    # If currently blocked, stay backed off until the backoff window elapses,
    # then auto-clear and resume — instead of giving up permanently. This makes
    # the breaker a backoff, not a dead-end: a transient outage self-heals once
    # the cluster recovers, with retries merely slowed while it's down.
    if block.get("blocked"):
        blocked_at = block.get("blocked_at")
        elapsed_ok = False
        if blocked_at:
            try:
                ba = datetime.datetime.fromisoformat(blocked_at).replace(
                    tzinfo=datetime.timezone.utc)
                elapsed_ok = datetime.datetime.now(datetime.timezone.utc) >= \
                    ba + datetime.timedelta(minutes=WATCHDOG_BACKOFF_MINUTES)
            except (ValueError, TypeError):
                elapsed_ok = True  # unparseable timestamp — don't latch forever
        if not elapsed_ok:
            log("Watchdog: backing off (blocked), will retry after cooldown")
            # Intentional-autodown gate on the STATE WRITE (§5 C2): a backoff
            # caused by an INTENTIONAL autodown must NOT write the watchdog
            # stream unhealthy-and-untagged, or `hscc verify` reads a RED fleet
            # during a deliberate power-save. Carry the same `intentional ==
            # "autodown"` marker the reader (verify.check_daemon_streams)
            # requires to excuse a down stream — writer and reader agree. A
            # backoff for any OTHER reason (a real circuit-breaker latch) still
            # writes plain ok:False and still fails verify — never suppressing
            # genuine faults. `intentional` was derived from the block at the
            # top of this fork (line 219).
            if intentional:
                write_state("watchdog", {
                    "ok": False, "blocked": True, "reason": block.get("reason", ""),
                    "intentional": "autodown",
                    "auto_restart_count": block.get("auto_restart_count", 0),
                    "last_check": now_iso(),
                    "message": f"Backing off (intentional autodown): "
                               f"{block.get('reason', '')}",
                })
            else:
                write_state("watchdog", {
                    "ok": False, "blocked": True, "reason": block.get("reason", ""),
                    "auto_restart_count": block.get("auto_restart_count", 0),
                    "last_check": now_iso(),
                    "message": f"Backing off: {block.get('reason', '')}",
                })
            return False
        # Backoff elapsed — clear the breaker and resume checking this cycle.
        if intentional:
            # Intentional autodown owns the block lifecycle: autoup clears it
            # after readiness (or autodown.disable releases it). Never let the
            # watchdog's backoff-elapsed path clear it, or the very next tick
            # would resurrect a deliberately-down orchestrator. The block stays
            # latched; keepalive supervision (check_workers) is unaffected.
            log("Watchdog: intentional autodown in effect — block NOT cleared, "
                "orchestrator left down")
            write_state("watchdog", {
                "ok": False, "blocked": True, "reason": block.get("reason", ""),
                "intentional": "autodown",
                "auto_restart_count": block.get("auto_restart_count", 0),
                "last_check": now_iso(),
                "message": f"Intentional autodown: {block.get('reason', '')}",
            })
            return False
        log("Watchdog: backoff elapsed, clearing block and resuming checks")
        block["blocked"] = False
        block["failures"] = []
        block.pop("blocked_at", None)
        block.pop("reason", None)
        save_watchdog_block(block)

    # Run DGX + gateway checks
    dgx_ok = check_dgx_fn()
    gw_ok = check_gateway_fn()

    # DGX UNKNOWN fork (proxy-stall c8-3). `dgx_ok is None` means there is no
    # verdict to read at all — the dgx stream has not completed a check in this
    # process yet, i.e. the race in the first ~60 s after daemon start where
    # this 30 s loop ticks before the 60 s dgx thread finishes its first run.
    # UNKNOWN must not be folded into either bool, and the asymmetry is what
    # makes this fork necessary:
    #   - folding None into False would count a startup tick as a FULL pipeline
    #     failure — an immediate vLLM stop/relaunch, and after three such ticks
    #     (90 s, before dgx has likely ever run) a pipeline block plus a critical
    #     desktop notification. The old code could not do that: it computed a
    #     real DGX verdict itself. A fix must not give the watchdog a failure it
    #     has no evidence for.
    #   - folding None into True unconditionally would swallow a GENUINE
    #     gateway failure into a fake "healthy" stamp (dgx True + gw False is a
    #     counted failure; pretending dgx True here would erase it if anyone
    #     later "simplified" the count) — so the gateway leg still decides.
    # gw healthy + dgx unknown => honest no-failure tick: stamp the stream (so
    # the watchdog file stays fresh and verify cannot call THIS stream stale),
    # carry dgx: None — the file says it does not know — and return True.
    # gw failed + dgx unknown => a real failure is still a failure: fall
    # through to the existing failure path below with the None preserved in the
    # entry, where `not f.get("dgx", True)` counts it via the gateway leg, which
    # is the leg that actually answered.
    if dgx_ok is None:
        if gw_ok:
            # Deviation recorded for the reviewer, deliberate and bounded to the
            # <=60 s startup window: with an intentional autodown in effect the
            # old code reached here with a real dgx_ok=False and stamped
            # ok:False + intentional:"autodown". This path stamps ok:True with
            # "no DGX evidence" instead, because there is genuinely no evidence
            # that the deliberately-down layer is down. Both are safe for
            # `hscc verify` — §5 C2's RED alarm fires on ok:False WITHOUT the
            # intentional tag, and ok:True can never be read as a RED fleet
            # during a deliberate power-save. Noting it rather than hiding it:
            # a stricter stamp would be ok:False + the intentional marker, which
            # would re-introduce "failure without evidence" the fork exists to
            # avoid. Left as a follow-up question, not silently resolved here.
            log("Watchdog: DGX verdict unavailable (dgx stream has not "
                "published a check in this process yet) — gateway leg healthy, "
                "no DGX evidence either way; not counting this tick as a "
                "failure and not restarting vLLM blind", "WARN")
            write_state("watchdog", {
                "ok": True,
                "blocked": False,
                "dgx": None,            # UNKNOWN, honestly stamped
                "gateway": gw_ok,
                "last_check": now_iso(),
                "message": "Gateway healthy — DGX verdict not yet published "
                           "(dgx stream startup race); no failure detected",
                "auto_restart_count": block.get("auto_restart_count", 0),
            })
            return True
        log("Watchdog: gateway leg FAILED while the DGX verdict is still "
            "unavailable (dgx stream has not published yet) — counting the "
            "gateway failure; DGX stays UNKNOWN in the record", "WARN")

    if dgx_ok and gw_ok:
        # Success — reset failure history if within window
        success_entry = {"timestamp": now_iso(), "dgx": True, "gateway": True}
        failures = block.get("failures", [])
        failures.append(success_entry)
        block["failures"] = cleanup_old_failures(failures, window_minutes=10)
        block["failed_count"] = 0
        block.pop("restart_cooldown_until", None)  # model loaded — end grace period
        save_watchdog_block(block)
        write_state("watchdog", {
            "ok": True,
            "blocked": False,
            "dgx": dgx_ok,
            "gateway": gw_ok,
            "last_check": now_iso(),
            "message": "Pipeline healthy",
            "auto_restart_count": block.get("auto_restart_count", 0),
        })
        log("Watchdog: pipeline healthy")
        return True

    # ── Node-pause skip (t_4ecbd9d0) — the seam, placed HERE on purpose ────
    #
    # Everything below this line is the fault machinery: append a failure entry
    # to WATCHDOG_BLOCK_FILE (the breaker's memory), escalate at 3-in-10min to
    # PIPELINE BLOCKED with a critical desktop notification, and stop+relaunch
    # the unit. A node the operator parked with `hscc node pause` must reach
    # none of it, so the skip sits BEFORE the failure entry is appended. The
    # intentional-autodown path below gets away with appending and then not
    # saving the entry; that works only because it has no later save in the
    # same tick. Here the entry must never exist at all: "no heal strike
    # recorded" is about the block file, and a strike that lives in the tick's
    # own dict is one bad `save_watchdog_block` away from being real.
    #
    # This is also why the guard is not merely "restart_vllm refuses": a
    # refusal inside the restart returns to the code above, which would still
    # count the tick as a fault and page the operator for a parked node. Both
    # guards exist and they cover different mistakes — this one covers the
    # bookkeeping, restart_vllm's rule 0 covers any caller that never came
    # through here (trigger.py).
    #
    # The stamp keeps the stream truthful (`ok: False` — the serving layer
    # really is not answering) and says WHY, in the shape the intentional
    # markers already use: the writer records reality plus its own reason
    # marker, and the READER (verify's rows, `hscc status`) decides whether to
    # excuse it. Those reader keys are published here so they are decided once:
    # `paused` (True), `paused_node`, `paused_reason`, `paused_since`. What
    # this tick does NOT do is notify — "paused" is not a fault, so it is not
    # allowed to page anyone or to latch the breaker.
    pause = _pause_covering_heal_target(pause_directory)
    if pause is not None:
        node = serving.PRIMARY_NODE
        log(f"Watchdog: {node} is paused{_pause_label(pause)} — skipping "
            f"auto-heal, not counting this tick as a fault (no heal strike, "
            f"no restart, no alert)", "WARN")
        write_state("watchdog", {
            "ok": False,
            "blocked": False,
            "dgx": dgx_ok,
            "gateway": gw_ok,
            "auto_restart": False,
            "auto_restart_skipped": "node_paused",
            "paused": True,
            "paused_node": node,
            "paused_reason": pause.get("reason") or "",
            "paused_since": pause.get("since"),
            "last_check": now_iso(),
            "auto_restart_count": block.get("auto_restart_count", 0),
            "message": (f"Node {node} paused{_pause_label(pause)} — auto-heal "
                        f"skipped; serving layer down by design, not counted "
                        f"as a fault"),
        })
        # False, not True: this return value's documented contract is "healthy
        # only when BOTH legs passed", and both legs did not. The stream says
        # what the pause means; the bool says the pipeline is not serving —
        # which is also what `hscc check watchdog` must print.
        return False

    # Failure detected. If a restart is still within its load-grace window, the
    # model is legitimately loading — don't count this toward the breaker.
    cooldown_until = block.get("restart_cooldown_until")
    if cooldown_until and now_iso() < cooldown_until:
        write_state("watchdog", {
            "ok": False,
            "blocked": False,
            "dgx": dgx_ok,
            "gateway": gw_ok,
            "last_check": now_iso(),
            "auto_restart_count": block.get("auto_restart_count", 0),
            "message": f"vLLM restarting — model loading (grace until {cooldown_until})",
        })
        log(f"Watchdog: in restart grace window until {cooldown_until}, model still loading — not counting failure")
        return False

    # Failure — record it
    failure_entry = {"timestamp": now_iso(), "dgx": dgx_ok, "gateway": gw_ok}
    failures = block.get("failures", [])
    failures.append(failure_entry)
    block["failures"] = cleanup_old_failures(failures, window_minutes=10)
    block["failed_count"] = len(block["failures"])

    # Count recent failures. THIS IS A TIME WINDOW, NOT A STREAK — and that is
    # the intended policy (t_49013b1b, DECIDE FIRST). `cleanup_old_failures()`
    # prunes purely by timestamp and the success path below appends a success
    # entry + resets `failed_count` WITHOUT removing failure entries, so a
    # failure still inside the 10-minute window keeps counting even when the
    # pipeline recovered in between. A flapping pipeline therefore escalates on
    # 3 faults-in-10-min rather than needing 3 back-to-back ticks. Probed on
    # main @ 9bfe6779: DGX fail, fail, HEALTHY, fail -> blocked.
    #
    # Why the window is right and the old word was wrong: (a) every canonical
    # description of this breaker says a window, never a streak — this
    # function's own docstring ("block on 3 failures"), the 2.14.0 changelog
    # ("the 3-failures-in-10min pipeline breaker") and the `len(recent) >= 3`
    # gate itself; (b) the escalation is a backoff, not a dead-end (see
    # WATCHDOG_BACKOFF_MINUTES — the block auto-clears), so the cost of
    # escalating on a flapping-but-self-healing pipeline is one notification
    # plus 10 quiet minutes, while requiring a true streak would let a gateway
    # that dies for 30 s every 40 s stay un-escalated indefinitely; (c) the
    # windowed counter escalated correctly on a real 9.5 h outage
    # (docs/audits/false-fail-streams-t_3fe0cd05.md — "Restarts: 122").
    #
    # The only thing that was wrong is the WORD "consecutive" in the reason
    # below, which reached the desktop notification and `hscc status` and
    # claimed a streak the counter never required. Pinned by
    # hscc_daemon/tests/test_watchdog_breaker_window_not_streak_49013b1b.py.
    # Both legs share this ONE counter — a reset rule change must move the DGX
    # leg and the gateway leg together, never one leg alone.
    recent = [f for f in block["failures"] if not f.get("dgx", True) or not f.get("gateway", True)]

    if len(recent) >= 3:
        # BLOCK — don't do more checks or restarts
        block["blocked"] = True
        block["blocked_at"] = now_iso()
        # The reason text reaches the desktop notification and
        # `hscc status`/verify. dgx_ok can be None (UNKNOWN — the dgx leg never
        # answered) now that the watchdog can tick without a DGX verdict, and
        # printing FAIL for a leg that never reported is a lie about a second
        # component; the block here is justified by the gateway leg alone.
        def _verdict_label(v):
            return "UNKNOWN" if v is None else ("OK" if v else "FAIL")
        reason = (f"{len(recent)} failures within 10min: "
                  f"DGX={_verdict_label(dgx_ok)} GW={_verdict_label(gw_ok)}")
        block["reason"] = reason
        log(f"Watchdog: BLOCKING pipeline — {reason}")
        save_watchdog_block(block)
        write_state("watchdog", {
            "ok": False,
            "blocked": True,
            "reason": reason,
            "last_check": now_iso(),
            "message": "PIPELINE BLOCKED — manual intervention required",
            "auto_restart_count": block.get("auto_restart_count", 0),
        })
        # Send desktop notification
        send_macos_notification_fn(
            "HSCC Pipeline Blocked",
            reason,
            priority="critical",
        )
        return False

    # 1-2 failures — try auto-restart vLLM via its sparkrun recipe.
    # Skipped while an intentional autodown is in effect (§5): the orchestrator
    # is down by design, so restarting it would resurrect a layer autodown
    # deliberately stopped — independent of whether the block is still latched.
    if dgx_ok is False and not intentional:
        # `is False`, not `not dgx_ok`: with the verdict cache dgx_ok can be
        # None (UNKNOWN), and `not None` is True — that would restart vLLM on a
        # gateway-only failure, which the old code never did (dgx_ok was always
        # a bool there, so `not dgx_ok` meant a REAL DGX failure). The restart
        # targets the serving layer; a leg that never answered must never
        # justify a stop/relaunch. Unknown now behaves like "DGX fine": the
        # else-branch below stamps the degraded state without acting.
        # t_b72dce57 rule 1 — the ATTEMPT itself is deferred while a heal is in
        # flight, not merely its notification. The incident: engine-wedge
        # recovery held the heal lease (it stopped 'orch' at 01:38:33 and
        # relaunched it via `hscc cluster up` at 01:38:40); the proxy stream
        # honoured that lease and deferred at 01:38:34; this watchdog ignored
        # it 10s later, stopped nothing (TARGET error) and launched a hollow
        # duplicate at 01:39:09. So the lease is checked HERE, before any
        # attempt — the same deferral machinery (heal_lease.read_lease), never
        # a second lock. While held: log + state the deferral, NO attempt, NO
        # counter increment, NO success/failed log, NO alarm notification.
        from . import heal_lease
        held = heal_lease.read_lease()
        if held is not None:
            deferral = (f"vLLM auto-restart deferred — heal in progress: "
                        f"{heal_lease.describe(held)}")
            log(f"Watchdog: {deferral}", "WARN")
            write_state("watchdog", {
                "ok": False,
                "blocked": False,
                "dgx": dgx_ok,
                "gateway": gw_ok,
                "auto_restart": False,
                "auto_restart_deferred": True,
                "heal_in_progress": heal_lease.describe(held),
                "auto_restart_count": block.get("auto_restart_count", 0),
                "last_check": now_iso(),
                "message": deferral,
            })
            return False
        # Attempt (rules 2-4 enforced inside restart_vllm, which is also where
        # the TARGET'd stop + registered-unit refusal live). The lifetime
        # counter advances ONLY on a VERIFIED serving restart (rule 4): the
        # incident's "#270: success" was a hollow launch that served nothing
        # for ~7h, so an unverified attempt must never consume a counter slot.
        # `unverified_restarts` is the streak that drives the hollow-launch
        # alarm; refusals/deferrals/stop-aborts make no launch and so neither
        # count nor reset anything.
        log("Watchdog: attempting vLLM auto-restart via sparkrun")
        restart_result = restart_vllm_fn() or {}
        restart_ok = bool(restart_result.get("ok"))
        refused = bool(restart_result.get("refused"))
        deferred_by_restart = bool(restart_result.get("deferred"))
        stop_failed = bool(restart_result.get("stop_failed"))
        # Rule 0 can fire even on this path: the tick's own skip decision and
        # restart_vllm's read are two reads, and the operator is allowed to
        # pause the node in between. That is a legitimate narrow race, and the
        # outcome it must produce is "paused" — a no-launch outcome, exactly
        # like a refusal or a deferral: no launch happened, so nothing may be
        # folded into the hollow-launch streak and nothing may page.
        paused_by_restart = bool(restart_result.get("paused"))
        outcome = ("success" if restart_ok else
                   "deferred" if deferred_by_restart else
                   "paused" if paused_by_restart else
                   "refused" if refused else
                   "stop-failed" if stop_failed else "hollow" if
                   restart_result.get("verified") is False else "failed")
        count = block.get("auto_restart_count", 0)
        verified = None
        alarm = False
        if restart_ok:
            count += 1
            block["auto_restart_count"] = count
            # Load-grace window ONLY on a verified serving restart (rule 4).
            block["restart_cooldown_until"] = (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(minutes=VLLM_LOAD_GRACE_MINUTES)
            ).isoformat()
            verified = True
        if not (deferred_by_restart or refused or stop_failed or
                paused_by_restart):
            # A launch happened (success or hollow/failed) — fold the verdict
            # in and decide whether the hollow-launch alarm must fire.
            verified, alarm = _record_launch_verdict(block, restart_ok)
        block["last_restart"] = now_iso()
        save_watchdog_block(block)
        write_state("watchdog", {
            "ok": False,
            "blocked": False,
            "dgx": dgx_ok,
            "gateway": gw_ok,
            "auto_restart": True,
            "restart_result": restart_ok,
            "restart_verified": verified,
            "restart_refused": refused,
            "restart_deferred": deferred_by_restart,
            "restart_stop_failed": stop_failed,
            "restart_output": restart_result.get("output", "")[:200],
            "auto_restart_count": count,
            "last_check": now_iso(),
            "message": (f"Auto-restart #{count}: success" if restart_ok
                        else f"Auto-restart attempt: {outcome}"),
        })
        if not deferred_by_restart and not refused and not paused_by_restart:
            # A real attempt happened: log + notify its REAL outcome — a
            # hollow launch is never logged "success", and a streak of them
            # escalates to the critical alarm (rule 4).
            if restart_ok:
                log(f"Watchdog: vLLM auto-restart #{count}: success")
            else:
                # Keep the `#N: failed` shape hscc-api/routes_history.py
                # greps for; N is the display attempt-number, and the text
                # says plainly that the lifetime counter did NOT move.
                log(f"Watchdog: vLLM auto-restart #{count + 1}: failed "
                    f"({outcome}; counter not advanced, stays #{count})", "WARN")
            if alarm:
                send_macos_notification_fn(
                    "HSCC vLLM Auto-Restart NOT SERVING",
                    f"{block.get('unverified_restarts', 0)} consecutive vLLM "
                    f"restart attempts produced no serving unit (last: "
                    f"{restart_result.get('output', '')[:120]}) — check "
                    f"{serving.PRIMARY_NODE}:{serving.VLLM_PORT}",
                    priority="critical",
                )
            else:
                send_macos_notification_fn(
                    "HSCC vLLM Auto-Restart",
                    f"Auto-restart of vLLM on {serving.PRIMARY_NODE}: "
                    f"{'OK' if restart_ok else 'NOT SERVING' if verified is False else outcome.upper()}",
                    priority="high",
                )
    else:
        if intentional:
            # Orchestrator down by design — report reality, do NOT restart, and
            # do NOT persist the failure entry appended above. §5 / C2: while an
            # intentional autodown is in effect `check_gateway()` returns False
            # because vLLM is stopped BY DESIGN, so counting it would block the
            # pipeline and fire a critical alarm during a deliberate power-save.
            # The intentional path owns the block lifecycle (autoup clears it);
            # this tick's in-memory entry is dropped on purpose — pinned by
            # test_intentional_autodown_gateway_failure_does_not_accumulate.
            write_state("watchdog", {
                "ok": False,
                "blocked": False,
                "intentional": "autodown",
                "dgx": dgx_ok,
                "gateway": gw_ok,
                "last_check": now_iso(),
                "auto_restart_count": block.get("auto_restart_count", 0),
                "message": "Intentional autodown — orchestrator left down "
                           "(auto-restart suppressed)",
            })
        else:
            # t_b0811ce0 — persist the failure recorded above. The 1-2-failure
            # path appends `failure_entry` and recomputes `failed_count` before
            # the fork, and the `recent` filter that gates the breaker counts a
            # gateway-only entry (`not f.get("gateway", True)`). Until now this
            # branch was the only failure path that never called
            # `save_watchdog_block`, so the entry died with the tick: a
            # persistent gateway outage stamped ok:False every 30 s forever and
            # could never reach `len(recent) >= 3` — no PIPELINE BLOCKED latch,
            # no critical notification. The block file, not the stream file, is
            # the breaker's memory; a failure that must count has to be written.
            # Note this does NOT open the vLLM restart gate: that stays behind
            # `not dgx_ok` above, so a gateway-only fault can block the pipeline
            # but still never touches the serving layer.
            save_watchdog_block(block)
            write_state("watchdog", {
                "ok": False,
                "blocked": False,
                "dgx": dgx_ok,
                "gateway": gw_ok,
                "last_check": now_iso(),
                "auto_restart_count": block.get("auto_restart_count", 0),
                "message": "Degraded — gateway not reachable",
            })

    # Explicit bool: `dgx_ok and gw_ok` would return None (not False) once
    # dgx_ok can be UNKNOWN, and this return value is a documented bool — the
    # CLI prints OK/FAIL from it and the pre-existing tests assert `is False`.
    # Reaching here with dgx_ok is None implies gw_ok is False (the healthy
    # gateway case returned above), so bool() maps the unknown leg to False
    # without changing any case where both legs answered.
    return bool(dgx_ok) and bool(gw_ok)
