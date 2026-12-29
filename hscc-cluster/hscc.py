#!/usr/bin/env python3
"""
Hermes Spark Cluster Control (HSCC) — Cluster Management Plugin

Usage: hscc-cluster <command> [args]

Commands:
  cluster-status   Show running workloads and idle hosts
  hosts            List all cluster hosts and saved clusters
  monitor          Single snapshot of CPU/RAM/GPU metrics
  jobs             List all sparkrun jobs running
  stop <id>        Stop a running workload by container ID
  down [--dry-run] Stop ALL sparkrun workloads across the fleet
  up   [--dry-run] Start every unit in serving.json (orch + keepalive)
  info             Detailed cluster configuration
  orch inject <p> "<msg>" [--mode auto|plain|queue|steer] [--dry-run] [--json]
                   Inject a message into a running Hermes REPL pane (repl_inject)
  orch waker status|enable|disable [--json]
                   The built-in orchestrator waker (daemon-resident, W3):
                   status = enabled + last tick + per-board pending + audit tail
"""

import sys
import json
import shlex
import subprocess
import os
import argparse

import _theme  # guarded themed render helper (peer cli_theme + neutral fallback)

# ── Template subcommand ────────────────────────────────────────────────────

def cmd_cluster_template():
    """Route cluster-template commands to the template engine."""
    from cluster_template_cli import cmd_cluster_template as _cmd
    return _cmd(sys.argv[2:])

# ── Constants ─────────────────────────────────────────────────────────────

SPARKRUN = "sparkrun"  # logical name / last-resort fallback — never exec argv[0] directly; use _sparkrun_argv()
CLUSTER_JSON = os.path.expanduser("~/.hscc/cluster.json")


def _load_daemon_sparkrun_bin():
    """Import the daemon's ``sparkrun_bin`` module (hscc_daemon/sparkrun_bin.py).

    Sibling-plugin import, the exact rule of :func:`_load_daemon_serving`:
    try ``hscc_daemon`` as an importable package first (the unified CLI has
    it on ``sys.path`` when it drives this engine as a library), then add
    the repo root for the standalone ``hscc-cluster`` entry. Returns the
    module, or None when the daemon plugin is not deployed next to this one.
    """
    try:
        from hscc_daemon import sparkrun_bin
        return sparkrun_bin
    except Exception:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        try:
            from hscc_daemon import sparkrun_bin
            return sparkrun_bin
        except Exception:
            return None


def _sparkrun_argv(*args):
    """Build a sparkrun argv whose argv[0] is resolvable right now.

    Finding 12 (card t_90f3e980): this engine shipped the literal
    ``["sparkrun", ...]`` everywhere while the daemon had long since moved to
    ``hscc_daemon/sparkrun_bin.py`` — so an operator's ``HSCC_SPARKRUN_BIN``
    override and a service-managed PATH that omits ``~/.local/bin`` were both
    silently ignored here: a "neutralizing" override still got production
    sparkrun. One resolver, both surfaces — the daemon's. When the daemon
    plugin cannot be imported, or resolution finds nothing, the bare name is
    kept and the subprocess fails the same loud ``[Errno 2]`` way it does
    today (never a silent no-op).

    Verbs that must answer with a dict (not raise) use
    :func:`_sparkrun_argv_or_error` instead — it short-circuits the
    resolvably-absent case to an error payload WITHOUT exec'ing anything,
    which is the other half of the override law: ``HSCC_SPARKRUN_BIN`` set
    but unusable means sparkrun is ABSENT, never "fall back to PATH and get
    production sparkrun".
    """
    mod = _load_daemon_sparkrun_bin()
    if mod is None:
        return [SPARKRUN, *args]
    return mod.argv(*args)


def _sparkrun_argv_or_error(*args):
    """``(argv, None)`` when sparkrun resolves, ``(None, error_dict)`` when
    the resolver can PROVE it is absent — no exec attempted either way.

    The error dict carries run_cmd's failure keys (``success`` False,
    ``returncode`` None, ``error`` text), so every caller-side rule — the
    renderers' ``error`` key, the API's ``_is_error_dict`` — rules it exactly
    like a failed subprocess. When the daemon plugin is not importable
    (standalone deploy of this plugin alone) the resolver cannot judge
    absence, so the bare-name argv passes through and exec fails loudly as
    before.
    """
    mod = _load_daemon_sparkrun_bin()
    if mod is None:
        return [SPARKRUN, *args], None
    cli = mod.sparkrun_cli()
    if cli is None:
        # Round-1 review (PR #1189): name HSCC_SPARKRUN_BIN only when the
        # operator actually set it — with the var unset the old unconditional
        # clause ended the message in an empty "(... names an unusable path: )".
        override = os.environ.get("HSCC_SPARKRUN_BIN", "").strip()
        error = "sparkrun not found — no CLI on PATH or at a known install location"
        if override:
            error += f" (HSCC_SPARKRUN_BIN names an unusable path: {override})"
        return None, {
            "success": False,
            "returncode": None,
            "error": error,
        }
    return mod.argv(*args), None


# ── Helpers ───────────────────────────────────────────────────────────────

def run_cmd(args, timeout=30, as_json=False):
    """Run a command and return structured output.

    Timeout maps to returncode 124 (the `timeout(1)` convention clusterlib
    .run_cmd also uses) and carries whatever partial output the child had
    written — a per-unit launch report needs that tail as evidence, not an
    empty dict (t_be4b94ca).
    """
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout
        )
        output = result.stdout.strip()
        error = result.stderr.strip()
        rc = result.returncode
        resp = {"success": rc == 0, "returncode": rc, "output": output}
        if error:
            resp["error"] = error
        if as_json and output:
            try:
                resp["json"] = json.loads(output)
            except json.JSONDecodeError:
                pass
        return resp
    except subprocess.TimeoutExpired as e:
        partial = (e.output or b"").decode("utf-8", "replace") if isinstance(e.output, bytes) else (e.output or "")
        partial_err = (e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        resp = {"success": False, "returncode": 124,
                "error": f"command timed out after {timeout}s",
                "output": partial.strip(), "command": args}
        if partial_err.strip():
            resp["error"] = f"{resp['error']}\n{partial_err.strip()}"
        return resp
    except FileNotFoundError:
        return {"success": False, "error": f"command not found: {args[0]}", "command": args}


def read_json_file(path):
    """Read and parse a JSON file, returning None on failure."""
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


# ── Commands ──────────────────────────────────────────────────────────────

def _job_host_ip(stripped):
    """Return the node IP of a Job-block host line, or None.

    Host lines under a ``Job:`` block carry a label column then the address:
    ``node_0     192.0.2.1     Up 12 hours    <image>`` (or ``solo`` for a
    single-container job). The idle-section lines (``  192.0.2.11``) have no
    label column, so requiring a dot-free first token and a dotted second
    token separates the two classes. (t_db6a32da)
    """
    parts = stripped.split()
    if len(parts) < 2:
        return None
    label, addr = parts[0], parts[1]
    if "." in label or "." not in addr:
        return None
    return addr


def cmd_cluster_status():
    """Show running workloads and idle hosts on the DGX Spark cluster."""
    argv, absent = _sparkrun_argv_or_error("status")
    result = run_cmd(argv, timeout=15) if absent is None else absent
    if not result.get("success"):
        # Finding 4 (card t_90f3e980). This used to read ONLY ``output`` and
        # parse it — a failed or missing sparkrun yielded an empty parse, and
        # the operator got "no running workloads" with exit 0: the one verb
        # they actually run was the lying one, while jobs/monitor were honest.
        # The failure case may only ADD keys (the apps and
        # hscc-api/routes_cluster.py decode the success shape; the API's
        # ``_is_error_dict`` promotes an ``error`` payload to its failure
        # envelope); every renderer already turns an ``error`` key into a red
        # panel + rc 1.
        rc = result.get("returncode")
        return {
            "error": result.get("error")
            or (f"sparkrun exited {rc}" if rc is not None else "sparkrun failed"),
            "success": False,
            "returncode": rc,
            "workloads": [],
            "idle_hosts": [],
            "total_hosts": 0,
            "raw_output": result.get("output", ""),
        }
    output = result.get("output", "")
    
    workloads = []
    idle_hosts = []
    total_hosts = 0
    # Host lines of the ``Job:`` block currently being read (None outside a
    # block). The SAME loop that yields name/tp/pp/container_id pairs each
    # job with the nodes it runs on — the unit→node edge clients cannot get
    # from anywhere else (t_db6a32da). The list object is shared with the
    # workload dict, so later host lines of the block land in its ``nodes``.
    current_nodes = None
    
    for line in output.split("\n"):
        stripped = line.strip()
        if not stripped:
            current_nodes = None  # a blank line closes the Job block
            continue
        if stripped.startswith("Idle"):
            current_nodes = None  # the idle section is never inside a block
            continue
        
        # Job line: "Job: @official/qwen3.6...  [1b6e77192e59]  (1 container(s))"
        if stripped.startswith("Job:"):
            parts = stripped.split()
            name = parts[1] if len(parts) > 1 else "?"
            # Extract tp/pp — handle "(tp=1," and "pp=1)" parsing
            tp = pp = "?"
            for p in parts:
                if "tp=" in p:
                    tp = p.strip("(),").split("=")[1]
                if "pp=" in p:
                    pp = p.strip("(),").split("=")[1]
            # Extract container ID
            container_id = "?"
            for p in parts:
                if p.startswith("[") and p.endswith("]"):
                    container_id = p.strip("[]")
                    break
            current_nodes = []
            workloads.append({
                "name": name,
                "tp": tp,
                "pp": pp,
                "container_id": container_id,
                # Optional/additive (t_db6a32da): the host lines of this
                # job's block, in order, de-duplicated. A tp=2 job
                # legitimately lists BOTH nodes.
                "nodes": current_nodes,
            })
        # Solo host line: "  solo       192.0.2.10                           Up 26 minutes             sparkrun-eugr-vllm"
        elif "solo" in stripped and "." in stripped and ("Up " in stripped or "since" in stripped.lower()):
            parts = stripped.split()
            for i, p in enumerate(parts):
                if p == "solo" and i+1 < len(parts):
                    ip = parts[i+1]
                    total_hosts += 1
                    if current_nodes is not None and ip not in current_nodes:
                        current_nodes.append(ip)
                    break
        # "  192.0.2.11" — check raw line for indentation
        elif line.startswith("  ") and stripped.count(".") >= 3 and not stripped.startswith(("logs:", "stop:", "solo")):
            idle_hosts.append(stripped)
            total_hosts += 1
            if current_nodes is not None:
                ip = _job_host_ip(stripped)
                if ip is not None and ip not in current_nodes:
                    current_nodes.append(ip)
        # Total line: "Total: 1 container(s) across 4 host(s)"
        elif stripped.startswith("Total:"):
            current_nodes = None
            try:
                parts = stripped.split()
                for i, p in enumerate(parts):
                    if p.endswith("host(s)") and i-1 >= 0:
                        total_hosts = int(parts[i-1])
            except (ValueError, IndexError):
                pass
    
    if total_hosts == 0:
        total_hosts = len(workloads) + len(idle_hosts)
    
    return {
        "workloads": workloads,
        "idle_hosts": idle_hosts,
        "total_hosts": total_hosts,
        "raw_output": output,
    }


def cmd_hosts():
    """List all cluster hosts, saved clusters, and live status."""
    argv, absent = _sparkrun_argv_or_error("cluster", "list")
    cluster_list = run_cmd(argv) if absent is None else absent
    argv, absent = _sparkrun_argv_or_error("status")
    status = run_cmd(argv) if absent is None else absent

    hosts = []
    cluster_data = read_json_file(CLUSTER_JSON)
    if cluster_data:
        for host in cluster_data.get("workers", []):
            hosts.append({
                "id": host.get("id"),
                "name": host.get("name"),
                "ip": host.get("ip"),
                "role": host.get("role"),
                "ssh_user": host.get("sshUser"),
            })
        gateway = cluster_data.get("gateway", {})
        if gateway:
            hosts.append({
                "id": gateway.get("id"),
                "name": gateway.get("name"),
                "ip": gateway.get("ip"),
                "role": gateway.get("role"),
                "ssh_user": gateway.get("sshUser"),
            })
        for nas in cluster_data.get("nasDevices", []):
            hosts.append({
                "id": nas.get("id"),
                "name": nas.get("hostname"),
                "ip": nas.get("ip"),
                "role": "nas",
                "ssh_user": nas.get("sshUser"),
            })

    out = {
        "saved_clusters": cluster_list,
        "live_status": status,
        "hosts": hosts,
    }
    # Finding 13 (card t_90f3e980). This verb used to exit 0 with BOTH sparkrun
    # reads failed — the raw failed run_cmd dicts printed green, so "nothing
    # collected" was indistinguishable from a healthy listing for automation.
    # A total failure (neither read succeeded) is marked with an ``error`` key
    # — the one key every surface here already rules on: the unified renderer
    # (cluster_render.render_hosts) and the standalone ``_emit_result`` both
    # print an error panel + rc 1, and the API's ``_is_error_dict`` promotes it
    # to the degraded envelope. The hosts from cluster.json stay in the payload
    # (additive only); a PARTIAL failure (one read good) stays green — one
    # honest source still answered.
    if not cluster_list.get("success") and not status.get("success"):
        reasons = [d.get("error") or f"sparkrun exited {d.get('returncode')}"
                   for d in (cluster_list, status)]
        out["error"] = "both sparkrun reads failed: " + "; ".join(
            str(r) for r in reasons)
    return out


def cmd_monitor():
    """Single snapshot of CPU/RAM/GPU metrics across all nodes."""
    try:
        # Shell=True string: shlex-quote every token of the RESOLVED argv so
        # an override path with spaces stays one token.
        argv, absent = _sparkrun_argv_or_error("cluster", "monitor",
                                              "--simple", "--json")
        if absent is not None:
            return {"success": False, "error": absent["error"]}
        shell_cmd = "timeout 3 " + " ".join(shlex.quote(t) for t in argv)
        result = subprocess.run(
            shell_cmd,
            shell=True, capture_output=True, text=True, timeout=10
        )
        output = result.stdout.strip()
        if output:
            first_line = output.split("\n")[0]
            try:
                return {"success": True, "output": first_line, "json": json.loads(first_line)}
            except json.JSONDecodeError:
                return {"success": False, "error": "Failed to parse monitor output", "output": first_line}
        return {"success": False, "error": "No monitor output received"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Monitor command timed out after 10s"}
    except FileNotFoundError:
        return {"success": False, "error": "sparkrun not found or timeout not installed"}


def cmd_jobs():
    """List all sparkrun jobs currently running on the cluster."""
    argv, absent = _sparkrun_argv_or_error("cluster", "status")
    return run_cmd(argv) if absent is None else absent


def cmd_stop(container_id):
    """Stop a running sparkrun workload by container ID.

    Refuses (without shelling out) when the id is missing or looks like a
    flag: `--help`, `-h`, `--dry-run`, an empty string. B6 (audit
    t_7b0f65c8, card t_875c5019) measured `hscc cluster stop --help` reaching
    this function with `--help` as the container id and executing
    `sparkrun stop --help` — a help request invoking a MUTATING verb. The
    unified CLI now intercepts `--help` before dispatch, but this is the
    second line of defence and the only one that also covers the standalone
    `hscc-cluster stop <id>` entry: a destructive verb runs only on an
    argument that can actually name a container.
    """
    cid = (container_id or "").strip()
    if not cid or cid.startswith("-"):
        return {
            "success": False,
            "error": (f"a container id is required, got {container_id!r}"
                      if cid else "a container id is required"),
            "usage": "hscc cluster stop <container-id> "
                     "(ids: hscc cluster status)",
        }
    argv, absent = _sparkrun_argv_or_error("stop", cid)
    if absent is not None:
        return absent
    return run_cmd(argv, timeout=30)


def _load_daemon_serving():
    """Import the daemon's ``serving`` module (hscc_daemon/serving.py).

    ``serving`` owns serving.json topology + the fleet down/up builders. It is
    a sibling plugin (hscc_daemon) of this one; when this plugin is driven as
    a library by the daemon CLI, ``hscc_daemon`` is already on ``sys.path``.
    When driven standalone, add the repo root so the sibling package resolves.
    Returns the module, or None (the callers abort) if it cannot be imported.
    """
    try:
        from hscc_daemon import serving
        return serving
    except Exception:
        # Standalone fallback: add the repo root (parent of hscc_daemon) to path.
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        try:
            from hscc_daemon import serving
            return serving
        except Exception as e:
            return None


def _load_daemon_orch_waker():
    """Import the daemon's ``orch_waker`` module (hscc_daemon/orch_waker.py).

    The SAME module the daemon loop ticks and the doctor check reads — that is
    the point of routing the CLI through it rather than parsing a file here:
    one loader, one writer, no way for `hscc orch waker enable` to disagree
    with what the running daemon reads. Sibling-plugin import, same rule as
    :func:`_load_daemon_serving`; returns the module or None when the daemon
    plugin is not deployed next to this one.
    """
    try:
        from hscc_daemon import orch_waker
        return orch_waker
    except Exception:
        # Standalone fallback: add the repo root (parent of hscc_daemon).
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        try:
            from hscc_daemon import orch_waker
            return orch_waker
        except Exception:
            return None


def _fleet_op_timeout_seconds():
    """Generous subprocess timeout for a full fleet start/stop.

    A fleet `sparkrun run` on real hardware takes far longer than a quick
    status call: the launch phase alone is 40s+ (before the model even begins
    loading) and a model load can take minutes. run_cmd's default timeout=30 is
    for quick status calls and would kill a fleet start every time. Size the
    subprocess timeout against the daemon's model-load grace window
    (lifecycle.VLLM_LOAD_GRACE_MINUTES, default 20 ⇒ 1200s) — reusing that
    natural knob rather than inventing a new one. Falls back to 1200s if the
    daemon can't be imported (standalone mode).

    This is the budget for WHOLE-FLEET operations (`cluster down`). The
    per-unit LAUNCH phase of `cluster up` uses _launch_phase_timeout_seconds()
    instead — a `--no-follow --ensure` launch must RETURN in seconds, and
    reusing this 1200s window is what made the 2026-10-22 hung launch look
    "forever" (t_be4b94ca).
    """
    try:
        from hscc_daemon import lifecycle
        return getattr(lifecycle, "VLLM_LOAD_GRACE_MINUTES", 20) * 60
    except Exception:
        return 1200


# t_be4b94ca (2026-10-22 cooldown): `sparkrun run ... --no-follow --ensure`
# must RETURN once the containers are up — the model load happens afterwards
# and is watched by the daemon, not by this CLI. The operator observed a
# launch stuck 19 min / 8 min on a unit that ALREADY answered /v1/models 200.
# A dedicated launch-phase budget, sized to the slowest honest launch
# (operator's hand-run parallel launches returned in ~3 min worst case), keeps
# one hung unit from eating the fleet window. Overridable for slow fleets.
LAUNCH_PHASE_TIMEOUT_DEFAULT_S = 180


def _launch_phase_timeout_seconds():
    """Per-unit budget for the LAUNCH phase of `cluster up` (t_be4b94ca).

    Deliberately NOT the model-load grace: this covers the `sparkrun run
    --no-follow --ensure` call returning, not the weights loading. Env
    HSCC_CLUSTER_UP_LAUNCH_TIMEOUT overrides (garbage falls back to the
    default rather than disabling the bound).
    """
    raw = os.environ.get("HSCC_CLUSTER_UP_LAUNCH_TIMEOUT", "")
    try:
        value = int(raw) if raw else LAUNCH_PHASE_TIMEOUT_DEFAULT_S
    except ValueError:
        value = LAUNCH_PHASE_TIMEOUT_DEFAULT_S
    return value if value > 0 else LAUNCH_PHASE_TIMEOUT_DEFAULT_S


def models_probe_fn(url, timeout=2):
    """GET + parse one unit's own /v1/models (t_be4b94ca, fix 2).

    Delegates to the daemon's proven body-parsing probe (health
    ._proxy_models_probe — "a bare reachability check is not health").
    Returns {"ok", "models", "error"}; NEVER raises. Tests monkeypatch this
    module-level name (the seam), exactly like _launch_guard_status_fn.
    """
    try:
        from hscc_daemon import health as _h
        return _h._proxy_models_probe(url, timeout=timeout)
    except Exception as e:  # daemon unimportable / probe blew up: not serving
        return {"ok": False, "models": [], "error": str(e)}


# Per-node probe budget for the already-serving skip. A live vLLM answers in
# milliseconds; the point is a FAST pre-flight, not a health verdict — on any
# error we launch anyway (fail-open: --ensure makes the launch itself safe).
_UNIT_PROBE_TIMEOUT_S = 2


def _unit_already_serving(entry):
    """(True, served_models) iff EVERY node in the unit's span answers its own
    /v1/models with a parseable NON-EMPTY catalogue; else (False, []).

    Every span node, not just the head: a TP group only serves on the head
    once ALL peers joined — a lone responder is mid-formation, not serving.
    Non-empty body: HTTP 200 + {"data": []} is the hollow-catalogue shape
    (2026-10-11) — reachable and serving nothing is NOT already-up.
    """
    served = []
    for node in entry["nodes"]:
        url = f"http://{node}:{entry['port']}/v1/models"
        try:
            res = models_probe_fn(url, timeout=_UNIT_PROBE_TIMEOUT_S)
        except Exception:
            return False, []
        if not res.get("ok") or not (res.get("models") or []):
            return False, []
        served.extend(res.get("models") or [])
    return True, sorted(set(served))


def _launch_unit(entry, dry_run, guard_status, launch_timeout, daemon_health):
    """One plan entry -> its issued-report dict (guard, skip decision made by
    the caller; this function REFUSES or LAUNCHES, never both).

    A2 launch guard first (same single prefetched status for every unit),
    then the launch under the launch-phase timeout. The report ALWAYS names
    its unit and carries the combined output tail — a timeout (run_cmd ->
    returncode 124) is reported as a failed unit, not a swallowed one.
    """
    unit_id = entry["unit_id"]
    cmd = entry["cmd"]
    if not dry_run:
        for host in entry["nodes"]:
            if not daemon_health._guard_launch_or_refuse(
                    host, entry["port"], entry["nodes"],
                    "cluster-up", unit_id, status=guard_status):
                out = (f"launch guard refused {unit_id} on {host} "
                       f"(see daemon log; alert sent)")
                return {"success": False, "refused": True, "unit_id": unit_id,
                        "cmd": cmd, "command": cmd, "output": out}
    res = _run_or_print(cmd, dry_run, timeout=launch_timeout)
    if dry_run:
        return res
    res["unit_id"] = unit_id
    res.setdefault("command", cmd)
    if res.get("returncode") == 124:
        res["timed_out"] = True
    # One report tail covering BOTH streams (run_cmd captured them separately):
    # what an operator pastes into the incident channel.
    combined = "\n".join(p for p in (res.get("output", ""), res.get("error", ""))
                         if p)
    res["output"] = combined[-2000:]
    return res


def _run_or_print(cmd, dry_run, timeout=None):
    """Print the command; execute it unless ``dry_run``. Returns a result dict.

    ``cmd`` is a list of argv tokens. Always prints the exact command line.
    With ``dry_run`` prints ``--dry-run: not executing`` and returns
    ``{"dry_run": True, "command": cmd, "issued": []}`` — nothing is run. The
    real path runs via ``run_cmd`` (which captures BOTH stdout and stderr, so a
    failure is diagnosable without a manual probe). ``timeout`` defaults to a
    generous fleet-op timeout — these call sites issue `sparkrun run`/`stop`
    for the whole fleet, which take far longer than the 30s default meant for
    quick status calls.
    """
    print(f"Will run: {' '.join(cmd)}")
    if dry_run:
        print("  --dry-run: not executing")
        return {"dry_run": True, "command": cmd, "issued": []}
    res = run_cmd(cmd, timeout=timeout if timeout is not None
                  else _fleet_op_timeout_seconds())
    return {
        "success": bool(res.get("success", res.get("ok", False))),
        "returncode": res.get("returncode"),
        "command": cmd,
        "output": res.get("output", ""),
        "error": res.get("error", ""),
    }


def _post_boot_module():
    """Import the daemon's post_boot module, or None when unavailable.

    Best-effort on purpose: the expected_up marker is an ENHANCEMENT to the
    fleet verbs — a post_boot import failure must never break `cluster up`
    or `cluster down` (same tolerance the daemon gives its own startup hooks).
    """
    try:
        from hscc_daemon import post_boot
        return post_boot
    except Exception:
        try:
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            from hscc_daemon import post_boot
            return post_boot
        except Exception:
            return None


# ── "already down" classification (t_1244b3b4, D6) ───────────────────────
#
# A ``down`` verb whose fleet held nothing is a SUCCESS for the operator, but
# sparkrun's CLI exits 1 on several of those paths (see the note on
# ``_benign_no_workloads_note``), and the raw exit code is what ``success``
# reports. These markers let the renderer say OK + why, WITHOUT touching the
# ``--json`` contract: ``success`` keeps meaning "sparkrun exited 0" (the
# daemon, scripts and the iOS console dump this dict raw), and the verdict is
# carried in the ADDITIVE ``benign_no_workloads`` / ``benign_note`` keys.
_ALREADY_DOWN_MARKERS = (
    # sparkrun/api/_resolve.py:477 JobNotFound — the per-host shape that lands
    # in StopAllResult.hosts_failed (_stop_all.py:240-242) while the other
    # hosts stopped fine.
    "no running workload matches intent",
    # sparkrun/cli/_stop_logs.py:217
    "no sparkrun containers running",
    # sparkrun/cli/_stop_logs.py:215 (only benign when NO real error rides
    # along with it — see the real-failure markers below)
    "no sparkrun containers found",
    "no containers running",
    "no containers found",
    "nothing to stop",
    "already stopped",
    "already down",
)

# Anything with one of these is a genuine failure even when an already-down
# line is present too: an unqueryable host is NOT "nothing was running"
# (sparkrun's own docstring in api/_stop_all.py says so — it may be running
# containers we never saw).
_REAL_FAILURE_MARKERS = (
    "permission denied",
    "permission-denied",
    "authentication",
    "auth failed",
    "unauthorized",
    "ssh:",
    "ssh_exchange",
    "could not resolve hostname",
    "connection refused",
    "network is unreachable",
    "host is down",
    "no route to host",
    "timed out",
    "timeout",
    "docker: ",
    "docker daemon",
    "command not found",
    "traceback (most recent call last)",
    "cannot determine running workloads",
    "teardown did not run",
    "teardown did not confirm",
    # `Error: could not query <host>: …` (sparkrun/cli/_stop_logs.py:209-210).
    # Never softened, whatever the reason text: an unqueryable host is NOT
    # "nothing was running" — sparkrun's own comment at :208-209 says it may be
    # running containers we never saw. Same doctrine the sibling slash-verb
    # card adopted for the same shapes (t_3a0bdca9 / PR #256). Note this does
    # NOT match the summary line "hosts that could be queried" (queried, not
    # "could not query"), so the already-down shape itself stays classifiable.
    "could not query",
)

STAY_DOWN_CONFIRMATION = (
    "fleet marked deliberately down — the daemon will not relaunch workers, "
    "the proxy or the notifier until `hscc cluster up`")

#: The reason text THIS surface stamps into the post-boot stay-down record.
#: A DEFAULT, not a constant: `/cluster-down` (hscc-commands) passes its own so
#: the record still names which surface claimed the stay-down, while the marker
#: itself stays the ONE shared record. `hscc_daemon/verify.py` documents that no
#: substring of this text is ever a safety property, so rewording it here is
#: cosmetic — but the CLI wording is pinned verbatim, so it stays as-is.
STAY_DOWN_REASON = "hscc cluster down"


def _benign_no_workloads_note(res):
    """Short note when a nonzero sparkrun exit only says "already down".

    Returns ``None`` (=> render ERROR) unless the combined stdout+stderr of a
    FAILED run matches an already-down shape and carries no real-failure
    signature. The exit code itself is never rewritten here.

    Which shapes this covers, from sparkrun's own exit paths:
      * ``cli/_stop_logs.py:246-247`` ``if not result.success: sys.exit(1)``
        with ``StopAllResult.success`` (``api/_models.py:614-617``) False
        because ``hosts_failed`` holds a per-host ``JobNotFound("No running
        workload matches intent …")`` from ``api/_resolve.py:477`` — caught
        into ``hosts_failed`` at ``api/_stop_all.py:240-242``. That is the
        reported shape: ``Stopped 4 job(s), 4 container(s) across 4 host(s).``
        on stdout AND exit 1 on one clean run.
      * ``cli/_stop_logs.py:213-216`` (nothing discovered + a discovery error)
        and ``:217`` (nothing discovered at all).
    """
    if res.get("success") or res.get("returncode") == 0:
        return None
    text = "\n".join(p for p in (res.get("output", ""), res.get("error", ""))
                     ).lower()
    if not text.strip():
        return None
    if any(m in text for m in _REAL_FAILURE_MARKERS):
        return None
    if not any(m in text for m in _ALREADY_DOWN_MARKERS):
        return None
    return ("nothing to stop — the fleet was already down "
            "(sparkrun exited nonzero on an already-down host)")


def cmd_cluster_down(dry_run=False, reason=STAY_DOWN_REASON):
    """Stop ALL sparkrun workloads across the fleet. ``[--dry-run]``.

    The single source of truth for a full fleet down: issues ONE
    ``sparkrun stop --all`` built by ``serving.fleet_down_cmd()``, scoped to
    the configured cluster. Prints the exact command; ``--dry-run`` prints
    without executing. autodown.teardown() uses this same builder.

    t_bf8577f9 (audit F5): ``/cluster-down`` (hscc-commands) now DELEGATES here
    instead of running its own per-node ``sparkrun stop --all --hosts <node>``
    loop, so the slash surface and this one cannot disagree again — same host
    scope (sparkrun's cluster, not whatever serving.json happened to list), same
    benign-``already down`` classification, same marker bookkeeping. ``reason``
    exists so the delegating surface can still record WHICH surface claimed the
    stay-down; the CLI default keeps the CLI's marker wording byte-identical.
    The marker outcome is also reported in the ADDITIVE ``stay_down_marker`` key
    (``{"cleared", "reason", "error"}``), the same pattern as ``benign_*``:
    ``success`` still means "sparkrun exited 0" for ``--json`` consumers, and a
    caller that renders its own text (the slash verb) does not have to re-read
    this function's ``print`` output to know whether the record was claimed.

    t_576964d5: a real (non-dry-run) down ALSO clears the post-boot
    expected_up marker — this verb IS the operator's "stay down" intent, so
    after it the post-boot pass must never relaunch anything (the fail-safe
    direction: the marker is cleared even when the stop itself failed,
    because "down, no relaunch" is always the safe reading of a deliberate
    `cluster down`). ``--dry-run`` touches nothing.

    t_1244b3b4 (D6 + D1), two output fixes on the same verb:

      1. A nonzero sparkrun exit whose output only says "already down" (a
         per-host ``JobNotFound`` riding along with a clean ``Stopped N
         job(s)…`` line, or nothing running at all) is SUCCESS for a down
         verb. It is reported that way WITHOUT moving the machine contract:
         ``success`` stays "sparkrun exited 0" and the verdict rides in the
         ADDITIVE ``benign_no_workloads`` / ``benign_note`` keys that
         ``_human_lines`` renders as OK + the note (see
         ``_benign_no_workloads_note`` for the exact sparkrun shapes).
      2. After a REAL down that successfully cleared the marker, one
         confirming line names the stay-down the operator just claimed
         (``STAY_DOWN_CONFIRMATION``) — including when nothing needed
         stopping. The WARN path is unchanged and prints no confirmation,
         because nothing was claimed; ``--dry-run`` prints nothing extra.
    """
    serving = _load_daemon_serving()
    if serving is None:
        return {"error": "cannot import hscc_daemon.serving (fleet down "
                         "requires the daemon's serving module)"}
    cmd = serving.fleet_down_cmd()
    res = _run_or_print(cmd, dry_run)
    if dry_run:
        return res
    note = _benign_no_workloads_note(res)
    if note:
        res["benign_no_workloads"] = True
        res["benign_note"] = note
    pb = _post_boot_module()
    cleared = False
    marker_error = None
    if pb is None:
        marker_error = "hscc_daemon.post_boot is not importable from this install"
    else:
        try:
            pb.clear_expected_up(reason)
            cleared = True
        except Exception as e:
            marker_error = str(e)
            print(f"WARN: expected_up marker clear failed: {e}")
    # Additive (t_bf8577f9): the record's outcome, for a caller that renders its
    # own text. Nothing here changes `success` — see the docstring.
    res["stay_down_marker"] = {"cleared": cleared, "reason": reason,
                               "error": marker_error}
    if cleared:
        print(STAY_DOWN_CONFIRMATION)
    return res


# ── NODE-PAUSE SKIP SEAM (t_3b909c61) ──────────────────────────────────────
#
# WHY A FLEET UP MUST ASK THE OVERLAY
# -----------------------------------
# ``hscc_daemon.node_pauses`` is the operator's one durable way to park a node
# "without touching any config", and a fleet up is the path that would silently
# undo it: every entry it issues is ``sparkrun run … --ensure``, whose whole
# point is to make the declared workload exist again. A pause this verb did not
# honour is not a paused node — it is a node the operator parked and the CLI
# walked back into service, which is the exact failure the overlay module's
# docstring exists to remove. The daemon's wake path already holds this line
# (``autodown._parked_nodes`` / ``_partition_wake_plan``); this is the CLI-side
# twin of those SAME semantics, written against the same public reader rather
# than imported across the package boundary.
#
# ``paused_nodes()``, NEVER ``paused(host)``
# -----------------------------------------
# A pause record is keyed by the host it was issued against and lists the rest
# of the unit's span in ``span_nodes``. ``node_pauses.paused()`` documents that
# it does NOT follow ``span_nodes``, so a keyed-only lookup would start the
# other half of a tensor-parallel pair out from under the pause — a half-started
# unit, which is worse than a skip. ``paused_nodes()`` is the documented one-call
# form for a seam about to loop over a fleet (keyed hosts ∪ their span nodes),
# and it is resolved ONCE per invocation, both because that is the loop it is
# written for and because a fleet up must not see the overlay change halfway
# through its own plan.
#
# FAIL-OPEN ON AN UNREADABLE OVERLAY, LOUDLY
# -----------------------------------------
# ``node_pauses.load()`` cannot raise by construction (missing file ⇒ no pauses,
# quietly; present-but-corrupt ⇒ no pauses plus a WARN), so anything escaping
# the read here is a bug in the overlay module, not a pause signal. Failing
# CLOSED on it — skipping every unit — would let one unreadable file disable the
# fleet's ability to boot itself, an outage strictly worse than the one bad start
# it might prevent. So an exception is reported as an ERROR naming the risk and
# the plan proceeds UNFILTERED. "Fail open" here means *unfiltered*, which is
# the scary direction; the log line says so.
def _parked_nodes():
    """Every node the pause overlay currently holds; ``set()`` when none.

    Read through the overlay module's own default root (HOME's ``~/.hscc``) —
    the record the CLI writes and the daemon reads. Tests seal that root by
    patching ``node_pauses.HSCC_DIR``, which ``overlay_path`` resolves per call,
    so reads and writes are sealed together. There is deliberately no
    ``pauses_directory=`` parameter here: it would be a test-only argument on a
    signature three production callers pass positionally.
    """
    try:
        from hscc_daemon import node_pauses
        return set(node_pauses.paused_nodes())
    except Exception as e:  # noqa: BLE001 - see the FAIL-OPEN note above
        print(f"ERROR: node-pause overlay unreadable ({type(e).__name__}: {e}) "
              f"— proceeding with the FULL plan; a parked node may be "
              f"relaunched. Check ~/.hscc/node_pauses.json")
        return set()


def _partition_up_plan(plan, parked_nodes):
    """Split a fleet-up plan into ``(startable, parked)`` by the overlay.

    ``parked`` is ``[(entry, [blocked_nodes…]), …]`` in plan order, so the
    caller can report WHICH node of the unit is parked, not just that it was
    skipped. A unit whose span contains even ONE parked node is parked as a
    whole — the span is one workload and cannot come up around its own missing
    member. Node names are compared as strings so a plan entry that carries
    non-string hosts still matches the overlay's record.
    """
    plan = list(plan or [])
    if not parked_nodes:
        return plan, []
    startable, parked = [], []
    for entry in plan:
        blocked = [n for n in (entry.get("nodes") or [])
                   if str(n) in parked_nodes]
        if blocked:
            parked.append((entry, blocked))
        else:
            startable.append(entry)
    return startable, parked


def _pause_display(node):
    """Best-effort ``(reason, owner)`` for ONE already-parked node, display only.

    ``owner`` is the pause record's KEY — the host ``hscc node resume`` accepts.
    A node held only through its unit's ``span_nodes`` is not resumable itself:
    the verb refuses it with "resume the owner, not this node". So the hint must
    name the key, not the plan-ordered node that happened to be reported first
    (t_c223d16f: keying a TP pause on its SECOND plan node was enough to make the
    printed command a refusal). ``list_pauses()`` (not ``paused()``) because the
    node may be held only through its unit's span, and reading the mapping is
    what surfaces the key the entry itself does not carry.

    The skip DECISION never comes from here — it comes from the single
    ``paused_nodes()`` resolution above — so a second read used only to name the
    reason and the owner cannot change what this pass skips.
    """
    try:
        from hscc_daemon import node_pauses
        node = str(node)
        pauses = node_pauses.list_pauses()
    except Exception:  # noqa: BLE001 - a missing hint must never sink a report
        return (None, None)
    entry = pauses.get(node)
    if isinstance(entry, dict):
        return ((entry.get("reason") or "").strip() or None, node)
    for owner, candidate in pauses.items():
        if node in (candidate.get("span_nodes") or []):
            reason = (candidate.get("reason") or "").strip() or None
            return (reason, owner)
    return (None, None)


def cmd_cluster_up(dry_run=False, nodes=None):
    """Start EVERY unit in serving.json (orchestrator AND keepalive workers).

    ``[--dry-run]`` prints the commands without executing. The single source
    of truth for a full fleet up: builds every unit's start command via
    ``serving.fleet_up_plan()`` (reusing the existing ``VLLM_START_CMD`` form
    / ``orchestrator_recipe``) and runs them. autodown.autoup() uses this same
    builder.

    ``nodes`` (t_576964d5) narrows the launch to the plan entries whose span
    TOUCHES one of the given hosts — the scoping the post-boot relaunch path
    (hscc_daemon/post_boot.py) needs to relaunch only the units on a node
    that rebooted, through THIS surface rather than a second start path.
    ``None`` (the default, every existing caller) is the full fleet-up plan,
    byte-identical to the previous behaviour.

    NODE-PAUSE SKIP (t_3b909c61): a unit with even ONE node held by
    ``node_pauses`` is skipped WHOLE — it is never launched, never enters
    ``issued``, and is reported under the additive ``paused`` key with a line
    naming the unit, the parked node, the pause reason and the resume command.
    A skip is NOT a failure: ``success`` stays True (post-boot reads that one
    boolean and would otherwise page the operator about their own pause).
    Naming a parked host in ``nodes=`` does not override this — naming is
    scoping, not an opt-out; ``hscc node resume <host>`` is the only
    resume path and it does not go through this verb. There is no
    ``--include-paused`` by design (see docs/ops/node-pause.md): a flag that
    started a unit under a live pause record would make the overlay false for
    the watchdog, the heal breaker, autoscale and the health API at once.
    When EVERY unit of the (possibly narrowed) plan is parked the result carries
    ``result: "all-paused"`` with ``success: True`` — there was nothing to do,
    which is not an error. An unreadable overlay FAILS OPEN to the full plan.

    Hardened per t_be4b94ca (2026-10-22: an already-serving unit's launch hung
    ~19 min under the 1200s model-load grace, and the SERIAL loop starved the
    remaining units while it hung):

      1. each launch is bounded by the LAUNCH-PHASE timeout (seconds-to-
         minutes, HSCC_CLUSTER_UP_LAUNCH_TIMEOUT) — not the model-load grace;
         a timeout reports that unit failed with the output tail;
      2. a unit whose every span node already answers a parseable non-empty
         /v1/models is reported already-up and sparkrun is NOT invoked;
      3. launches run CONCURRENTLY (units are independent hosts) while the
         per-unit report stays plan-ordered; one hung/failed unit cannot
         prevent the others.

    The A2 launch guard keeps its SINGLE status fetch for the whole plan
    (prefetched here, passed into every unit worker).

    t_576964d5 marker hook (post-boot relaunch), fail-soft — a marker
    problem must never break fleet up:

      * a REAL (non-dry-run) up records the full fleet-up footprint as the
        expected_up set regardless of ``nodes`` scoping (this verb is the
        operator claiming "I want the fleet running"). No post-success stamp:
        a later post-boot pass re-probes unit health, so a unit this call
        brought up is simply "already serving" (no candidate), while one the
        host then took down again correctly stays eligible for relaunch.
    """
    serving = _load_daemon_serving()
    if serving is None:
        return {"error": "cannot import hscc_daemon.serving (fleet up "
                         "requires the daemon's serving module)"}
    full_plan = serving.fleet_up_plan()
    plan = full_plan
    if nodes:
        # Scope to units whose span touches a named host (a TP unit launches
        # as its whole group, so membership is span-intersection, not head
        # equality). Keeps plan ORDER. Dry-run shows the scoped plan.
        wanted = {str(n) for n in nodes if n}
        plan = [e for e in plan
                if wanted & {str(n) for n in (e.get("nodes") or [])}]
    if not plan:
        # Deliberately BEFORE the pause partition: a genuinely missing/empty
        # serving.json must keep reporting ITS OWN error, and a fleet whose
        # every unit happens to be parked must report `all-paused` instead of
        # masquerading as a config problem.
        return {"error": "no serving units to start (serving.json missing or "
                         "empty?)", "units": 0}

    # NODE-PAUSE PARTITION (t_3b909c61) — see the NODE-PAUSE SKIP SEAM note
    # above _parked_nodes for why a wake/up must consult the overlay, why one
    # resolution serves the whole pass, and why a corrupt overlay fails OPEN to
    # the full plan. Two axes, one read: the operator's claim of what should be
    # running is the FULL plan minus what is parked; the launches of THIS pass
    # are the (possibly ``nodes=``-narrowed) plan minus the same parked units.
    # ``nodes=`` scoping never shrinks the claim — the pause does.
    held = _parked_nodes()
    startable_claim, _ = _partition_up_plan(full_plan, held)
    plan, parked = _partition_up_plan(plan, held)
    for entry, blocked in parked:
        names = ", ".join(str(n) for n in blocked)
        reason, owner = _pause_display(blocked[0])
        print(f"Unit {entry['unit_id']} SKIPPED — {names} "
              f"{'is' if len(blocked) == 1 else 'are'} parked by node_pauses"
              f"{f' ({reason})' if reason else ''}; not launched. "
              f"Put it back with: hscc node resume {owner or blocked[0]}")
    if parked and not plan:
        print(f"cluster up: every unit in the plan is parked by node_pauses — "
              f"{len(parked)} unit(s) skipped, nothing launched "
              f"(hscc node paused lists them)")

    # A2 launch guard (HEAL_CASCADE 2026-10-14): one status fetch for the whole
    # plan, then every unit is checked host-by-host before its start is issued.
    # A refused unit is reported, never silently skipped; dry-run shows the
    # plan regardless (nothing is launched, so nothing can over-commit).
    from hscc_daemon import health as _daemon_health  # deferred: CLI stays light
    guard_status = (None if (dry_run or not plan)
                    else _daemon_health._launch_guard_status_fn())

    # Record the operator's "expected up" claim BEFORE launching (t_576964d5):
    # the marker says what the fleet SHOULD be running even if this command's
    # own launches then fail or are interrupted. Full footprint (always,
    # regardless of ``nodes`` scoping) MINUS the parked units (t_3b909c61):
    # the marker is what post-boot relaunches from, so a parked unit must stop
    # being a relaunch candidate at its source, not only at the launch seam.
    pb = None if dry_run else _post_boot_module()
    if pb is not None:
        try:
            pb.record_expected_up(startable_claim, reason="hscc cluster up")
        except Exception as e:
            print(f"WARN: expected_up marker record failed: {e}")

    if dry_run:
        # Nothing is launched and nothing is probed — print the plan serially
        # so the output stays readable (this is the form operators copy).
        issued = [_run_or_print(e["cmd"], True) for e in plan]
    else:
        launch_timeout = _launch_phase_timeout_seconds()
        issued: list = [None] * len(plan)
        to_launch = []
        # Fix 2: cheap pre-flight FIRST. Sequential on purpose: every probe
        # is bounded at _UNIT_PROBE_TIMEOUT_S and connection failures return
        # in milliseconds; the expensive phase (the launches) is what runs
        # concurrently.
        for i, entry in enumerate(plan):
            serving_now, models = _unit_already_serving(entry)
            if serving_now:
                print(f"Unit {entry['unit_id']} already serving on "
                      f"{','.join(entry['nodes'])}:{entry['port']} "
                      f"({len(models)} model id(s)) — skipping launch")
                issued[i] = {"success": True, "skipped": "already_serving",
                             "unit_id": entry["unit_id"],
                             "command": entry["cmd"],
                             "served_models": models}
            else:
                to_launch.append(i)
        # Fix 3: concurrent launches. Threads because the work is a blocking
        # subprocess per unit; results are stored by PLAN INDEX so the report
        # order is deterministic regardless of completion order.
        if to_launch:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(
                    max_workers=min(8, len(to_launch))) as pool:
                futures = {
                    pool.submit(_launch_unit, plan[i], False, guard_status,
                                launch_timeout, _daemon_health): i
                    for i in to_launch}
                for fut in as_completed(futures):
                    i = futures[fut]
                    try:
                        issued[i] = fut.result()
                    except Exception as exc:
                        # A raising worker must not sink the fleet report.
                        issued[i] = {
                            "success": False, "unit_id": plan[i]["unit_id"],
                            "command": plan[i]["cmd"],
                            "output": f"launcher raised "
                                      f"{type(exc).__name__}: {exc}"}
        issued = [r for r in issued if r is not None]
    res = {
        "success": not dry_run and all(i.get("success") for i in issued),
        "dry_run": bool(dry_run),
        # The STARTABLE plan: this verb never claims a launch it did not issue,
        # so `units` and `plan` exclude the parked units (t_3b909c61).
        "units": len(plan),
        "plan": [
            {"kind": e["kind"], "nodes": e["nodes"], "port": e["port"],
             "unit_id": e["unit_id"], "cmd": e["cmd"],
             "keepalive": e["keepalive"]}
            for e in plan
        ],
        "issued": issued,
        # Additive (t_3b909c61): unit ids SKIPPED because a node of their span
        # is held by node_pauses. Same key and element type autodown.autoup
        # returns, so one consumer can read either seam. A skip is NOT a
        # failure — it never enters `issued` and `success` above stays True.
        # Which node and why go to stdout, not into the dict; `hscc node
        # paused` is the query for that detail.
        "paused": [e["unit_id"] for e, _ in parked],
    }
    if parked and not plan:
        # Every unit of this pass's plan is parked: nothing to do, which is not
        # an error and must not exit non-zero. `result` is the outcome-label
        # name this family already uses (autodown.autoup: ok|busy|no-units|
        # all-paused) and is ABSENT on every other path, so existing consumers
        # see exactly the dict they saw before.
        res["result"] = "all-paused"
    return res


def cmd_info():
    """Show detailed cluster configuration."""
    cluster_data = read_json_file(CLUSTER_JSON)
    argv, absent = _sparkrun_argv_or_error("cluster", "list")
    cluster_list = run_cmd(argv) if absent is None else absent
    argv, absent = _sparkrun_argv_or_error("cluster", "show", "hscc")
    default_cluster = run_cmd(argv) if absent is None else absent

    cluster_files = {}
    clusters_dir = os.path.expanduser("~/.config/sparkrun/clusters")
    if os.path.isdir(clusters_dir):
        for f in os.listdir(clusters_dir):
            if f.endswith((".yaml", ".yml")):
                cluster_path = os.path.join(clusters_dir, f)
                try:
                    with open(cluster_path, "r") as fh:
                        cluster_files[f] = fh.read()
                except Exception:
                    cluster_files[f] = "<unable to read>"

    return {
        "cluster_config": cluster_data,
        "saved_clusters": cluster_list,
        "default_cluster": default_cluster,
        "cluster_files": cluster_files,
    }


def cmd_profile_status():
    """Show running kanban task counts per profile."""
    from profile_status import get_profile_status as _get_status
    return _get_status()


# ── Orchestrator inject (thin CLI wrapper over hscc-api/repl_inject) ────────

def _load_repl_inject():
    """Import ``repl_inject`` from the sibling hscc-api plugin dir.

    ``repl_inject`` owns pane discovery, the exactly-one-pane rule, the mode
    vocabulary and delivery — this plugin must not re-implement any of it (and
    the unified ``hscc orch inject`` verb reaches here the same way the daemon
    reaches ``serving``: a sibling plugin dir on ``sys.path``). Returns the
    module, or None if hscc-api is not deployed next to this plugin.
    """
    try:
        import repl_inject
        return repl_inject
    except ImportError:
        pass
    api_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hscc-api")
    if os.path.isdir(api_dir) and api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    try:
        import repl_inject
        return repl_inject
    except ImportError:
        return None


class _InjectParser(argparse.ArgumentParser):
    """argparse that refuses by raising, not by SystemExit.

    main()'s error path owns rendering (raw JSON with ``--json``, themed panel
    otherwise, exit 1); a bare parser's SystemExit would bypass that contract
    and print argparse's own stderr instead of the CLI's error surface.
    """

    def error(self, message):
        raise ValueError(f"{self.prog}: {message}")


def cmd_orch_inject(argv=None, repl=None):
    """``hscc orch inject <profile> "<message>"`` — inject a running Hermes REPL.

    A THIN wrapper over ``repl_inject.inject`` (t_75f17c83): the pane
    resolution, busy read and mode->verb decision all stay in that module, so
    the CLI's ``--dry-run`` cannot drift from what a real send does. ``--mode``
    is passed straight through (repl_inject owns the vocabulary
    ``auto|plain|queue|steer``, plus the accepted legacy alias ``interrupt``);
    this function contains no prefix logic and reads no screen of its own.

    Result dict (machine path — ``--json`` dumps it raw): the receipt from
    ``inject()`` — ``pane``, ``target``, ``profile``, ``busy``, ``mode``,
    ``verb``, ``interrupts``, ``program_state`` (Hermes 1.0.2 program state;
    None on every host today — see ``repl_inject``'s PROGRAM STATE section),
    ``refuse``/``refuse_reason`` (the block-awareness gate: a
    blocked-on-approval/question/auth pane refuses delivery) — plus, on a
    real send, ``sent_text``, or on a dry run ``text``/``chars`` and the
    human target ``line`` (``format_plan``, which renders the state and a
    refusal).

    Refusals raise (``repl_inject.InjectError`` for no/ambiguous pane, empty
    text, unknown mode, or a BLOCKED pane — kind ``blocked``, the 2026-12-04
    gate: the pane shows a dialog waiting for keystrokes;
    ``ValueError`` for bad argv), which main() renders as
    its error path (JSON dump with ``--json``, themed panel otherwise; exit 1).

    ``repl=`` injects a stub module for tests; ``argv`` defaults to the real
    tail (``sys.argv[2:]`` on the standalone entry).
    """
    repl = repl or _load_repl_inject()
    if repl is None:
        raise RuntimeError(
            "repl_inject not importable — the hscc-api plugin must be "
            "deployed next to hscc-cluster for `hscc orch inject`")
    ap = _InjectParser(
        prog="hscc orch inject",
        description="Inject a message into the operator's RUNNING Hermes REPL "
                    "pane for <profile> (tmux bracketed paste; exactly one "
                    "pane for the profile or refuse).")
    ap.add_argument("profile", help="profile whose REPL pane receives the message")
    ap.add_argument("message", help="message text to deliver")
    ap.add_argument("--mode", default="auto",
                    help="auto (queue while busy, plain when idle) | plain | "
                         "queue | steer (legacy alias: interrupt) [default: auto]")
    ap.add_argument("--pane", default=None,
                    help="optional tmux pane id/target to pin the target to")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="resolve + report the plan (target, busy, program "
                         "state, verb); send nothing")
    ap.add_argument("--json", dest="as_json", action="store_true",
                    help=argparse.SUPPRESS)  # rendering is main()'s; accept, ignore
    ns = ap.parse_args(argv if argv is not None else sys.argv[2:])
    receipt = dict(repl.inject(ns.profile, ns.message, mode=ns.mode,
                               pane_override=ns.pane, dry_run=ns.dry_run))
    # The card's --json contract: pane, idle/busy, verb, chars. inject()'s
    # dry-run receipt already carries chars (the rstripped text); a real-send
    # receipt gets the message length here — display metadata, not delivery.
    receipt.setdefault("chars", len(ns.message))
    if ns.dry_run:
        # The reference tool's own one-line target rendering, so a dry run
        # prints exactly what the reference tool prints for the same pane.
        receipt["line"] = repl.format_plan(receipt)
    return receipt


def cmd_orch_waker(argv=None, now=None):
    """``hscc orch waker status|enable|disable`` — the built-in waker's verbs.

    The operator surface for the daemon-resident orchestrator waker (W3). The
    logic lives in ``hscc_daemon/orch_waker.py``; this function owns only
    argument parsing and the receipt dict, exactly the way ``cmd_orch_inject``
    owns none of ``repl_inject``'s. That placement is not cosmetic: the daemon
    imports the very same ``load_config``/``set_enabled`` pair it ticks against,
    so the CLI, the loop and the doctor read and write ONE file through ONE
    loader — a hand-edited config could disagree with nothing else, and a CLI
    that rewrote YAML itself would.

    * ``status`` reads (never writes): enabled, last tick ts + age, per-board
      last-id + pending count, and the last 5 audit lines.
    * ``enable`` / ``disable`` flip ``orch_waker.enabled`` through the module's
      own atomic writer — no hand-editing a config file from the CLI, the same
      posture ``hscc autodown enable`` takes with ``autodown.save_config``.

    ``now=`` injects the clock for the status view (tests); it is otherwise the
    wall clock, because "how long since the daemon last ticked" is a question
    about wall time. Refusals raise ``ValueError`` (bad verb/argv) or
    ``RuntimeError`` (the daemon module is not importable), which both entries
    render as one reported line + exit 1.
    """
    argv = list(sys.argv[2:] if argv is None else argv)
    # --json is the machine contract of BOTH entries; rendering is main()'s (or
    # _emit_result's standalone), so the verb only accepts + ignores the flag,
    # exactly like cmd_orch_inject does. --theme is stripped by the unified
    # entry and never reaches here.
    argv = [a for a in argv if a != "--json"]
    verb = argv[0] if argv else ""
    if verb in ("", "-h", "--help"):
        raise ValueError(
            "usage: hscc orch waker status [--json] | enable | disable")

    waker = _load_daemon_orch_waker()
    if waker is None:
        raise RuntimeError(
            "orch_waker not importable — the hscc_daemon plugin must be "
            "deployed next to hscc-cluster for `hscc orch waker`")

    if verb == "status":
        status = dict(waker.waker_status(now=now))
        status["verb"] = "waker status"
        return status
    if verb in ("enable", "disable"):
        block = waker.set_enabled(verb == "enable")
        return {
            "verb": f"waker {verb}",
            "enabled": bool(block.get("enabled")),
            "config": waker.config_path(),
            "note": ("tick resumes on the next daemon tick (~"
                     f"{waker.stream_interval(waker.load_config())}s)"
                     if block.get("enabled") else
                     "tick is a no-op from the next daemon tick; the stream "
                     "keeps stamping so staleness stays quiet"),
        }
    raise ValueError(f"unknown waker subcommand: {verb} "
                     "(available: status, enable, disable)")


def cmd_orch(argv=None):
    """``hscc orch <verb>`` group router: ``inject`` and ``waker``.

    The card-title surface is `hscc orch inject ...`; COMMANDS also maps
    `orch-inject`/`inject` directly, so every spelling reaches cmd_orch_inject.
    ``waker`` (orch-waker W3, t_2b34b5c7) routes to cmd_orch_waker.
    """
    argv = list(sys.argv[2:] if argv is None else argv)
    if argv and argv[0] == "inject":
        return cmd_orch_inject(argv[1:])
    if argv and argv[0] == "waker":
        return cmd_orch_waker(argv[1:])
    raise ValueError(f"unknown orch subcommand: {argv[0] if argv else '(none)'} "
                     "(available: inject, waker)")


# ── Command Map ───────────────────────────────────────────────────────────

COMMANDS = {
    "cluster-status": cmd_cluster_status,
    "hosts": cmd_hosts,
    "monitor": cmd_monitor,
    "jobs": cmd_jobs,
    "stop": cmd_stop,
    "down": cmd_cluster_down,
    "up": cmd_cluster_up,
    "info": cmd_info,
    "cluster-template": cmd_cluster_template,
    "profile-status": cmd_profile_status,
    "orch": cmd_orch,
    "orch-inject": cmd_orch_inject,
    "inject": cmd_orch_inject,
}


# ── Themed human rendering (back-compat standalone entry) ─────────────────

def _emit_result(cmd: str, result, as_json: bool = False) -> int:
    """Render a command result the way the standalone ``hscc-cluster`` entry.

    When ``as_json`` is set (machine path — ``--json`` flag) the result is
    dumped raw, BYTE-IDENTICAL to the pre-themed output (daemon / scripts / the
    iOS console parse it). Otherwise a themed human view is rendered through the
    shared ``_theme`` layer (guard: when ``hscc_daemon.cli_theme`` is absent the
    ``_theme`` helper falls back to a plain Console, so output stays plain).

    Returns the process exit code (finding 13, card t_90f3e980): a result
    carrying a non-empty ``error`` key is a failed command — the same contract
    the unified CLI's renderers and ``hscc_daemon.hscc._emit`` already apply.
    This entry used to print the failure and exit 0 regardless.
    """
    if as_json:
        print(json.dumps(result, indent=2, default=str))
        return 1 if (isinstance(result, dict)
                     and result.get("error")) else 0
    console = _theme.make_console()
    emit_err = getattr(result, "error", None) if isinstance(result, dict) else None
    if emit_err is not None:
        body = _theme.escape(str(emit_err))
        usage = result.get("usage") if isinstance(result, dict) else None
        if usage:
            body = f"{body}\n\nusage: {_theme.escape(str(usage))}"
        console.print(_theme.status_panel(body, status="error", title=cmd))
        # NON-EMPTY error => rc 1, matching the ``_fleet_op_verdict``
        # doctrine: ``_run_or_print`` always sets ``error`` (captured stderr,
        # ``""`` when clean), and an empty string has never meant "error".
        # The panel above keeps its pre-existing rendering rule unchanged.
        return 1 if emit_err else 0
    lines = _human_lines(cmd, result)
    console.print(_theme.panel(cmd, "\n".join(lines)))
    return 0


def _human_lines(cmd: str, result) -> list:
    """Build the themed human view lines for a command's result dict.

    The standalone entry point is a back-compat wrapper around engine functions
    that return dicts; the unified ``hscc`` CLI owns the full table renderers
    (hscc_daemon/cluster_render.py). Here we keep a concise, readable themed
    summary — enough to be useful on its own without duplicating that renderer.
    ``escape`` is applied to every value-derived line so literal Rich markup in
    content (e.g. a ``[PRUNE]``-like token) renders literally.
    """
    if not isinstance(result, dict):
        return [_theme.escape(str(result))]
    esc = _theme.escape
    lines = []

    if cmd in ("cluster-status",):
        workloads = result.get("workloads") or []
        lines.append(f"[label]workloads[/label]  {len(workloads)}")
        for w in workloads:
            lines.append(
                f"  {esc(str(w.get('name', '?'))):<48} "
                f"tp={esc(str(w.get('tp', '?')))} pp={esc(str(w.get('pp', '?')))} "
                f"id={esc(str(w.get('container_id', '?')))}")
        idle = result.get("idle_hosts") or []
        total = result.get("total_hosts", 0)
        lines.append(f"[label]total hosts[/label]  {total}")
        lines.append(f"[label]idle hosts[/label]   {len(idle)}")
        if idle:
            lines.append("[dim]" + ", ".join(esc(str(h)) for h in idle) + "[/dim]")
        return lines

    if cmd in ("down", "up", "stop"):
        ok = bool(result.get("success", result.get("ok")))
        # t_1244b3b4 (D6): an already-down fleet is a SUCCESS for a down verb.
        # The verdict arrives in the ADDITIVE benign_* keys set by
        # cmd_cluster_down, so the `--json` `success` field still means
        # "sparkrun exited 0" and only the human view changes.
        benign = (not ok) and bool(result.get("benign_no_workloads"))
        shown_ok = ok or benign
        tag = "OK" if shown_ok else "ERROR"
        lines.append(f"[{'ok' if shown_ok else 'error'}]{tag}[/]")
        if benign and result.get("benign_note"):
            lines.append(f"[dim]{esc(str(result['benign_note']))}[/dim]")
        if result.get("command"):
            cmdline = result["command"]
            lines.append("[label]command[/label]  "
                         + (esc(cmdline) if isinstance(cmdline, str)
                            else " ".join(esc(str(x)) for x in cmdline)))
        if result.get("dry_run"):
            lines.append("[dim]--dry-run: nothing executed[/dim]")
        for key in ("output", "error"):
            if result.get(key):
                lines.append(f"[label]{key}[/label]")
                for sub in str(result[key]).split("\n"):
                    lines.append(f"  {esc(sub)}")
        for i, item in enumerate(result.get("issued") or [], 1):
            lines.append(f"[dim]unit {i}[/dim]  "
                         f"{'ok' if item.get('success') else 'error'}")
        if result.get("units"):
            lines.append(f"[label]units[/label]  {result['units']}")
        return lines or ["[dim]command completed[/dim]"]

    if cmd == "profile-status":
        counts = result.get("counts") or {}
        lines.append(f"[label]running tasks[/label]  "
                     f"{result.get('total_running', sum(counts.values()))}")
        for profile, n in sorted(counts.items()):
            lines.append(f"  {esc(str(profile)):<24} {n}")
        return lines

    if cmd in ("orch", "orch-inject", "inject"):
        # orch-waker W3 (t_2b34b5c7): a waker receipt is not a pane receipt —
        # the same facts the unified entry prints, escaped for the themed view.
        if str(result.get("verb") or "").startswith("waker "):
            head = ("orch-waker " +
                    ("ENABLED" if result.get("enabled") else "DISABLED")
                    if "enabled" in result else esc(str(result.get("verb"))))
            lines.append(f"[label]{head}[/label]")
            cfg = result.get("config") or {}
            if cfg:
                lines.append(
                    f"  poll={esc(str(cfg.get('poll_s')))}s "
                    f"debounce={esc(str(cfg.get('debounce_s')))}s "
                    f"min_gap={esc(str(cfg.get('min_gap_s')))}s")
            stream = result.get("stream") or {}
            if stream.get("last_tick") is None:
                lines.append("  last tick: [error]never[/error]")
            else:
                lines.append(f"  last tick: {stream['last_tick']:.0f} "
                             f"({stream.get('tick_age_s'):.0f}s ago)")
            for slug, b in sorted((result.get("boards") or {}).items()):
                lines.append(f"  {esc(str(slug))}: last-id "
                             f"{esc(str(b.get('last_id')))} pending "
                             f"{esc(str(b.get('pending')))}")
            for entry in (result.get("audit") or [])[-5:]:
                tag = "ok" if entry.get("ok") else "error"
                lines.append(f"  [{tag}]{esc(str(entry.get('board')))} -> "
                             f"{esc(str(entry.get('profile')))}: "
                             f"{esc(str(entry.get('outcome')))}[/{tag}]")
            if result.get("note"):
                lines.append(f"[dim]{esc(str(result['note']))}[/dim]")
            return lines or ["[dim]command completed[/dim]"]
        # The inject receipt: one target line, plus what was/wasn't sent.
        if result.get("line"):
            lines.append(esc(str(result["line"])))
        if result.get("dry_run"):
            lines.append(f"[dim]--dry-run: nothing sent "
                         f"({result.get('chars', '?')} chars)[/dim]")
        elif result.get("target"):
            lines.append(
                f"[ok]injected[/] {esc(str(result.get('mode', '')))} "
                f"-> {esc(str(result['target']))}")
        return lines or ["[dim]command completed[/dim]"]

    # Generic fallback: flatten nested dicts/lists into indented, escaped lines.
    def _flatten(value, depth=0):
        pad = "  " * depth
        if isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, (dict, list)) and v:
                    lines.append(f"{pad}{esc(str(k))}:")
                    _flatten(v, depth + 1)
                else:
                    lines.append(f"{pad}{esc(str(k))}: {esc(str(v))}")
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (dict, list)):
                    _flatten(item, depth + 1)
                else:
                    lines.append(f"{pad}- {esc(str(item))}")
        else:
            lines.append(f"{pad}{esc(str(value))}")
    _flatten(result)
    return lines


# ── Entry Point ───────────────────────────────────────────────────────────

def main():
    # These commands are merged into the single `hscc` CLI. This entry stays
    # for back-compat (and as the library the merged CLI imports), but point
    # users at the unified command.
    print("note: `hscc-cluster <cmd>` is merged into the main CLI — "
          "use `hscc cluster <cmd>` / `hscc template <cmd>` / `hscc profiles`.",
          file=sys.stderr)
    as_json = "--json" in sys.argv[1:]
    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h", "help"):
        print("""
Hermes Spark Cluster Control (HSCC)

Usage: hscc-cluster <command> [args]

Commands:
  cluster-status      Show running workloads and idle hosts
  hosts               List all cluster hosts and saved clusters
  monitor             Single snapshot of CPU/RAM/GPU metrics
  jobs                List all sparkrun jobs running
  stop <id>           Stop a running workload by container ID
  down [--dry-run]    Stop ALL sparkrun workloads fleet-wide
  up   [--dry-run]    Start every unit in serving.json (orch + keepalive)
  info                Detailed cluster configuration
  cluster-template    Manage cluster templates (list|preview|apply)
  profile-status      Show running kanban task counts per profile
  orch inject <p> "<msg>" [--mode auto|plain|queue|steer] [--dry-run] [--json]
                      Inject a message into a running Hermes REPL pane
        """.strip())
        sys.exit(0)

    cmd = sys.argv[1]

    if cmd not in COMMANDS:
        print(f"Unknown command: {cmd}")
        print(f"Available: {', '.join(COMMANDS.keys())}")
        sys.exit(1)

    fn = COMMANDS[cmd]

    try:
        if cmd == "stop":
            if len(sys.argv) < 3:
                print("Usage: hscc-cluster stop <container_id>")
                sys.exit(1)
            container_id = sys.argv[2]
            result = fn(container_id)
        elif cmd in ("down", "up"):
            dry_run = "--dry-run" in sys.argv[2:]
            result = fn(dry_run=dry_run)
        elif cmd in ("orch", "orch-inject", "inject"):
            # The unified `hscc orch inject <profile> "msg" ...` reaches the
            # same engine verb with its tail; cmd_orch_inject owns the flags.
            result = fn(sys.argv[2:])
        elif cmd == "cluster-template":
            # Pass remaining args through to template CLI
            result = fn()
        else:
            result = fn()

        # Finding 13 (card t_90f3e980): the failure verdict must reach the
        # exit code — this entry used to print the error panel and exit 0.
        sys.exit(_emit_result(cmd, result, as_json=as_json))
    except SystemExit:
        raise
    except Exception as e:
        # Exception path: the machine ``--json`` contract is a raw error JSON
        # dump; otherwise a themed error panel (non-TTY stays plain).
        if as_json:
            print(json.dumps({"error": str(e)}))
        else:
            _theme.make_console().print(
                _theme.status_panel(_theme.escape(str(e)),
                                    status="error", title=cmd))
        sys.exit(1)


if __name__ == "__main__":
    main()
