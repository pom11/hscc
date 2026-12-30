"""`--take-node` — reclaim ONE node's current unit so a template apply may take it.

Why this module exists (MEDIA 09, t_eaba8f04; design
``docs/design/media-4node-shape-t_5cb98093.md`` §3)
--------------------------------------------------------------------------------
``resolve()`` refuses to place a family on a node that serving.json currently
reserves to a DIFFERENT family (``template_intent.py`` fam_pool filter + the
"no available worker nodes" raise — the MEDIA 08 root cause,
``docs/design/media-4node-layouts.md``), and that guard runs BEFORE apply's
stop-pass can tear anything down. So switching one node from its current unit
into a new layout took two commands: a teardown that removed the reserved
entry, then the apply. This module is the one-command verb: guard → stop →
un-reserve, after which a NORMAL apply (validate → resolve → provision) just
works, because the reserved entry it used to trip over is gone.

What it owns / what it does NOT
------------------------------
Owns: the guard ORDER (§3 step 1-2), the stop of the node's unit, the removal
of that unit's serving.json record (the checkpoint
``tests/test_media_4node_layouts.py::TestResolveOccupied4thNode::``
``test_free_4th_worker_resolves_after_teardown`` pins as resolve()'s
precondition), and the rollback of a reclaim that failed midway.

Does NOT own: caps. ``--force-caps`` and the two operator envs remain the ONLY
caps movers (t_598fae61, ``tests/test_caps_never_lower.py``); ``--take-node``
never implies them, touches ``caps-last-set.json``, or lowers anything.
Placement, provisioning and the write steps stay in
``cluster_template.apply_template`` — this module stops one unit and frees one
record, nothing else.

Guard order (baked on the card — do not re-decide, and there is NO override
flag for any of it)
--------------------------------------------------------------------------------
1. ONE explicit node. Never implied, never a list, never "the remaining one".
2. The node must EXIST in the reserved map (serving.json). Reclaiming a node
   that reserves nothing is a typo, not an idempotent no-op — refusing is what
   keeps a wrong IP from reading as success.
3. Never the orchestrator's node.
4. The node's current unit is NAMED in the output (§3: the operator confirms
   against a name, never against an assumption).
5. The unit must run on THIS node ALONE — a span unit would stop on sibling
   nodes that were never named (the same blast-radius rule that makes
   ``hscc node pause`` refuse a multi-node unit).
6. The family must keep a healthy unit after the stop — the pause-eligibility
   idea generalised from the orchestrator alias to whatever family this unit
   serves (``node_pause_exec.orchestrator_pause_guard`` rule 2, applied per
   family): a reclaim that leaves ZERO servers of a family is refused.
7. In-flight requests against that node's backend must read 0, and an
   UNREADABLE read is itself a refusal (fail closed — "could not ask" is never
   "confirmed idle"). This is vLLM's ``num_requests_running +
   num_requests_waiting`` on the unit's own ``/metrics`` — the SAME busy
   signal the daemon trusts for this question (``health.
   _proxy_node_load_signals`` / ``proxy_stall``, via
   ``throughput.fetch_node_metrics``), read for the ONE backend being taken.
8. A MEDIA unit is additionally checked against its job store
   (``GET /v1/videos`` list): while a job is queued/in_progress the reclaim
   refuses. Video job state is process-local and dies with the unit (M0 §3),
   so the check is what stops a switch from silently destroying someone's
   render. There is deliberately no ``--discard-jobs`` flag in 2.24.0.

Mechanism (§3 step 3) and rollback
--------------------------------------------------------------------------------
Stop through node-pause's OWN span-aware exec path (``node_pause_exec.plan``
then ``stop_units(apply=True)`` — the stop argv is built from the SAME
declared unit as the relaunch, which is the whole point of t_8ad06a53: an
argv assembled from a different field set computes a different sparkrun
intent and stops NOTHING), THEN drop that unit's record from serving.json.

The plan's units carry their own ``resume_cmd`` (derived from the declared
serving.json entry before it is dropped, so the rollback still knows how to
re-issue the workload). If the removal fails, the stopped unit is re-run
before this module returns — the apply's own ``_snapshot_state`` rollback
restores the FILE, but only a relaunch restores the RUNNING cluster.
"""

from __future__ import annotations

import json
import urllib.request

# ── verdicts ────────────────────────────────────────────────────────────────
TAKE_OK = "ok"
TAKE_REFUSED = "refused"

# ── read budgets ────────────────────────────────────────────────────────────
#: One /metrics ask. Short by design: the caller may re-run the whole check,
#: and an unreachable backend is a REFUSAL rather than something to wait out.
INFLIGHT_TIMEOUT = 3
#: One job-store list ask. A render server's list route is local and cheap.
MEDIA_JOBS_TIMEOUT = 5

#: Terminal job statuses per the video_gen plugin's own vocabulary
#: (install/hscc-plugins/video_gen/openai_compat/__init__.py:63).
#: Anything NOT in this set (including missing/unknown) counts as active.
_TERMINAL_JOB_STATES = frozenset({
    "completed", "succeeded", "failed", "error", "cancelled", "canceled",
    "expired",
})


# ── the one explicit node (§3 guard 1) ─────────────────────────────────────
def normalize_take_node(value):
    """Validate the --take-node argument as ONE explicit node. -> (node, error).

    A comma, a space, or an empty value is refused: this flag's whole safety
    story is that exactly one named node is reclaimed per apply, so anything
    that reads like a list is a mistake, not a bulk request.
    """
    if value is None:
        return None, None
    node = str(value).strip()
    if not node:
        return None, "--take-node needs exactly one node address."
    if any(sep in node for sep in (",", " ", ";", "\n", "\t")):
        return None, (f"--take-node takes ONE node per apply, got "
                      f"{node!r} — run one apply per node.")
    return node, None


# ── default seams (lazy: the suite injects fakes and imports nothing heavy) ──
def _default_exec():
    """node_pause_exec — the node-pause executor, imported lazily.

    It lives in the peer ``hscc_daemon`` package (the ONE sanctioned reader of
    fleet facts, per the fleet's transport rule), so the import is guarded and
    a failure is reported as an unreadable fleet rather than crashing a plan.
    """
    try:
        from hscc_daemon import node_pause_exec  # noqa: PLC0415 — peer plugin
    except Exception:  # noqa: BLE001 — absence IS the answer "cannot rule it out"
        return None
    return node_pause_exec


def default_in_flight(node, port):
    """In-flight requests against ``node:port`` — or None when UNREADABLE.

    The unit's own ``/metrics`` (running + waiting), via the daemon's single
    Prometheus parser. ``None`` is a distinct answer from ``0`` and the caller
    must refuse on it: this is the fail-closed drain of design §2.
    """
    try:
        from hscc_daemon import throughput  # noqa: PLC0415 — peer plugin
    except Exception:  # noqa: BLE001
        return None
    if port in (None, ""):
        return None
    try:
        m = throughput.fetch_node_metrics(f"http://{node}:{port}/metrics",
                                          timeout=INFLIGHT_TIMEOUT)
    except Exception:  # noqa: BLE001 — "cannot ask" is the answer "refuse"
        return None
    if not isinstance(m, dict):
        return None
    try:
        return int(m.get("running") or 0) + int(m.get("waiting") or 0)
    except (TypeError, ValueError):
        return None


def default_media_jobs(node, port):
    """Queued/in-progress jobs on a MEDIA unit — or None when UNREADABLE.

    M0 §2: a media server's job state is process-local and sticky to the
    accepting unit, so this list is the only record a queued render has.
    """
    if port in (None, ""):
        return None
    url = f"http://{node}:{port}/v1/videos"
    try:
        with urllib.request.urlopen(url, timeout=MEDIA_JOBS_TIMEOUT) as resp:
            body = resp.read()
    except Exception:  # noqa: BLE001 — unreadable store is a REFUSAL below
        return None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(data, dict):
        data = (data.get("data") or data.get("jobs") or data.get("items")
                or [])
    if not isinstance(data, list):
        return None
    active = []
    for job in data:
        status = ""
        if isinstance(job, dict):
            status = str(job.get("status") or job.get("state") or "").lower()
            jid = job.get("id") or job.get("video_id") or "?"
        else:
            jid = "?"
        # INVERTED rule (PR 1194 review point 5): a job is idle ONLY when it
        # reports a TERMINAL status. An unknown word ("processing"), a
        # missing status, an empty string — all read as still-working. The
        # old active-word list let any vocabulary drift silently count a
        # live render as idle, which is the ONE thing guard 8 exists to
        # prevent (M0 §3: the job store dies with the unit).
        if status not in _TERMINAL_JOB_STATES:
            active.append(f"{jid}:{status or '?'}")
    return active


def default_alive(node, port):
    """Does a server at ``node:port`` ANSWER? True/False (guard 6, PR 1194
    review point 6: a serving.json RECORD is not a living server).

    Two asks, first answer wins: ``/metrics`` (a live vLLM's Prometheus
    surface, the same endpoint guard 7 trusts), then ``/v1/models`` (the
    OpenAI-compat route every serving runtime — vLLM and SGLang alike —
    must answer). A connect error, timeout, or non-2xx on BOTH reads False:
    to fleet traffic that server is down even if its process lingers.
    """
    if port in (None, ""):
        return False
    for path in ("/metrics", "/v1/models"):
        try:
            with urllib.request.urlopen(f"http://{node}:{port}{path}",
                                        timeout=INFLIGHT_TIMEOUT) as resp:
                if 200 <= int(getattr(resp, "status", 200)) < 300:
                    resp.read(64)
                    return True
        except Exception:  # noqa: BLE001 — one route answering is enough
            continue
    return False


# ── the unit being taken ────────────────────────────────────────────────────
def _units_on(reserved, node):
    """serving.json unit records on ``node``."""
    return [u for u in (reserved.get("units") or [])
            if isinstance(u, dict) and node in (u.get("nodes") or [])]


def _family_survivors(reserved, node, family):
    """Units of ``family`` that stay up when ``node`` leaves. -> list."""
    return [u for u in (reserved.get("units") or [])
            if isinstance(u, dict)
            and u.get("family") == family
            and node not in (u.get("nodes") or [])]


# ── the checks (guard order 1-8; read-only, nothing mutates) ────────────────
def check_take_node(node, *, reserved, inflight=None, media_jobs=None,
                    orchestrator_node=None, alive=None):
    """Every read-only guard for a reclaim, IN ORDER. -> {"verdict", "reason", "lines", "unit"}.

    ``reserved`` is the live serving.json dict, ``inflight`` an injectable
    ``(node, port) -> int|None`` (None = unreadable), ``media_jobs`` an
    injectable ``(node, port) -> list|None``, ``orchestrator_node`` the
    applied template's declared orchestrator node when known, and ``alive``
    an injectable ``(node, port) -> bool`` that reports whether a server
    ANSWERS (guard 6, PR 1194 review point 6).

    Nothing here shells out or writes; the caller decides whether an OK is
    executed (:func:`reclaim`) or only reported (a preview).
    """
    out = {"verdict": TAKE_OK, "reason": None, "lines": [], "unit": None}

    def _refuse(reason, lines):
        out["verdict"] = TAKE_REFUSED
        out["reason"] = reason
        out["lines"] = list(lines) + ["Nothing stopped and nothing reclaimed."]
        return out

    # 2. the node must be reserved to SOMETHING (an unreserved node means the
    # operator typed the wrong address, and a no-op that reads as success is
    # how a wrong host becomes a surprise later).
    units = _units_on(reserved or {}, node)
    if not units:
        return _refuse("node_not_reserved", [
            f"REFUSED: {node} reserves nothing in serving.json — there is no "
            f"unit here to take.",
            "  why: --take-node reclaims a node that currently runs a unit; an "
            "unreserved node needs no reclaim (and a typo'd address must not "
            "read as one).",
        ])
    # 3. never the orchestrator's node (the serving record's role, plus the
    # applied template's declared orchestrator when the caller knows it).
    if any(u.get("role") == "orchestrator" for u in units) or (
            orchestrator_node and node == orchestrator_node):
        return _refuse("orchestrator_node", [
            f"REFUSED: {node} is the orchestrator node — a reclaim stops the "
            f"model every agent in this fleet talks to.",
        ])
    # 4. ONE unit per reclaim, and it is NAMED. Two units on one node is a
    # shape this flag was never designed for; refusing beats an unstated
    # "and these too".
    if len(units) > 1:
        return _refuse("multiple_units", [
            f"REFUSED: {node} serves {len(units)} units "
            f"({', '.join(str(u.get('id', '?')) for u in units)}) — "
            f"--take-node reclaims exactly one.",
            "  Stop them individually (hscc stop <id>) and re-run the apply.",
        ])
    unit = units[0]
    out["unit"] = unit
    nodes = list(unit.get("nodes") or [])

    # 5. the unit must live on THIS node alone (a span would stop on siblings
    # nobody named — the same blast-radius rule node-pause refuses on).
    if nodes != [node]:
        return _refuse("span_unit", [
            f"REFUSED: {node}'s unit {unit.get('id', '?')} spans "
            f"{', '.join(nodes)} — stopping it here stops it there too.",
            "  Reclaim the whole span deliberately, node by node, or leave it.",
        ])

    # 6. the family keeps a healthy unit afterwards — the pause-eligibility
    # rule generalised from the orchestrator alias to the family being stopped.
    # Scoped to a CHAT family on purpose: a media family is ONE unit by
    # construction (0.25/0.70 on one node, never two), and the way BACK is
    # precisely a reclaim that empties it. Guard 8 (the job store) is that
    # direction's guard instead — design §2's drain rule is about chat
    # capacity, not about keeping a diffusion unit alive for nobody.
    family = unit.get("family")
    kind = unit.get("kind")
    if family and kind in (None, "", "chat"):
        survivors = _family_survivors(reserved or {}, node, family)
        if not survivors:
            return _refuse("family_would_empty", [
                f"REFUSED: {unit.get('id', '?')} is the LAST healthy unit "
                f"serving family '{family}' — reclaiming {node} would leave "
                f"zero.",
                "  Nothing stops; bring up another unit of that family first.",
            ])
        # PR 1194 review point 6: a serving.json RECORD is not a living
        # server. With two records of which one's server is dead, counting
        # records lets the reclaim take the LAST working unit. Ask each
        # survivor and require at least one to ANSWER (fail closed the same
        # way guard 7 does: an unreachable survivor is not a healthy one).
        if alive is not None:
            answering = [u for u in survivors
                         if alive((u.get("nodes") or ["?"])[0], u.get("port"))]
            if not answering:
                return _refuse("no_healthy_survivor", [
                    f"REFUSED: family '{family}' has {len(survivors)} serving "
                    f"record(s) besides {unit.get('id', '?')} "
                    f"({', '.join(str(u.get('id', '?')) for u in survivors)}) "
                    f"but NONE answers its /metrics or /v1/models — records "
                    f"are not servers.",
                    f"  Reclaiming {node} would leave the family with zero "
                    f"WORKING units. Nothing stops.",
                ])
            survivors = answering
        out["survivors"] = [str(u.get("id", "?")) for u in survivors]

    # 7. the drain: in-flight requests to THIS backend must read 0, and an
    # unreadable read refuses (fail closed, design §2). Scoped to a CHAT unit
    # like guard 6: a diffusion server is not a vLLM and does not answer
    # vLLM's /metrics, so demanding one of it would refuse the media→text
    # direction forever — and its own guard is the job store below, which is
    # that server's real "still busy" signal.
    port = unit.get("port")
    if inflight is not None and kind in (None, "", "chat"):
        n = inflight(node, port)
        if n is None:
            return _refuse("inflight_unreadable", [
                f"REFUSED: the in-flight count for {node}:{port} could not be "
                f"read — a drain cannot be confirmed against a backend it "
                f"cannot ask.",
                "  Nothing stops. Re-run once the backend answers its "
                "/metrics again.",
            ])
        if n:
            return _refuse("inflight", [
                f"REFUSED: {n} request(s) still in flight on {node}:{port} — "
                f"a reclaim drains, it does not cut.",
                "  Wait for the queue to empty and re-run.",
            ])

    # 8. a MEDIA unit's job store must be idle (video jobs die with the unit —
    # M0 §3 — so an active job is somebody's work, not a detail).
    # IMAGE units INCLUDED, verified against the recipe's pinned source
    # (PR 1194 review point 7): the video router is registered
    # UNCONDITIONALLY for every diffusion pipeline —
    #   v0.5.22 multimodal_gen/runtime/entrypoints/http_server.py:465
    #       app.include_router(video_api.router)          # no task_type gate
    #   v0.5.22 .../openai/video_api.py:63
    #       router = APIRouter(prefix="/v1/videos", tags=["videos"])
    #   v0.5.22 .../openai/video_api.py:823-829
    #       @router.get("") -> VIDEO_STORE.list_page(...)  # process-global
    # So an image unit ANSWERS GET /v1/videos with an empty page (nothing can
    # enqueue a video job on an image pipeline) and the way BACK is NOT
    # refused by a missing route. A server that answers anything else
    # (no route, auth wall, garbage) still fails CLOSED, as everywhere here.
    if kind and kind != "chat":
        if media_jobs is None:
            return _refuse("media_jobs_unreadable", [
                f"REFUSED: {unit.get('id', '?')} is a '{kind}' unit and its job "
                f"store could not be read — an unreadable job store is not a "
                f"provably idle one.",
            ])
        active = media_jobs(node, port)
        if active is None:
            return _refuse("media_jobs_unreadable", [
                f"REFUSED: {unit.get('id', '?')} is a '{kind}' unit and "
                f"GET /v1/videos did not answer — the job store cannot be "
                f"ruled idle.",
            ])
        if active:
            return _refuse("media_jobs_active", [
                f"REFUSED: {len(active)} media job(s) still queued or rendering "
                f"on {unit.get('id', '?')}: {', '.join(active)}",
                f"  A '{kind}' unit's job state is process-local — stopping it "
                f"dies with the unit. Wait for the jobs, or re-run later.",
            ])

    out["lines"] = [
        f"taking {node}: unit {unit.get('id', '?')} "
        f"({unit.get('model') or unit.get('recipe') or '?'}, "
        f"family {family or '-'}, port {port})"
        + (f" — '{family}' stays served by "
           f"{', '.join(out['survivors'])}" if out.get("survivors") else ""),
    ]
    return out


# ── the reclaim (guards again, then stop + un-reserve) ──────────────────────
def default_plan_reader(node, serving):
    """node-pause's OWN span-aware plan reader, for this one node.

    Deliberately the executor's function and not a second enumeration: its
    plan is the same structured sparkrun status + serving.json union that
    ``hscc node pause`` prints, so the reclaim can never see a different
    fleet than the pause verb sees.
    """
    exec_mod = _default_exec()
    if exec_mod is None:
        raise RuntimeError("node_pause_exec is unavailable — the node-pause "
                           "executor is the only sanctioned reader of fleet "
                           "facts, and without it nothing here can be known "
                           "about this node")
    return exec_mod.plan(node, serving_dict=serving)


def default_stop(units, echo=print):
    """Stop through node-pause's own ``stop_units`` (NOT a hand-built argv).

    The unit records handed in ARE the plan's records, so the stop argv is the
    one built from the SAME declared unit as the relaunch — t_8ad06a53's whole
    point: an argv assembled from a different field set computes a different
    sparkrun intent, matches no running workload, and stops nothing while the
    caller reports success.
    """
    exec_mod = _default_exec()
    if exec_mod is None:
        return {"ok": False, "units": [],
                "error": "node_pause_exec is unavailable"}
    return exec_mod.stop_units(units, apply=True, echo=echo)


def default_resume(unit, echo=print):
    """Re-run ONE stopped unit through node-pause's own ``resume_units``."""
    exec_mod = _default_exec()
    if exec_mod is None:
        return False
    try:
        res = exec_mod.resume_units([unit], apply=True, echo=echo)
    except Exception:  # noqa: BLE001 — a rollback that raises is a failed rollback
        return False
    return bool((res or {}).get("ok"))


def reclaim(node, *, reserved, write_serving, plan_reader=None,
            stop=None, apply=True, resume=None,
            inflight=None, media_jobs=None,
            orchestrator_node=None, echo=print, alive=None):
    """Stop ``node``'s unit and remove its serving.json record. -> report dict.

    The guards run AGAIN here (the caller may have previewed minutes ago; the
    drain especially must be re-read immediately before the stop — a
    zero-in-flight reading is never carried over). ``apply=False`` stops
    nothing and writes nothing: it reports the commands, node-pause's own
    dry-run doctrine.

    None defaults resolve to the module attributes AT CALL TIME — a
    hermetic suite monkeypatches ``take_node.default_*`` and can prove
    WHICH reader ran; a def-time default would bake the real function in
    and a patched module attribute would silently not apply.

    Three seams touch the fleet/disk — ``plan_reader`` (read), ``stop`` /
    ``write_serving`` (write) — and ``resume`` is the rollback. A stop that
    fails, or a write that fails, re-runs the stopped unit before returning,
    so a half-reclaim never leaves the cluster with a stopped unit AND its
    record still in place (a stopped unit whose record survived reads as a
    serving unit to every other path in hscc).
    """
    if plan_reader is None:
        plan_reader = default_plan_reader
    if stop is None:
        stop = default_stop
    if resume is None:
        resume = default_resume
    if inflight is None:
        inflight = default_in_flight
    if media_jobs is None:
        media_jobs = default_media_jobs
    if alive is None:
        alive = default_alive
    report = {"node": node, "verdict": TAKE_OK, "reason": None, "lines": [],
              "unit": None, "stopped": False, "removed": False,
              "rolled_back": False, "applied": bool(apply)}

    def _fail(reason, lines, rollback=None, stop_unconfirmed=False):
        report["verdict"] = TAKE_REFUSED
        report["reason"] = reason
        # EXTEND, never replace: the guard lines already printed are the
        # context this failure has to be read against.
        report["lines"] = list(report["lines"]) + list(lines)
        if rollback is not None:
            # review point 4: the rollback runs through THIS reclaim's
            # ``resume`` seam — the argument, never a re-derived default.
            report["rolled_back"] = _rollback(rollback, resume, echo)
            if stop_unconfirmed:
                # review point 3: a stop that did not confirm may have left
                # the unit half down. The docstring's promise is a re-run —
                # do it, and NAME the state instead of pretending it is up.
                report["node_state"] = "unconfirmed"
                report["lines"].append(
                    "  node state: UNCONFIRMED — the stop neither confirmed "
                    "the unit down nor proved it up. The unit's launch "
                    "command was re-issued as the recovery attempt"
                    if report["rolled_back"] else
                    "  node state: UNCONFIRMED — the stop did not confirm AND "
                    "the recovery re-run FAILED TOO. Bring the unit back by "
                    "hand before anything else touches this node")
            elif report["stopped"]:
                report["lines"].append(
                    "  the unit was re-run" if report["rolled_back"] else
                    "  WARNING: the unit could NOT be re-run — bring it back by "
                    "hand before anything else touches this node")
            else:
                report["lines"].append("  the unit was never stopped")
        return report

    # Re-run the read-only guards at mutation time.
    chk = check_take_node(node, reserved=reserved, inflight=inflight,
                          media_jobs=media_jobs,
                          orchestrator_node=orchestrator_node, alive=alive)
    report["lines"].extend(chk["lines"])
    report["unit"] = chk["unit"]
    if chk["verdict"] != TAKE_OK:
        report["verdict"] = TAKE_REFUSED
        report["reason"] = chk["reason"]
        report["lines"] = list(chk["lines"])
        return report
    unit = chk["unit"]

    # The span-aware plan is node-pause's own reader — the SAME transport the
    # pause verb uses (sparkrun's structured status + serving.json), never a
    # local docker or a hand-rolled ssh.
    try:
        p = plan_reader(node, reserved)
    except Exception as e:  # noqa: BLE001 — an unreadable plan is a refusal
        return _fail("plan_unreadable", [
            f"REFUSED: {node}'s units could not be enumerated — a reclaim must "
            f"know what it stops.",
            f"  why: {e}",
        ])
    if not p or not p.get("ok"):
        return _fail("plan_unreadable", [
            f"REFUSED: {node}'s units could not be enumerated — a reclaim must "
            f"know what it stops.",
            f"  why: {(p or {}).get('error') or 'no plan returned'}",
        ])
    units = list(p.get("units") or [])
    ids = [str(u.get("unit_id") or "?") for u in units]
    if str(unit.get("id")) not in ids:
        # The plan and serving.json disagree about what runs here. Stopping
        # "the plan" on the strength of a record we just contradicted is
        # exactly the class of bug this fleet has been burned by — refuse.
        return _fail("plan_mismatch", [
            f"REFUSED: serving.json names unit {unit.get('id')} on {node} but "
            f"the fleet sweep sees {ids or 'nothing'} — the two readings of "
            f"this node disagree.",
            "  Nothing stopped.",
        ])

    target = [u for u in units if str(u.get("unit_id")) == str(unit.get("id"))]
    if not target[0].get("resume_cmd"):
        # No provable relaunch means no safe stop: the removal would leave a
        # unit the keepalive paths can no longer see and nothing can re-issue.
        return _fail("resume_unprovable", [
            f"REFUSED: unit {unit.get('id')} has no resume command "
            f"({target[0].get('resume_blocked') or 'none derived'}) — a "
            f"reclaim must be able to put back what it takes.",
        ])

    if not apply:
        report["lines"].append(
            f"dry run: would stop {', '.join(ids)} and free {node} — nothing "
            f"stopped, serving.json unchanged")
        return report

    # ONE stop call, through node-pause's own driver, over the plan's OWN unit
    # records — never a per-cmd loop here (the driver owns the per-unit
    # report, and the records own the argv: see default_stop).
    try:
        res = stop(target, echo=echo)
    except Exception as e:  # noqa: BLE001 — a failed stop is reported, not raised
        # review point 3: the stop RAISED — the unit may be up, half down,
        # or fully down, and nobody gets to guess. Re-issue the launch
        # command (the reclaim's re-run promise) and say the state plainly.
        return _fail("stop_failed", [
            f"REFUSED: stopping {', '.join(ids)} raised: {e}",
        ], rollback=target[0], stop_unconfirmed=True)
    if not (res or {}).get("ok"):
        failed = [str(r.get("unit_id")) for r in ((res or {}).get("units") or [])
                  if not r.get("ok")]
        return _fail("stop_failed", [
            f"REFUSED: the stop of {', '.join(failed or ids)} did not confirm — "
            f"a reclaim only frees a node it proved is down.",
            f"  {(res or {}).get('error') or 'see the stop report above'}",
        ], rollback=target[0], stop_unconfirmed=True)
    report["stopped"] = True
    # The caller's rollback handle: the PLAN's own unit record, resume_cmd and
    # all. apply_template restores the FILES on a failure of its own, but only
    # this record can re-run a unit the reclaim stopped.
    report["unit_record"] = target[0]

    # The record removal — the checkpoint resolve() needs. The unit is already
    # down, so a failure HERE rolls the unit back: a stopped unit whose record
    # survived reads as a SERVING unit to every other path in hscc (heal,
    # keepalive, status, autodown), and that is a worse fleet than the one the
    # operator started from.
    try:
        write_serving(unit.get("id"))
    except Exception as e:  # noqa: BLE001 — rollback below, never a raise
        report["lines"].append(
            f"REFUSED: serving.json could not be updated ({e}) after stopping "
            f"{unit.get('id')} — putting the unit back.")
        return _fail("write_failed", [], rollback=target[0])
    report["removed"] = True
    report["lines"].append(f"reclaimed {node}: {unit.get('id')} stopped and "
                           f"removed from serving.json — {node} is now free "
                           f"for this apply")
    return report


def _rollback(unit, resume, echo):
    """Re-run a stopped unit through the RESUME seam (review point 4: the
    reclaim's OWN argument — a test that injects ``resume`` sees the plan's
    unit record arrive here, and a fake never needs node-pause to exist)."""
    if not unit or not unit.get("resume_cmd"):
        return False
    try:
        ok = bool(resume(unit, echo=echo))
    except Exception:  # noqa: BLE001 — a rollback that raises is a failed rollback
        ok = False
    echo("rollback: the unit was re-run" if ok else
         "rollback: the relaunch did not confirm — check this node before "
         "anything else touches it")
    return ok
