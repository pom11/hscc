"""hscc-commands: operator slash commands for cluster incident response.

Entry: register(ctx). Registers /orch-restart, /cluster, /cluster-restart as
in-session slash commands. Handlers run directly in the gateway (not through the
LLM), so they work even when the orchestrator model is wedged.

Confirm-first: a bare command shows a preview; re-run with the word ``confirm``
(or ``yes``/``y``) in the args to execute. Read-only /cluster never gates.
"""
try:
    from . import cmdlib
except ImportError:  # direct import (tests) without package parent
    import cmdlib

try:
    from . import _theme
except ImportError:  # direct import (tests) without package parent
    import _theme


_CONFIRM_WORDS = {"confirm", "yes", "y", "true", "1"}


def _confirmed(raw_args):
    return any(w in _CONFIRM_WORDS for w in (raw_args or "").lower().split())


def _fmt_units(units, label):
    if not units:
        return f"  ({label}: none in serving.json)"
    return "\n".join(
        f"  • {u.get('id') or u.get('role')} @ {cmdlib.unit_node(u)} "
        f"[{u.get('model') or '?'}]"
        for u in units
    )


def _sample_of(m):
    """Extract the telemetry field dict from a per-host metrics entry.

    sparkrun `cluster monitor --json` host rows carry the util/mem/temp fields
    NESTED under ``sample`` (``{host, error, sample, ...}``), and ``sample`` may
    be None until a host's first reading. Accept a flat metrics dict too
    (pre-nesting callers) so both shapes render — consistency with what
    sparkrun actually returns is the nested read."""
    if not isinstance(m, dict):
        return {}
    s = m.get("sample")
    return s if isinstance(s, dict) else m


def _fmt_metrics(m):
    """Format a metrics entry into a compact per-node block.

    Surfaces VRAM used by the model when available so a loaded-but-idle node
    (0% GPU util, high VRAM) is never misread as broken — see 2b.
    """
    s = _sample_of(m)
    parts = []
    cpu_temp = s.get("cpu_temp_c", "")
    cpu_load = s.get("cpu_load_1m", "")
    cpu_pct = s.get("cpu_usage_pct", "")
    mem_used = s.get("mem_used_pct", "")
    mem_avail = s.get("mem_available_mb", "")
    gpu = s.get("gpu_name", "")
    gpu_util = s.get("gpu_util_pct", "")
    gpu_temp = s.get("gpu_temp_c", "")
    gpu_power = s.get("gpu_power_w", "")

    parts.append(f"  CPU: {cpu_pct}% | temp {cpu_temp}°C | load {cpu_load}")
    parts.append(f"  MEM: {mem_used}% used ({mem_avail} MB free)")
    if gpu:
        parts.append(f"  GPU {gpu}: {gpu_util}% util | {gpu_temp}°C | {gpu_power}W")
        vram_pct = s.get("gpu_mem_used_pct", "")
        vram_used = s.get("gpu_mem_used_mb", "")
        vram_total = s.get("gpu_mem_total_mb", "")
        if vram_pct not in ("", None):
            parts.append(f"  VRAM: {vram_pct}% used by model")
        elif vram_used not in ("", None) and vram_total not in ("", None):
            parts.append(f"  VRAM: {vram_used} MB used by model")
    return "\n".join(parts)


def _tp_peer_span(scoreboard, ip):
    """'member of <unit>/<primary> span' for a tp-peer node, or '' if no lineage."""
    s = scoreboard.get(ip) or {}
    if not s.get("tp_peer"):
        return ""
    unit_id = s.get("unit_id")
    primary = None
    for other_ip, v in scoreboard.items():
        if other_ip == ip:
            continue
        if v.get("unit_id") == unit_id and v.get("primary_of_unit"):
            primary = other_ip
            break
    if not unit_id:
        return ""
    return f"member of {unit_id}/{primary} span"


def _node_state_line(node, scoreboard):
    """One line labelling a node's distinct state. A tp peer is NEVER rendered
    down — its state is 'tp peer', so a working peer can't show a ❌."""
    ip = node["ip"]
    state = node["state"]
    model = node.get("model")
    if state == "serving":
        return f"  ✅ serving `{model}` @ {ip}"
    if state == "tp_peer":
        span = _tp_peer_span(scoreboard, ip)
        return (f"  🔗 tp peer ({span}) @ {ip}" if span
                else f"  🔗 tp peer @ {ip}")
    if state == "idle":
        return f"  ○ idle @ {ip}  (model not loaded)"
    if state == "unreachable":
        return f"  ❌ unreachable @ {ip}"
    return f"  ? {state} @ {ip}"


def _gpu_idle_note(node, m):
    """'model loaded (idle between requests)' when a serving node reads 0% util
    this instant — the label is the fix, never the number (2b)."""
    if node.get("state") != "serving":
        return ""
    util = _sample_of(m).get("gpu_util_pct")
    if util in (0, 0.0, "0", "0.0", "0%"):
        return "  (model loaded, idle between requests)"
    return ""


def _cmd_cluster_legacy(lines, units, orch, metrics):
    """Old serving.json unit-primary rendering, used only when the node engine
    returns [] (no cluster.json AND no serving.json units). Clearly labeled."""
    workers = cmdlib.worker_units(units)
    lines.append("*⚠️ node engine returned no nodes — legacy serving.json-primary rendering*")
    lines.append("  (cluster.json empty and no serving.json units; nothing newer to enumerate)")
    if orch:
        node = cmdlib.unit_node(orch)
        live = cmdlib._curl_model(node)
        state = f"✅ serving `{live}`" if live else "❌ DOWN / no /v1/models"
        lines.append(f"*Orchestrator* {node}: {state}")
        lines.append(f"  serving.json: `{orch.get('model')}`")
        m = metrics.get(node, {})
        if m:
            lines.append("  " + _fmt_metrics(m).replace("\n", "\n  "))
        lines.append("")
    lines.append(f"*Workers* ({len(workers)}):")
    if not workers:
        lines.append("  (none)")
    for w in workers:
        node = cmdlib.unit_node(w)
        live = cmdlib._curl_model(node)
        mark = "✅" if live else "❌"
        lines.append(f"  {mark} {node}: {live or 'down'}")
        m = metrics.get(node, {})
        if m:
            lines.append("  " + _fmt_metrics(m).replace("\n", "\n  "))
    return "\n".join(lines)


def cmd_cluster(raw_args):
    """Read-only cluster resource snapshot. Renders EVERY cluster.json node with
    its distinct state (serving / 🔗 tp peer / ○ idle / ❌ unreachable), grouped
    under Orchestrator / Workers headers per cluster.json role. A tp peer is
    never down. Never mutates."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    score = cmdlib.serving_unit_scoreboard()
    metrics = cmdlib.cluster_metrics()
    lines = ["🖥️  *HSCC cluster*", ""]

    nodes = cmdlib.enumerate_cluster_nodes()
    if not nodes:
        return _cmd_cluster_legacy(lines, units, orch, metrics)

    using_cluster_json = bool(cmdlib.read_cluster_json())
    header = f"*Nodes ({len(nodes)})* — "
    header += ("source: cluster.json" if using_cluster_json else
               "⚠️ cluster.json empty — serving.json unit nodes")
    lines.append(header)
    lines.append("")

    orch_nodes, worker_nodes = [], []
    for n in nodes:
        s = score.get(n["ip"]) or {}
        eff_role = s.get("role") or n.get("role") or ""
        if eff_role in ("orchestrator", "gateway"):
            orch_nodes.append(n)
        else:
            worker_nodes.append(n)

    if orch_nodes:
        lines.append("*Orchestrator*")
        for n in orch_nodes:
            lines.append(_node_state_line(n, score))
            # Keep the serving.json declared-model note for the orchestrator
            # PRIMARY only (a tp peer in the same span shares that declaration).
            if n["state"] == "serving" and orch and n["ip"] == cmdlib.unit_node(orch):
                lines.append(f"  serving.json: `{orch.get('model')}`")
            m = metrics.get(n["ip"], {})
            idle_note = _gpu_idle_note(n, m)
            if idle_note:
                lines.append(idle_note)
            if m:
                lines.append("  " + _fmt_metrics(m).replace("\n", "\n  "))
        lines.append("")

    lines.append(f"*Workers* ({len(worker_nodes)}):")
    if not worker_nodes:
        lines.append("  (none)")
    for n in worker_nodes:
        lines.append(_node_state_line(n, score))
        m = metrics.get(n["ip"], {})
        idle_note = _gpu_idle_note(n, m)
        if idle_note:
            lines.append(idle_note)
        if m:
            lines.append("  " + _fmt_metrics(m).replace("\n", "\n  "))

    return "\n".join(lines)


def cmd_orch_restart(raw_args):
    """Restart the orchestrator vLLM on its node. Confirm-first.

    Naming (F7): despite the prefix this has nothing to do with `hscc orch
    inject` (which types into a live REPL pane) or the `orch_message` agent
    tool (which queues a nudge between orchestrators). It stops and relaunches
    one serving unit."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    if not orch:
        return "⚠️ No orchestrator unit in serving.json — nothing to restart."
    node = cmdlib.unit_node(orch)
    if not _confirmed(raw_args):
        return (f"⚠️ *Confirm orchestrator restart*\n"
                f"  node: {node}\n"
                f"  model: `{orch.get('model')}`\n"
                f"  recipe: `{orch.get('recipe')}`\n\n"
                f"This stops + relaunches the orchestrator (~5–7 min downtime).\n"
                f"Run `/orch-restart confirm` to execute.")
    res = cmdlib.restart_one(orch)
    if res["ok"]:
        return (f"♻️ Orchestrator restart launched on {node} "
                f"(`{orch.get('model')}`). Model is loading — give it a few "
                f"minutes, then `/cluster` to verify.")
    return f"❌ Orchestrator restart FAILED on {node}: {res['error']}"


def cmd_cluster_restart(raw_args):
    """Recover the cluster by RE-APPLYING the active template (D14). The template
    is the recovery contract: make reality match the declared state. Falls back
    to restarting serving.json units when no template is recorded. Confirm-first."""
    state = cmdlib.applied_template()
    name = (state or {}).get("template")

    # Template-driven recovery (preferred)
    if name:
        if not _confirmed(raw_args):
            return ("⚠️ *Confirm cluster recovery (re-apply template)*\n"
                    f"  template: `{name}`\n\n"
                    "Re-applies the active template — provisions every declared "
                    "unit to match the template (orchestrator + workers). Models "
                    "reload.\nRun `/cluster-restart confirm` to execute.")
        res = cmdlib.reapply_template(confirm=True)
        if res["ok"]:
            return (f"♻️ Re-applied template `{name}`. Cluster is converging to "
                    f"the declared state — `/cluster` in a few minutes to verify.")
        return (f"❌ Template re-apply FAILED (`{name}`): {res.get('error') or res.get('result')}\n"
                f"Falling back: try `/cluster-restart confirm` again or restart units manually.")

    # Fallback: no template recorded → restart serving.json units
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    targets = ([orch] if orch else []) + workers
    if not targets:
        return "⚠️ No applied template and no units in serving.json — nothing to restart."
    if not _confirmed(raw_args):
        body = []
        if orch:
            body.append(f"  • orchestrator @ {cmdlib.unit_node(orch)} [{orch.get('model')}]")
        for w in workers:
            body.append(f"  • worker @ {cmdlib.unit_node(w)} [{w.get('model')}]")
        return ("⚠️ *Confirm FULL cluster restart* (no template recorded — unit restart)\n"
                + "\n".join(body)
                + f"\n\nRestarts {len(targets)} model(s). Whole cluster down while "
                  f"they reload.\nRun `/cluster-restart confirm` to execute.")
    results = [cmdlib.restart_one(u) for u in targets]
    ok = [r for r in results if r["ok"]]
    bad = [r for r in results if not r["ok"]]
    lines = [f"♻️ Cluster restart: {len(ok)}/{len(results)} launched."]
    for r in ok:
        lines.append(f"  ✅ {r['unit']} @ {r['node']} (loading)")
    for r in bad:
        lines.append(f"  ❌ {r['unit']} @ {r.get('node','?')}: {r['error']}")
    lines.append("\nModels are loading — `/cluster` in a few minutes to verify.")
    return "\n".join(lines)


def cmd_status(raw_args):
    """Rich one-glance dashboard: topology + free-VRAM + proxy + daemon + template."""
    snap = cmdlib.discovery_snapshot(probe=True)
    score = cmdlib.serving_unit_scoreboard()
    lines = ["📊 *HSCC status*", ""]
    if snap.get("ok"):
        lines.append(f"*Topology* (source: {snap.get('source')})")
        o = snap.get("orchestrator") or {}
        lines.append(f"  orchestrator {o.get('ip')} {o.get('name') or ''}".rstrip())
        for w in snap.get("workers") or []:
            ip = w.get("ip")
            vram = w.get("vram_free_gb")
            pw = w.get("power_draw_w")
            idle = w.get("idle")
            extra = []
            if vram is not None:
                extra.append(f"{vram}GB free")
            if pw is not None:
                extra.append(f"{pw}W{' idle' if idle else ''}")
            # A tp-peer worker's OWN :8000 shares the span with its primary, so
            # vllm_healthy is legitimately False there — never render a working
            # peer as ❌/unhealthy (classify via the serving.json scoreboard).
            s = (score or {}).get(ip) or {}
            if s.get("tp_peer"):
                hp = "🔗"
                label = "tp peer"
                span = _tp_peer_span(score, ip)
                if span:
                    label += f" ({span})"
            else:
                hp = "✅" if w.get("vllm_healthy") else "❌"
                label = "worker"
            lines.append(f"  {hp} {label} {ip}" + (f" — {', '.join(extra)}" if extra else ""))
        if snap.get("nas"):
            lines.append(f"  NAS {snap['nas'].get('ip')}")
    else:
        lines.append(f"*Topology*: ⚠️ discovery unavailable ({snap.get('error', 'n/a')})")
    lines.append("")
    lines.append(f"*Proxy* :{cmdlib.PROXY_PORT}: " + ("✅ up" if cmdlib.proxy_health() else "❌ down"))
    tpl = cmdlib.applied_template()
    lines.append(f"*Applied template*: {tpl.get('template') if tpl else '(none)'}")
    lines.append(f"*Autonomy*: {cmdlib.autonomy_flag() or 'off'}")
    return "\n".join(lines)


def cmd_heal(raw_args):
    """Manual healing pass: report unhealthy workers; confirm-first restart.
    Orchestrator wedge → advise /cluster-restart (template recovery).

    Naming (F7): this heals worker SERVING. It is a different operation from
    `hscc heal-status` / `hscc heal-clear`, which read and clear the daemon's
    heal-breaker strike ledger — restarting workers never clears a strike."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    unhealthy = [w for w in workers if not cmdlib._curl_model(cmdlib.unit_node(w))]
    orch_down = orch and not cmdlib._curl_model(cmdlib.unit_node(orch))

    lines = ["🩺 *HSCC heal*",
             "Heals worker serving. For heal-breaker strikes: `hscc heal-status`.",
             ""]
    if orch_down:
        lines.append(f"⚠️ Orchestrator @ {cmdlib.unit_node(orch)} looks DOWN/wedged.")
        lines.append("  → run `/cluster-restart confirm` (re-applies the template).")
    if not unhealthy:
        lines.append("Workers: ✅ all healthy." if workers else "No worker units.")
        return "\n".join(lines)
    lines.append(f"Unhealthy workers ({len(unhealthy)}):")
    for w in unhealthy:
        lines.append(f"  ❌ {cmdlib.unit_node(w)} [{w.get('model')}]")
    if not _confirmed(raw_args):
        lines.append("\nRun `/heal confirm` to restart the unhealthy worker(s).")
        return "\n".join(lines)
    results = [cmdlib.restart_one(w) for w in unhealthy]
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        lines.append(f"  {mark} {r['unit']} @ {r.get('node','?')}"
                     + ("" if r["ok"] else f": {r['error']}"))
    lines.append("\nRestarted unhealthy workers — `/cluster` to verify.")
    return "\n".join(lines)


# ── stay-down intent (D1/D5, t_3a0bdca9) ─────────────────────────────────────

# The reason string THIS surface stamps into the durable record. One string per
# surface on purpose: `hscc cluster down` stamps its own, the autodown teardown
# stamps its own — a reader can tell which verb claimed the down, but no gate
# may branch on this text (presence is the signal; see t_ba1424b7).
STAY_DOWN_REASON = "/cluster-down"

# The summary line, with the way back up named in the SAME line: there is no
# `/cluster-up` slash verb, so an operator who reads only this line is not left
# guessing which surface lifts the record.
STAY_DOWN_SUMMARY = (
    "fleet marked deliberately down — the daemon will not relaunch workers, the "
    "proxy or the notifier until `hscc cluster up` (no `/cluster-up` slash verb "
    "exists; that CLI command is what clears the record)"
)


# ── ONE fleet-down implementation (audit F5, t_bf8577f9) ───────────────────
#
# WHY THIS DELEGATES
# ------------------
# Until t_bf8577f9 this verb ran its OWN `sparkrun stop --all --hosts <node>`
# loop — one call per serving.json unit node — with its own already-down
# markers. The card measured both surfaces against the SAME fake sparkrun output
# and they disagreed. Given rc 1 with `No running workload matches intent …`
# riding along with `Error: could not query <host>: ssh: Permission denied`, the
# CLI verb renders ERROR (it refuses to call a host it could not query "nothing
# was running" — see `_benign_no_workloads_note` in hscc-cluster/hscc.py) while
# this surface printed `○ … nothing running` for every node plus "All units
# stopped." A destructive verb that hides a real failure is the bug. The second
# one was scope: this loop stopped only the nodes serving.json listed, so a
# workload running somewhere else was left up by `/cluster-down` and stopped by
# `hscc cluster down` — one operator intent, two answers (audit S2/F5).
#
# Both halves are fixed the same way: the stop, the benign-`already down`
# classification and the post-boot marker bookkeeping live in
# `hscc-cluster/hscc.py::cmd_cluster_down`, and this handler renders its result.
# `reason` still names THIS surface, so the durable record keeps its provenance
# (presence is the signal, never the text — see hscc_daemon/verify.py).
#
# THE "WORKS WHEN THE LLM IS WEDGED" CONSTRAINT IS NOT A REASON FOR THE LOOP
# --------------------------------------------------------------------------
# The engine is an in-process Python call whose only external dependency is
# `sparkrun` on PATH — the same dependency the loop had. No LLM and no gateway
# round-trip sits between this handler and the stop, so the incident-response
# property that justified the loop is preserved. What delegation costs is the
# per-node emoji rendering, replaced by sparkrun's own per-host output: the
# tool's words rather than a second interpretation of them.

#: Tokens that ask for the plan without executing it — the same meaning
#: `hscc cluster down --dry-run` has (t_bf8577f9: the slash surface had no
#: dry-run at all, so an operator could not compare the two plans).
_DRY_RUN_WORDS = {"dry-run", "--dry-run"}


def _cluster_engine():
    """The hscc-cluster engine module, or None when that plugin is unavailable.

    Reached through cmdlib's existing by-path loader (the same seam discovery
    and the template tools use) because `hscc-cluster` is a dashed directory,
    not an importable package name. Fail-soft to None BY CONTRACT: the caller
    REFUSES when it gets None — it never falls back to a second fleet-down,
    which is precisely the thing this card deleted.
    """
    mod = cmdlib._import_cluster_module("hscc")
    if mod is None or not callable(getattr(mod, "cmd_cluster_down", None)):
        return None
    return mod


def _fleet_down_command(engine):
    """The ONE fleet-down argv for the preview, or None when unresolvable.

    Read THROUGH the engine rather than rebuilt here: a plan that shows a
    different command than the verb issues is the failure mode `--dry-run`
    exists to prevent, and this function has no other reason to exist.
    """
    try:
        serving = engine._load_daemon_serving()
        return list(serving.fleet_down_cmd()) if serving else None
    except Exception:
        return None


def _down_preview(nodes, engine, dry_run=False):
    """The confirm-first preview (and the dry-run plan): shows the real argv.

    Shows the exact command the engine will run, not just the nodes — a plan
    that lists hosts without naming the command cannot be compared against
    `hscc cluster down --dry-run`, which is what the F5 audit had to do by
    reading two source files instead.
    """
    lines = ["🔍 *Cluster down — dry run (nothing executed)*" if dry_run
             else "⚠️ *Confirm cluster down*", ""]
    for role, n in nodes:
        lines.append(f"  • {role} {n}")
    if not nodes:
        lines.append("  (serving.json lists no units — the scope note below "
                     "still applies)")
    lines.append("")
    cmd = _fleet_down_command(engine) if engine is not None else None
    if cmd:
        lines.append("Runs the ONE fleet-down command the CLI verb uses:")
        lines.append(f"  {' '.join(str(t) for t in cmd)}")
        lines.append("Scoped by sparkrun's cluster, so anything still running in it")
        lines.append("is stopped even when serving.json above does not list its node.")
        lines.append("Hosts stay up.")
    else:
        lines.append("⚠️ the fleet-down engine (`hscc-cluster/hscc.py`) is not "
                     "importable from")
        lines.append("   this install: this verb cannot show or run the stop. Use "
                     "`hscc cluster down`.")
    lines.append("")
    # Prospective wording, deliberately NOT STAY_DOWN_SUMMARY: a plan must not
    # contain the claim phrase itself, or an operator (or a log grep) could not
    # tell a preview from a down that happened — the same reason an unconfirmed
    # call has to claim nothing (t_3a0bdca9 D5).
    lines.append("A real run ALSO claims the stay-down record: the daemon will "
                 "not relaunch workers, the proxy or the notifier until "
                 "`hscc cluster up` (no `/cluster-up` slash verb exists; that "
                 "CLI command is what clears the record).")
    lines.append("Workflow: /cluster-down → /cluster-docker-prune → /cluster-restart.")
    lines.append("Dry run: nothing was executed. Run `/cluster-down confirm` to "
                 "execute." if dry_run else
                 "Run `/cluster-down confirm` to execute.")
    return "\n".join(lines)


def cmd_cluster_down(raw_args):
    """Stop the whole serving layer — hosts stay up. Confirm-first.

    Thin surface on `hscc-cluster/hscc.py::cmd_cluster_down` (see the block
    above): ONE `sparkrun stop --all --cluster <cluster>` built by
    `serving.fleet_down_cmd()`, classified by the engine's benign-`already
    down` rules, then the post-boot stay-down record this surface must claim or
    `check_workers`/`check_proxy` relaunch what it just stopped (t_3a0bdca9).
    Pairs with /cluster-docker-prune + /cluster-restart for a clean recycle
    without a full reboot.

    Tokens: `confirm`/`yes`/`y` executes; `dry-run`/`--dry-run` prints the plan
    and executes nothing (parity with `hscc cluster down --dry-run`); a bare
    call shows the same plan and asks. A dry-run token always wins over a
    confirm token — the safe reading of a call that asks for both.

    Marks are the engine's, not a second opinion: ✅ sparkrun exited 0, ○ the
    engine's own "already down" note (nothing was running, so nothing was
    stopped — never claimed as a stop), ❌ a real failure with the engine's
    error tail, which the pre-F5 classifier could bury under `○ nothing
    running`. The summary never claims "all units stopped" when the engine did
    not say so.
    """
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    nodes = []
    if orch:
        n = cmdlib.unit_node(orch)
        if n:
            nodes.append(("orchestrator", n))
    for w in workers:
        n = cmdlib.unit_node(w)
        if n:
            nodes.append(("worker", n))

    tokens = set((raw_args or "").lower().split())
    dry_run = bool(_DRY_RUN_WORDS & tokens)
    engine = _cluster_engine()

    # The plan path — the only one reachable without `confirm`, and the one a
    # dry-run never leaves. Issues no stop and writes no marker.
    if dry_run or not _confirmed(raw_args):
        return _down_preview(nodes, engine, dry_run=dry_run)

    if engine is None:
        return (
            "❌ *HSCC cluster down* — REFUSED, nothing was stopped.\n\n"
            "The fleet-down engine (`hscc-cluster/hscc.py::cmd_cluster_down`) is "
            "not importable from this install, and this verb will not run a "
            "*different* fleet-down: two implementations of one destructive "
            "action, disagreeing about which hosts are down and about whether "
            "the stop succeeded, is the defect this surface used to be "
            "(audit F5).\n"
            "Use `hscc cluster down` (CLI) or `POST /v1/cluster/down`.")

    import io as _io
    from contextlib import redirect_stdout as _redirect
    buf = _io.StringIO()
    with _redirect(buf):
        res = engine.cmd_cluster_down(dry_run=False, reason=STAY_DOWN_REASON)

    if not isinstance(res, dict):
        return ("❌ *HSCC cluster down* — the engine returned no result: "
                + str(res)[:400])
    if res.get("error") and "returncode" not in res:
        # The engine's own pre-flight refusal (it returns a bare
        # `{"error": …}` when hscc_daemon.serving cannot be imported). A real
        # run's `error` key is sparkrun's STDERR and must be rendered, not
        # mistaken for a refusal — that mistake would turn every honest
        # failure report into "the engine could not issue the stop".
        return ("❌ *HSCC cluster down* — the engine could not issue the stop:\n  "
                + str(res.get("error"))[:400])

    cmd = res.get("command") or []
    cmdline = (" ".join(str(t) for t in cmd) if isinstance(cmd, (list, tuple))
               else str(cmd))
    ok = bool(res.get("success"))
    benign = (not ok) and bool(res.get("benign_no_workloads"))

    # sparkrun's per-host text arrives in the RESULT, not on stdout: the engine
    # captures both streams (`_run_or_print` → `run_cmd`) instead of letting them
    # inherit the terminal, so a renderer that passed through only what the
    # engine `print`s would tell the operator nothing about what stopped. What
    # the engine does print is its `Will run:` echo (rendered as `command:`
    # below) and its confirmation (STAY_DOWN_SUMMARY replaces it, because only
    # this surface can name the missing `/cluster-up` verb) — anything else it
    # printed is a WARN from the marker path and is kept verbatim.
    printed = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    skip = {f"Will run: {cmdline}".strip(),
            str(getattr(engine, "STAY_DOWN_CONFIRMATION", "")).strip()}
    warn = [ln for ln in printed if ln.strip() not in skip]

    def _block(title, text, cap):
        rows = [ln for ln in str(text or "").splitlines() if ln.strip()]
        if not rows:
            return []
        shown = rows[:cap]
        out = [f"  {title}:"] + [f"    {ln}" for ln in shown]
        if len(rows) > cap:
            out.append(f"    … +{len(rows) - cap} more line(s)")
        return out

    lines = ["🛑 *HSCC cluster down*", "", f"  command: {cmdline}"]
    lines += _block("sparkrun", res.get("output"), 12)
    lines += _block("sparkrun (stderr)", res.get("error"), 8)
    if warn:
        lines.append("  engine:")
        lines.extend(f"    {ln}" for ln in warn)
    lines.append("")
    if ok:
        lines.append("  ✅ fleet down — sparkrun exited 0")
    elif benign:
        lines.append("  ○ fleet down — "
                     + (res.get("benign_note")
                        or "nothing was running (sparkrun exited nonzero on an "
                           "already-down host)"))
    else:
        lines.append("  ❌ fleet down FAILED (sparkrun exit "
                     f"{res.get('returncode')}) — see the output above")

    marker = res.get("stay_down_marker") or {}
    lines.append("")
    if marker.get("cleared"):
        lines.append(STAY_DOWN_SUMMARY)
    else:
        lines.append(
            "⚠️ stay-down marker could NOT be written "
            f"({marker.get('error') or 'the engine reported no marker outcome'}) "
            "— the daemon MAY relaunch these units. `hscc cluster down` (the CLI "
            "verb) writes the same marker.")
    lines.append("")
    if ok or benign:
        lines.append("Next: `/cluster-docker-prune confirm` then "
                     "`/cluster-restart confirm`.")
    else:
        lines.append("Nothing is marked cleanly down — fix the failing host and "
                     "re-run `/cluster-down confirm`.")
    return "\n".join(lines)


def cmd_cluster_docker_prune(raw_args):
    """Run `docker system prune -af` across all cluster nodes (parallel).
    Reclaims images/containers/networks. Volumes preserved (model cache safe).
    Confirm-first."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    nodes = []
    if orch:
        n = cmdlib.unit_node(orch)
        if n:
            nodes.append(("orchestrator", n))
    for w in workers:
        n = cmdlib.unit_node(w)
        if n:
            nodes.append(("worker", n))

    if not nodes:
        return "⚠️ No nodes in serving.json — nothing to prune."

    if not _confirmed(raw_args):
        lines = ["⚠️ *Confirm cluster docker prune*", ""]
        for role, n in nodes:
            lines.append(f"  • {role} {n}")
        lines.append("")
        lines.append("Runs `docker system prune -af` on each node (parallel). "
                     "Removes dangling images, stopped containers, unused networks. "
                     "Volumes preserved (model cache safe).")
        lines.append("Best run AFTER `/cluster-down confirm`.")
        lines.append("Run `/cluster-docker-prune confirm` to execute.")
        return "\n".join(lines)

    node_list = [n for _r, n in nodes]
    results = cmdlib.ssh_exec_parallel(
        node_list, "docker system prune -af 2>&1 | tail -3", timeout=120,
    )

    lines = ["🧹 *HSCC docker prune*", ""]
    for node in node_list:
        ok, out, err = results.get(node, (False, "", "no result"))
        mark = "✅" if ok else "❌"
        # Pull the "Total reclaimed space" line if present
        space_line = ""
        for ln in (out or "").splitlines():
            if "reclaimed" in ln.lower():
                space_line = " — " + ln.strip()
                break
        tail = space_line if ok else f" — {(err or out)[:140]}"
        lines.append(f"  {mark} {node}{tail}")
    lines.append("")
    lines.append("Done. Next: `/cluster-restart confirm` to re-apply the template.")
    return "\n".join(lines)


def cmd_cluster_reboot(raw_args):
    """Reboot all cluster nodes. Workers in parallel; orchestrator last.

    Confirm-first. Gateway runs on the Mac host (separate from the cluster), so
    orchestrator reboot does NOT kill the gateway — the chain can complete and
    fire follow-up commands. Use `wait_for_ssh_back()` to gate any post-reboot
    actions."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    worker_nodes = [cmdlib.unit_node(w) for w in workers if cmdlib.unit_node(w)]
    orch_node = cmdlib.unit_node(orch) if orch else None
    if not orch_node and not worker_nodes:
        return "⚠️ No nodes in serving.json — nothing to reboot."

    on_cluster = cmdlib.gateway_on_cluster()

    if not _confirmed(raw_args):
        lines = ["⚠️ *Confirm full cluster reboot*", ""]
        if worker_nodes:
            lines.append(f"  workers (parallel): {', '.join(worker_nodes)}")
        if orch_node:
            lines.append(f"  orchestrator (last): {orch_node}")
        lines.append("")
        lines.append("Workers reboot in parallel (~2-3 min). Orchestrator reboots last.")
        if on_cluster:
            lines.append("⚠️ Gateway runs on a cluster node — reboot WILL kill the gateway. "
                         "No completion message after that.")
        else:
            lines.append("Gateway runs off-cluster — it survives the reboot. "
                         "Run `/cluster` after ~3 min to verify.")
        lines.append("Run `/cluster-reboot confirm` to execute.")
        return "\n".join(lines)

    lines = ["♻️ *HSCC cluster reboot launched*", ""]

    # Phase 1: parallel worker reboot
    if worker_nodes:
        results = cmdlib.ssh_exec_parallel(
            worker_nodes, "sudo nohup shutdown -r now >/dev/null 2>&1 &", timeout=30,
        )
        for node, (ok, _o, err) in results.items():
            mark = "✅" if ok else "❌"
            tail = "" if ok else f" — {err[:120]}"
            lines.append(f"  {mark} worker {node}: reboot triggered{tail}")
        lines.append("")
    else:
        lines.append("(no workers in serving.json)")

    # Phase 2: orchestrator reboot last
    if orch_node:
        lines.append(f"  ⏳ orchestrator {orch_node}: reboot scheduled (5s delay)")
        cmdlib.ssh_exec(
            orch_node,
            "sudo nohup bash -c 'sleep 5 && shutdown -r now' >/dev/null 2>&1 &",
            timeout=15,
        )
        lines.append("")
        lines.append("Run `/cluster` in ~3 min to verify all 4 units are back.")
    return "\n".join(lines)


# ── kernel/nvidia refusal gate (t_6d026956, hardened t_cdeee1af) ────────────
#
# A plain `apt-get -y upgrade` happily pulls a NEW kernel while the matching
# nvidia module/dkms package for that kernel lags in the archive — the node
# reboots into the new kernel and comes back with no GPU. Gate, two arms:
#   1. SIMULATED kernel: simulate the transaction on every node first; an
#      'Inst ' line installing a linux-image-<ver> without an 'Inst ' line
#      installing a nvidia module/dkms/objects package for that EXACT
#      version refuses the whole run.
#   2. INSTALLED-NOT-BOOTED kernel (t_cdeee1af): a kernel dpkg already has
#      but `uname -r` has not — the next reboot boots it — must pass the
#      same naming check against the INSTALLED nvidia packages, both before
#      apt and before the reboot chain may fire.
# PARSING LAW (t_cdeee1af): apt output is read ONLY from 'Inst ' lines —
# a package listed just under 'kept back' is not installed. And only the
# NVIDIA_MODULE_PREFIXES families count as modules: the DGX kernel image
# linux-image-7.0.0-1028-nvidia contains 'nvidia' AND ends with the kernel
# version, so a substring scan passes a transaction with no module at all.
# STATUS LAW (t_7d9e2885, reviewer round 2 on four real nodes): a dpkg-query
# read counts a package only when its ${db:Status-Status} is 'installed',
# only a kernel NEWER than the booted one (dpkg version order, not strings)
# may block, and a dpkg-query exit 1 whose every stderr line is
# 'no packages found matching <pattern>' is a NORMAL answer — that pattern
# family is simply absent — not a refusal cause.
# Any refusal means apt never runs on any node, no package state changes
# anywhere. The simulate/read steps themselves only touch apt lists (read-only).

#: Simulation transaction (no dpkg mutation): update lists, then -s upgrade.
APT_SIMULATE_CMD = ("sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
                    "sudo DEBIAN_FRONTEND=noninteractive apt-get -s upgrade")
SIM_TIMEOUT = 180

#: Installed-kernel reads for the installed-not-booted arm of the gate
#: (t_cdeee1af; two-column shape since t_7d9e2885). dpkg-query is read-only
#: — no dpkg mutation, no apt state. `-W` without a status filter also
#: lists packages dpkg only KNOWS about (un/hn never-installed, rc/hc
#: removed with config files kept), so the status travels with the name
#: and only 'installed' rows are read as present.
BOOTED_KERNEL_CMD = "uname -r"
DPKG_ROW_CMD = "dpkg-query -f '${db:Status-Status} ${Package}\\n' -W"
INSTALLED_IMAGE_CMD = DPKG_ROW_CMD + " 'linux-image-*'"
NVIDIA_MODULE_CMD = (DPKG_ROW_CMD + " 'linux-modules-nvidia-*' 'nvidia-dkms-*' "
                     "'linux-objects-nvidia-*'")

#: The ONLY package families that put an nvidia module on a kernel. Each
#: carries the exact kernel version in its name, e.g.
#: linux-modules-nvidia-535-6.8.0-85-generic. Never linux-image-*,
#: linux-headers-*, linux-modules-<ver>, linux-tools-* — and never the
#: unversioned nvidia-dkms metapackage, which pins nothing.
NVIDIA_MODULE_PREFIXES = ("linux-modules-nvidia-", "nvidia-dkms-",
                          "linux-objects-nvidia-")

#: linux-modules-nvidia-fs-<driver>-<kver> is the GPUDirect STORAGE module.
#: It shares the linux-modules-nvidia- prefix and ends with the kernel
#: version, so the prefix law alone admits it — it is NOT the GPU driver
#: and never satisfies the check (t_7d9e2885).
NVIDIA_FS_PREFIX = "linux-modules-nvidia-fs-"

#: What dpkg-query prints to stderr, once per pattern, when that pattern
#: matches nothing. With several -W patterns this makes the WHOLE query
#: exit 1 while the other patterns' rows still print on stdout — the
#: normal answer for a family absent from the node (t_7d9e2885:
#: 'linux-objects-nvidia-*' matched nothing on all four fleet nodes and
#: round 1 refused every one of them).
DPKG_NO_MATCH_PREFIX = "dpkg-query: no packages found matching"


def _dpkg_query_no_match_only(err):
    """True when every non-blank stderr line is dpkg-query's per-pattern
    'no packages found matching' notice. Anything else — an ssh/transport
    failure, a dpkg error, a mix — is NOT a normal answer and stays a
    failure (fail-closed law kept)."""
    lines = [ln.strip() for ln in (err or "").splitlines() if ln.strip()]
    return bool(lines) and all(
        ln.startswith(DPKG_NO_MATCH_PREFIX) for ln in lines)


def _dpkg_query(node, cmd):
    """One read-only dpkg-query. Returns (True, rows) on exit 0 AND on a
    pure no-match exit 1 (rows = whatever stdout carries, possibly ''),
    or (False, reason) for a genuine failure."""
    ok, out, err = cmdlib.ssh_exec(node, cmd, timeout=30)
    if ok:
        return True, out or ""
    if _dpkg_query_no_match_only(err):
        return True, out or ""
    return False, (err or out or "ssh failed")


def _installed_names(dpkg_out):
    """Package names from two-column dpkg-query rows, keeping only status
    `installed`.

    not-installed (un/hn), config-files (rc/hc — removed with config files
    left), unpacked and the half-* states are names dpkg knows, not
    packages present on the node: a removed 'hc'
    linux-modules-nvidia-580-open-* once satisfied the gate (t_7d9e2885).
    A row without the status column cannot be certified installed and is
    dropped."""
    names = []
    for line in (dpkg_out or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "installed":
            names.append(parts[1])
    return names


def _is_kernel_version(v):
    """True for a concrete kernel version like 6.8.0-85-generic or the DGX
    7.0.0-1028-nvidia (not the linux-image-generic metapackage, which never
    names a version)."""
    head, dash, tail = v.partition("-")
    if not dash or not tail:
        return False
    parts = head.split(".")
    return len(parts) == 3 and all(p.isdigit() for p in parts)


def _install_plan_names(sim_output):
    """Package names from the 'Inst ' lines of an `apt-get -s` transaction.

    apt prints the per-package install plan one 'Inst <name> ...' line per
    package — and ONLY for packages it will actually install/upgrade.
    Everything else in the output (the summary blocks, the 'Conf ' lines, and
    crucially 'The following packages have been kept back:') is prose about
    intent, not state change, and is NOT parsed (t_cdeee1af: a module listed
    only as kept back must never count as installed)."""
    names = []
    for line in (sim_output or "").splitlines():
        if line.startswith("Inst "):
            head = line[5:].split(" ", 1)[0].strip()
            if head:
                names.append(head)
    return names


def _upgrade_target_kernels(sim_output):
    """Sorted, de-duplicated concrete kernel versions of linux-image packages
    the simulated transaction would newly install ('Inst ' lines only).
    [] = no new kernel."""
    targets = set()
    for name in _install_plan_names(sim_output):
        for prefix in ("linux-image-unsigned-", "linux-image-"):
            if name.startswith(prefix):
                ver = name[len(prefix):]
                if _is_kernel_version(ver):
                    targets.add(ver)
                break
    return sorted(targets)


def _is_nvidia_module_for(name, kernel_version):
    """True when package NAME is a nvidia module/dkms/objects package pinned
    to exactly this kernel version — one of the three real families
    (NVIDIA_MODULE_PREFIXES) whose name ENDS with '-<kernel_version>',
    and not the linux-modules-nvidia-fs-* GPUDirect storage family
    (NVIDIA_FS_PREFIX, t_7d9e2885) that masquerades under the prefix.

    The DGX trap this law exists for (t_cdeee1af): the DGX kernel image is
    linux-image-7.0.0-1028-nvidia — the kernel VERSION itself ends in
    '-nvidia', so the image name both contains 'nvidia' and ends with the
    version. Only the family prefix, never a substring scan, admits a name."""
    suffix = "-" + kernel_version
    return (name.endswith(suffix)
            and name.startswith(NVIDIA_MODULE_PREFIXES)
            and not name.startswith(NVIDIA_FS_PREFIX))


def _transaction_has_nvidia(sim_output, kernel_version):
    """True when the simulated transaction INSTALLS a nvidia module/dkms
    package pinned to exactly this kernel version. Only 'Inst ' lines count —
    a module merely listed as 'kept back' is not being installed and is NOT
    a match; an unversioned nvidia-dkms metapackage pins nothing."""
    return any(_is_nvidia_module_for(name, kernel_version)
               for name in _install_plan_names(sim_output))


#: ── dpkg version order, the reviewer's 'compare versions properly' ─────────
#: A faithful port of libdpkg's version.c (ordervalue/verrevcmp/
#: dpkg_version_compare) — the exact semantics of
#: `dpkg --compare-versions a lt|eq|gt b`, which the nodes have but a string
#: compare does not: '6.17.0-1014-nvidia' is NEWER than '6.8.0-85-generic'
#: (digit runs compare as numbers), '~' sorts before everything, digits
#: before letters, other punctuation after.

_DPKG_DIGITS = "0123456789"


def _dpkg_order(ch):
    """Character weight in dpkg's non-digit runs: '~' before everything
    (incl. end-of-string), letters by code point, other characters after
    all letters, digits and end-of-string tie at 0 — the digit pass then
    decides."""
    if ch in _DPKG_DIGITS:
        return 0
    if ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
        return ord(ch)
    if ch == "~":
        return -1
    if ch:
        return ord(ch) + 256
    return 0


def _verrevcmp(a, b):
    """Compare one version component (upstream or revision) the way
    libdpkg's verrevcmp() does: run-wise — non-digit runs character by
    character, digit runs numerically. Returns <0, 0 or >0."""
    ia = ib = 0
    la, lb = len(a), len(b)
    while ia < la or ib < lb:
        first_diff = 0
        # Non-digit run: advance in lockstep while EITHER side sits on a
        # non-digit (the exhausted side feeds order('\0') = 0).
        while ((ia < la and a[ia] not in _DPKG_DIGITS)
               or (ib < lb and b[ib] not in _DPKG_DIGITS)):
            oa = _dpkg_order(a[ia] if ia < la else "")
            ob = _dpkg_order(b[ib] if ib < lb else "")
            if oa != ob:
                return oa - ob
            ia += 1
            ib += 1
        # Digit run: leading zeros carry no weight; compare digit by
        # digit, remembering the first difference...
        while ia < la and a[ia] == "0":
            ia += 1
        while ib < lb and b[ib] == "0":
            ib += 1
        while (ia < la and ib < lb and a[ia] in _DPKG_DIGITS
               and b[ib] in _DPKG_DIGITS):
            if first_diff == 0:
                first_diff = ord(a[ia]) - ord(b[ib])
            ia += 1
            ib += 1
        # ...the LONGER digit run wins outright (1.10 > 1.9), else the
        # remembered digit difference decides.
        if ia < la and a[ia] in _DPKG_DIGITS:
            return 1
        if ib < lb and b[ib] in _DPKG_DIGITS:
            return -1
        if first_diff:
            return first_diff
    return 0


def _compare_dpkg_versions(a, b):
    """`dpkg --compare-versions` in the string form
    [epoch:]upstream[-revision]: epoch first, then upstream, then revision
    (the part after the LAST '-'). Returns <0, 0 or >0."""
    def split_epoch(v):
        head, colon, tail = v.partition(":")
        return (int(head), tail) if colon and head.isdigit() else (0, v)

    ea, body_a = split_epoch(a)
    eb, body_b = split_epoch(b)
    if ea != eb:
        return ea - eb
    up_a, dash_a, rev_a = body_a.rpartition("-")
    up_b, dash_b, rev_b = body_b.rpartition("-")
    if not dash_a:
        up_a, rev_a = body_a, ""
    if not dash_b:
        up_b, rev_b = body_b, ""
    rc = _verrevcmp(up_a, up_b)
    if rc:
        return rc
    return _verrevcmp(rev_a, rev_b)


def _installed_unbooted_kernels(installed_images, booted_kernel,
                                installed_nvidia=""):
    """Concrete kernel versions INSTALLED on the node, NEWER than the
    booted one, for which no nvidia module package is installed either.

    An installed-but-unbooted kernel is exactly as dangerous as one a new
    transaction would pull: the next reboot boots into it. An OLDER
    installed kernel is not (t_7d9e2885: the four real nodes all lingered
    old kernels and round 1 refused every one) — the next reboot never
    starts it. Newer/older is dpkg version order, never string order:
    '6.17.0' < '6.8.0' as strings is the wrong answer the reviewer's
    nodes proved.

    Same naming law as the transaction arm (_is_nvidia_module_for) and
    installed-only rows (_installed_names): dpkg lists each kernel as
    linux-image-<ver> AND linux-image-unsigned-<ver>, and the image names
    themselves NEVER count as the nvidia match."""
    booted = (booted_kernel or "").strip()
    targets = set()
    for name in _installed_names(installed_images):
        for prefix in ("linux-image-unsigned-", "linux-image-"):
            if name.startswith(prefix):
                ver = name[len(prefix):]
                if (_is_kernel_version(ver)
                        and _compare_dpkg_versions(ver, booted) > 0):
                    targets.add(ver)
                break
    modules = _installed_names(installed_nvidia)
    return sorted(v for v in targets
                  if not any(_is_nvidia_module_for(m, v) for m in modules))


def _node_unbooted_kernel_refusals(node):
    """Installed-not-booted arm of the gate for one node (t_cdeee1af).
    Read-only (uname + dpkg-query). Fail-closed: a node whose state cannot be
    read cannot be certified safe to reboot or to keep. A dpkg-query exit 1
    that is only 'no packages found matching' lines is a NORMAL answer —
    that pattern family is absent — and does NOT fail the read
    (t_7d9e2885; the round-1 every-node refusal this law removes)."""
    ok_k, booted, err = cmdlib.ssh_exec(node, BOOTED_KERNEL_CMD, timeout=30)
    if not ok_k or not booted.strip():
        return [f"cannot read the booted kernel: "
                f"{(err or booted or 'ssh failed')[:140]}"]
    ok_i, images = _dpkg_query(node, INSTALLED_IMAGE_CMD)
    if not ok_i:
        return [f"cannot list installed kernels: "
                f"{(images or 'ssh failed')[:140]}"]
    ok_m, modules = _dpkg_query(node, NVIDIA_MODULE_CMD)
    if not ok_m:
        return [f"cannot list installed nvidia module packages: "
                f"{(modules or 'ssh failed')[:140]}"]
    return [f"installed kernel {v} is newer than the booted {booted.strip()} "
            "and has no matching nvidia module/dkms package installed — the "
            "next reboot boots it"
            for v in _installed_unbooted_kernels(images, booted, modules)]


def _kernel_nvidia_refusals(nodes):
    """Run the gate. Returns [(node, reason), ...]; empty = every node is
    safe to apt. Covers BOTH the kernel the transaction would pull AND a
    kernel already installed but not yet booted (t_cdeee1af). A node whose
    simulation cannot run is REFUSED too — fail-closed: no GPU node upgrades
    on an unverifiable transaction."""
    refusals = []
    for _role, n in nodes:
        refusals.extend((n, r) for r in _node_unbooted_kernel_refusals(n))
        ok, out, err = cmdlib.ssh_exec(n, APT_SIMULATE_CMD, timeout=SIM_TIMEOUT)
        if not ok:
            refusals.append((n, "cannot simulate the transaction: "
                                f"{(err or out or 'ssh failed')[:140]}"))
            continue
        for kver in _upgrade_target_kernels(out):
            if not _transaction_has_nvidia(out, kver):
                refusals.append((n, f"new kernel {kver} has no matching nvidia "
                                    "module/dkms package in the transaction"))
    return refusals


def cmd_cluster_apt_upgrade(raw_args):
    """Run apt-get update + upgrade across all cluster nodes. Confirm-first.
    Auto-chains to /cluster-reboot if /var/run/reboot-required appears on any
    node (kernel/critical lib update). Sequential per node so each apt
    finishes cleanly; parallel risks dpkg lock contention.

    Refusal gate (t_6d026956): before ANY node runs apt, each node's
    transaction is simulated; a new kernel without a matching nvidia
    module/dkms package in that same transaction refuses the whole run."""
    units = cmdlib.read_units()
    orch = cmdlib.orchestrator_unit(units)
    workers = cmdlib.worker_units(units)
    nodes = []
    if orch:
        n = cmdlib.unit_node(orch)
        if n:
            nodes.append(("orchestrator", n))
    for w in workers:
        n = cmdlib.unit_node(w)
        if n:
            nodes.append(("worker", n))

    if not nodes:
        return "⚠️ No nodes in serving.json — nothing to upgrade."

    if not _confirmed(raw_args):
        lines = ["⚠️ *Confirm cluster apt-upgrade*", ""]
        for role, n in nodes:
            lines.append(f"  • {role} {n}")
        lines.append("")
        lines.append("Runs `sudo apt-get update && sudo apt-get -y upgrade` on each "
                     "node (sequential — apt lock-safe). If `/var/run/reboot-required` "
                     "appears on any node afterwards, will chain into /cluster-reboot "
                     "automatically.")
        lines.append("Before any apt runs, every node's transaction is simulated AND "
                     "its installed-but-unbooted kernels are checked: a kernel version "
                     "without a matching nvidia module/dkms package — coming or already "
                     "installed — REFUSES the whole run, changing nothing.")
        lines.append("Run `/cluster-apt-upgrade confirm` to execute.")
        return "\n".join(lines)

    # Refusal gate (t_6d026956): every node simulated first; any single bad
    # transaction refuses ALL nodes — a half-upgraded fleet is the defect.
    refusals = _kernel_nvidia_refusals(nodes)
    if refusals:
        lines = ["⛔ *apt-upgrade REFUSED — new kernel without a matching "
                 "nvidia module*", ""]
        for n, reason in refusals:
            lines.append(f"  ❌ {n}: {reason}")
        lines.append("")
        lines.append("No apt ran on any node — nothing changed.")
        lines.append("Install/pin the nvidia module package for the kernel "
                     "version above, then re-run `/cluster-apt-upgrade confirm`.")
        return "\n".join(lines)

    lines = ["📦 *HSCC apt-upgrade*", ""]
    reboot_needed = []
    cmd = ("sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
           "sudo DEBIAN_FRONTEND=noninteractive apt-get -y -qq upgrade && "
           f"test -f {cmdlib.REBOOT_REQUIRED_FILE} && echo REBOOT_NEEDED || true")
    for role, n in nodes:
        ok, out, err = cmdlib.ssh_exec(n, cmd, timeout=600)
        mark = "✅" if ok else "❌"
        rb_marker = "REBOOT_NEEDED" in (out or "")
        line = f"  {mark} {role} {n}"
        if rb_marker:
            line += " — *reboot required*"
            reboot_needed.append(n)
        if not ok:
            line += f" — {(err or out)[:140]}"
        lines.append(line)

    if reboot_needed:
        lines.append("")
        lines.append(f"🔁 reboot-required on: {', '.join(reboot_needed)}")
        # Pre-reboot gate (t_cdeee1af): a kernel installed by this very apt
        # run is not booted yet — the SAME installed-not-booted check must
        # pass on every node BEFORE the chain may reboot anything. Refusing
        # the chain changes nothing: /cluster-reboot never fires.
        pre = [(n, r) for n in reboot_needed
               for r in _node_unbooted_kernel_refusals(n)]
        if pre:
            lines.append("")
            lines.append("⛔ reboot chain REFUSED — installed kernel without "
                         "a matching nvidia module:")
            for n, reason in pre:
                lines.append(f"  ❌ {n}: {reason}")
            lines.append("")
            lines.append("/cluster-reboot NOT fired — nothing rebooted. "
                         "Install/pin the nvidia module package for the "
                         "kernel above, then run `/cluster-reboot confirm`.")
            return "\n".join(lines)
        lines.append("Chaining → `/cluster-reboot confirm` …")
        chain = cmd_cluster_reboot("confirm")
        lines.append("")
        lines.append(chain)
    else:
        lines.append("")
        lines.append("No reboot required. Done.")
    return "\n".join(lines)


def cmd_cluster_prune(raw_args):
    """Macro: full cluster recycle — down → docker-prune → apt-upgrade → restart.

    Confirm-first; one confirm runs the whole chain. The gateway runs on the Mac
    host (separate from cluster nodes), so it survives any cluster reboot. If
    step 3 chains a reboot, this macro waits for SSH on all nodes to come back
    before firing /cluster-restart so the template re-applies onto live hosts."""
    if not _confirmed(raw_args):
        return ("⚠️ *Confirm cluster prune* (macro)\n\n"
                "Sequence (each step auto-confirmed):\n"
                "  1. /cluster-down — stop all vLLM\n"
                "  2. /cluster-docker-prune — `docker system prune -af` per node\n"
                "  3. /cluster-apt-upgrade — apt update+upgrade; may chain reboot\n"
                "  4. wait for SSH back on all nodes (if step 3 rebooted)\n"
                "  5. /cluster-restart — re-apply template (always)\n\n"
                "Gateway lives on the Mac host so it survives cluster reboots. "
                "Total time: ~5-10 min without kernel update, ~15-20 min with.\n\n"
                "Run `/cluster-prune confirm` to execute.")

    lines = ["🧼 *HSCC cluster-prune (macro)*", ""]

    lines.append("--- step 1: /cluster-down ---")
    lines.append(cmd_cluster_down("confirm"))
    lines.append("")

    lines.append("--- step 2: /cluster-docker-prune ---")
    lines.append(cmd_cluster_docker_prune("confirm"))
    lines.append("")

    lines.append("--- step 3: /cluster-apt-upgrade ---")
    apt_out = cmd_cluster_apt_upgrade("confirm")
    lines.append(apt_out)
    lines.append("")

    # If apt-upgrade chained a reboot, decide what to do post-reboot based on
    # where the gateway lives:
    #   - gateway on cluster node (e.g. orch host): orch reboot kills us →
    #     can't continue → SKIP cluster-restart, advise manual run
    #   - gateway off-cluster (Mac host etc.): we survive → wait for SSH back
    #     on all nodes, THEN fire cluster-restart for template reapply
    if "reboot-required on:" in apt_out:
        if cmdlib.gateway_on_cluster():
            lines.append("--- step 4: /cluster-restart SKIPPED ---")
            lines.append("Gateway runs ON a cluster node — reboot will kill it. "
                         "Cluster is rebooting; run `/cluster-restart confirm` "
                         "manually once gateway returns + nodes are back.")
            return "\n".join(lines)

        # Gateway off-cluster: safe to wait + re-apply template
        units = cmdlib.read_units()
        orch = cmdlib.orchestrator_unit(units)
        workers = cmdlib.worker_units(units)
        all_nodes = []
        if orch and cmdlib.unit_node(orch):
            all_nodes.append(cmdlib.unit_node(orch))
        for w in workers:
            n = cmdlib.unit_node(w)
            if n:
                all_nodes.append(n)
        lines.append("--- step 4: wait for SSH back on all nodes ---")
        results = {}
        for n in all_nodes:
            ok = cmdlib.wait_for_ssh_back(n, max_wait=240, probe_interval=5)
            mark = "✅" if ok else "❌"
            results[n] = ok
            lines.append(f"  {mark} {n}: {'back' if ok else 'TIMEOUT (still rebooting?)'}")
        lines.append("")
        all_back = all(results.values())
        if not all_back:
            lines.append("⚠️ Some nodes did not return within 4 min. Investigate before "
                         "re-applying template. Run `/cluster-restart confirm` manually "
                         "once all nodes are back.")
            return "\n".join(lines)

    lines.append("--- step 5: /cluster-restart ---")
    lines.append(cmd_cluster_restart("confirm"))
    return "\n".join(lines)


def cmd_template(raw_args):
    """List / preview / validate / apply cluster templates from chat.
    Usage: /template [list|status|validate <name>|preview <name>|apply <name> [confirm] [--force-recreate]]"""
    parts = (raw_args or "").split()
    sub = parts[0] if parts else "list"
    if sub == "apply":
        if len(parts) < 2:
            return "Usage: /template apply <name> [confirm] [--force-recreate]"
        argv = ["x", "apply", parts[1]] + (["--confirm"] if _confirmed(raw_args) else [])
        if "--force-recreate" in parts or "--recreate-on-change" in parts:
            argv.append("--force-recreate")
    elif sub in ("preview", "validate"):
        if len(parts) < 2:
            return f"Usage: /template {sub} <name>"
        argv = ["x", sub, parts[1]]
        if sub == "validate":
            argv += [a for a in parts[2:] if a.startswith("--")]
    elif sub in ("list", "status"):
        argv = ["x", sub]
    else:
        return ("Usage: /template [list|status|validate <name>|preview <name>|"
                "apply <name> [confirm] [--force-recreate]]")
    res = cmdlib.template_cli(argv)
    return ("📦 *HSCC template*\n```\n"
            + _theme.render_json(res, max_chars=3000)
            + "\n```")


def cmd_workers_up(raw_args):
    """Bring up only down keepalive workers — never touch the orchestrator.

    Non-destructive: only starts what is down, no confirm step needed."""
    units = cmdlib.read_units()
    workers = cmdlib.keepalive_worker_units(units)
    if not workers:
        return "⚠️ No keepalive worker units in serving.json — nothing to check."

    lines = ["🔧 *HSCC workers-up*", ""]
    for w in workers:
        node = cmdlib.unit_node(w)
        label = w.get("id") or node
        if cmdlib.check_unit_health(node, w.get("port")):
            lines.append(f"  ✅ {label} @ {node}: already online")
        else:
            res = cmdlib.restart_one(w)
            if res["ok"]:
                lines.append(f"  ♻️  {label} @ {node}: launched")
            else:
                lines.append(f"  ❌ {label} @ {node}: failed — {res.get('error', '?')}")
    return "\n".join(lines)


def _operator_verbs_allowed(ctx) -> bool:
    """May THIS home register the operator slash commands? (R3/D-B gate, t_e98c6ad4)

    The verbs are the operator's wedge path — they run in the gateway, not by a
    model — and the gateway lives in the root home, so this is the ONE surface
    R3 leaves at the root: ``<main>``-or-root, and never a worker profile (a
    worker that somehow loads this plugin must not be handed ``/cluster-reboot``).
    The cluster TOOL catalog is a different question with a stricter answer
    (``<main>`` only) — see ``hscc-cluster/orch_message.cluster_tools_allowed``.

    The answer comes from ``hscc-roles/main_orch.plugin_commands_allowed``, the
    one resolver the ruling (docs/audits/2026-11-23-main-only-surface.md §6
    D-A/D-B) allows to decide which home is which. Reaching it by sibling path
    is the S1 pattern used by ``hscc-cluster/orch_message.py:258-288`` and
    ``hscc_daemon/main_wakeups.py`` — the deployed plugin tree keeps
    ``hscc-roles`` next to this plugin. Fail-open whenever it cannot be reached
    or cannot answer: no resolver is no gate, and a silently missing
    ``/orch-restart`` is exactly the failure this plugin exists to prevent.
    """
    import os
    import sys
    roles = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "hscc-roles")
    added = None
    try:
        import main_orch  # noqa: F401  (already importable)
    except ImportError:
        if os.path.isdir(roles) and roles not in sys.path:
            sys.path.insert(0, roles)
            added = 0
        try:
            import main_orch  # noqa: F401
        except ImportError:
            return True                     # no resolver on the path -> no gate
        finally:
            if added is not None and sys.path[:1] == [roles]:
                sys.path.pop(0)
    try:
        return bool(main_orch.plugin_commands_allowed(ctx))
    except Exception:  # noqa: BLE001 — an unusable resolver must not strip the verbs
        return True


def register(ctx) -> None:
    # t_e98c6ad4 (R3/D-B): the operator slash verbs are <main> + the operator
    # root home (the gateway wedge path). This plugin registers no hooks, so a
    # denied home registers nothing at all.
    if not _operator_verbs_allowed(ctx):
        return
    ctx.register_command(
        name="cluster", handler=cmd_cluster,
        description="Show HSCC cluster status (orchestrator + workers, live health).",
    )
    ctx.register_command(
        name="status", handler=cmd_status,
        description="Rich HSCC dashboard: topology, free-VRAM, proxy, daemon, template.",
    )
    ctx.register_command(
        name="orch-restart", handler=cmd_orch_restart,
        description="Restart the orchestrator vLLM (confirm-first). Not `hscc orch inject` "
                    "(types into a pane) and not the `orch_message` tool (a queued nudge).",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-restart", handler=cmd_cluster_restart,
        description="Recover the cluster by re-applying the active template (confirm-first).",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-reboot", handler=cmd_cluster_reboot,
        description="Reboot all nodes (workers parallel, orchestrator last) — confirm-first.",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-down", handler=cmd_cluster_down,
        description="Stop all vLLM units cluster-wide (hosts stay up) — confirm-first.",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-docker-prune", handler=cmd_cluster_docker_prune,
        description="docker system prune -af on every node (volumes preserved) — confirm-first.",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-apt-upgrade", handler=cmd_cluster_apt_upgrade,
        description="apt update+upgrade across cluster; chains to /cluster-reboot if needed.",
        args_hint="confirm",
    )
    ctx.register_command(
        name="cluster-prune", handler=cmd_cluster_prune,
        description="Macro: down → docker-prune → apt-upgrade → restart (confirm-first).",
        args_hint="confirm",
    )
    ctx.register_command(
        name="heal", handler=cmd_heal,
        description="Heal unhealthy workers; advise on orchestrator wedge (confirm-first). "
                    "Not `hscc heal-status`: that lists heal-breaker strikes.",
        args_hint="confirm",
    )
    ctx.register_command(
        name="template", handler=cmd_template,
        description="List/status/validate/preview/apply cluster templates.",
        args_hint="list|status|validate <name>|preview <name>|apply <name> [confirm]",
    )
    ctx.register_command(
        name="workers-up", handler=cmd_workers_up,
        description="Bring up down keepalive workers only (non-destructive, no confirm).",
    )
