"""Serving configuration and cluster topology resolution.

Importing this module performs NO I/O: the cluster topology is resolved on the
first READ of a topology name, not at import (see "LAZY TOPOLOGY" below).
"""

import copy
import json
import os
import re
import subprocess
import sys
import datetime


# ── LAZY TOPOLOGY (t_8d2eb400, audit BROKEN B11) ──────────────────────────
# These names used to be plain module globals filled in by a module-level
# ``resolve_cluster_config()`` call. That made EVERY import of the daemon
# package — every ``hscc --help``, every fresh-HOME or CI process — shell out
# ``sparkrun cluster list --json`` (below, the sparkrun fallback) whenever
# ``~/.hscc/cluster.json`` was absent: printing help executed the fleet, CLI
# startup paid seconds, and a machine with no cluster config implicitly
# launched cluster queries. Importing must be side-effect-free.
#
# Resolution now happens on the first READ of a topology name through PEP 562
# module ``__getattr__`` — the same idiom hscc-cluster/clusterlib.py already
# uses for HEAD/NODES/NAS_HOST — and the answer is cached in the module
# globals, so any path that actually USES the topology gets exactly what it
# got before, from the same cluster.json → sparkrun → documented-default
# precedence.
#
# What this deliberately keeps:
#   * the public names stay readable and importable (``serving.PRIMARY_NODE``,
#     ``from hscc_daemon.serving import NAS_HOST``, ``monkeypatch.setattr``);
#   * ``resolve_cluster_config()`` stays public and eager-when-called — it is
#     the resolver, not the trigger;
#   * the daemon loop (``daemon_ops.run_daemon_loop``) resolves eagerly at
#     startup exactly as before, so a fleet check never pays resolution
#     inside a tick.
#
# Address placeholders only: 192.0.2.0/24 is documentation space (RFC 5737).
_TOPOLOGY_DEFAULTS = {
    "PRIMARY_NODE": "192.0.2.10",
    "ORCH_NODES": {"192.0.2.10"},
    "KEEPALIVE_NODES": set(),
    "VLLM_HEALTH_URL": "",
    "VLLM_STOP_CMD": "",
    "VLLM_START_CMD": "",
    "VLLM_RECIPE": "",
    "NAS_HOST": "192.0.2.20",
}
_TOPOLOGY_NAMES = frozenset(_TOPOLOGY_DEFAULTS)

# Config-independent constants (safe at import: no I/O).
VLLM_PORT = 8000
HSCC_CLUSTER = "hscc"
CLUSTER_JSON = os.path.expanduser("~/.hscc/cluster.json")
SERVING_JSON = os.path.expanduser("~/.hscc/serving.json")
PROFILES_DIR = os.path.expanduser("~/.hermes/profiles")
ORCH_ENDPOINT_STATE = os.path.expanduser("~/.hscc/.daemon_orch_endpoint")

_topo_resolved = False    # True once resolve_cluster_config() has run
_topo_resolving = False   # guard: reads INSIDE the resolver must not recurse


def _topo_value(name):
    """Read a topology name from INSIDE this module, resolving on first use.

    Code in this file cannot read a lazy name directly: a bare ``PRIMARY_NODE``
    here is a plain global lookup, which does NOT consult ``__getattr__``. All
    internal reads therefore go through here. While the resolver is mid-flight
    the lookup is not triggered (that would recurse) — it takes the value
    assigned so far, or the documented default, which is exactly what a plain
    module constant gave.
    """
    if not _topo_resolving:
        _ensure_topology_resolved()
    return globals().get(name, _TOPOLOGY_DEFAULTS[name])


def _ensure_topology_resolved():
    """Run the resolver once per process (idempotent; never re-entrant)."""
    if _topo_resolved or _topo_resolving:
        return
    resolve_cluster_config()


def __getattr__(name):
    """PEP 562: a lazy topology name resolves on its first external read."""
    if name in _TOPOLOGY_NAMES:
        _ensure_topology_resolved()
        try:
            return globals()[name]
        except KeyError:
            # Only reachable when the resolver raised before assigning every
            # name — hand out a COPY so a caller mutating the returned set can
            # never poison the default for the next read.
            _v = _TOPOLOGY_DEFAULTS[name]
            return copy.copy(_v) if isinstance(_v, (set, list)) else _v
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def reset_resolution_cache():
    """Forget the resolved topology — the next read re-resolves.

    For tests (each test starts unresolved) and for any future config-reload
    path. Names already materialized — by resolution or by a direct assignment
    such as a test's ``monkeypatch.setattr`` — are dropped, so the lazy
    ``__getattr__`` owns them again.
    """
    global _topo_resolved, _topo_resolving
    _topo_resolved = False
    _topo_resolving = False
    for _n in _TOPOLOGY_NAMES:
        globals().pop(_n, None)


def _materialize_topology_defaults():
    """Pin every topology name to its documented default WITHOUT resolving.

    No file read, no subprocess. The hermetic test fixture uses this so a test
    that patches one name and reads another can never reach the sparkrun
    fallback shell-out (the ``HSCC_SPARKRUN_BIN`` override does not cover a
    ``shell=True`` command string). Copies of the mutable defaults are handed
    out so an in-place mutation cannot poison a later test.
    """
    global _topo_resolved, _topo_resolving
    for _n, _v in _TOPOLOGY_DEFAULTS.items():
        globals()[_n] = copy.copy(_v) if isinstance(_v, (set, list)) else _v
    _topo_resolved = True
    _topo_resolving = False


def _serving_warn(msg):
    """Loud warning that is safe to call at import time (before log() exists)."""
    fn = globals().get("log")
    if callable(fn):
        fn(msg, "ERROR")
    else:
        print(f"[ERROR] {msg}", file=sys.stderr)


def load_serving(path=None):
    """Parse serving.json. Return the dict, or None on missing/malformed.

    ``path`` defaults to the module-level SERVING_JSON read at CALL time (not a
    default-arg bound at definition), so monkeypatching ``serving.SERVING_JSON``
    or changing it at runtime actually takes effect.
    """
    if path is None:
        path = SERVING_JSON
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            _serving_warn(f"{path} is not a JSON object — using fallback topology")
            return None
        return data
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError, TypeError) as e:
        _serving_warn(f"{path} present but unparseable ({e}) — using fallback "
                      f"topology (orchestrator exempt set may be incomplete)")
        return None


def _orchestrator_units(serving):
    if not isinstance(serving, dict):
        return []
    return [u for u in (serving.get("units", []) or [])
            if u.get("role") == "orchestrator" and (u.get("nodes") or [])]


def orchestrator_nodes(serving):
    """Set of every node belonging to an orchestrator unit (reaper exempt set)."""
    nodes = set()
    for u in _orchestrator_units(serving):
        nodes.update(u.get("nodes") or [])
    return nodes


def orchestrator_head(serving):
    """Head endpoint host (nodes[0]) of the first orchestrator unit, or None."""
    units = _orchestrator_units(serving)
    return (units[0].get("nodes") or [None])[0] if units else None


def orchestrator_recipe(serving):
    """Sparkrun recipe of the first orchestrator unit (expanded), or None.

    Authoritative for relaunching the orchestrator vLLM: the hardcoded
    VLLM_RECIPE is only a fallback for when serving.json is absent.
    """
    units = _orchestrator_units(serving)
    if not units:
        return None
    recipe = units[0].get("recipe")
    return os.path.expanduser(recipe) if recipe else None


def serving_port(serving):
    """Top-level serving port, or the hardcoded VLLM_PORT default."""
    try:
        return int((serving or {}).get("port") or VLLM_PORT)
    except (TypeError, ValueError):
        return VLLM_PORT


def orchestrator_endpoint(serving):
    """The single orchestrator base_url (http://head:port/v1), or None.

    Port prefers the first orchestrator UNIT's own ``port`` (a unit may serve
    on a non-default port even when the top-level serving port differs — this
    is the contract fleet_up_plan already honours), falling back to the
    top-level serving port, then the VLLM_PORT default.
    """
    head = orchestrator_head(serving)
    if not head:
        return None
    units = _orchestrator_units(serving)
    unit_port = None
    if units and units[0].get("port"):
        try:
            unit_port = int(units[0].get("port"))
        except (TypeError, ValueError):
            unit_port = None
    port = unit_port or serving_port(serving)
    return f"http://{head}:{port}/v1"


def compute_base_url_change(current, old_endpoint, new_endpoint):
    """Decide a managed profile's new base_url, or None for no change.

    Rule: a profile that points at the OLD orchestrator endpoint follows it to
    the NEW one. Worker profiles point at their own node (never the orchestrator
    endpoint), so they are never matched — the model split is preserved.
    """
    if old_endpoint == new_endpoint:
        return None
    if current == old_endpoint and current != new_endpoint:
        return new_endpoint
    return None


def _worker_recipe_for(node, serving):
    """Resolve the sparkrun recipe for a worker node from serving.json.

    Each keep-alive worker unit carries its own ``recipe`` — authoritative,
    because the global VLLM_RECIPE is the ORCHESTRATOR's recipe (may differ from
    what a worker should serve). Returns None if no worker unit names this node,
    so the caller skips relaunch rather than provisioning the wrong model.
    """
    if not isinstance(serving, dict):
        return None
    for u in (serving.get("units", []) or []):
        if u.get("role") == "worker" and node in (u.get("nodes") or []):
            recipe = u.get("recipe")
            if recipe:
                return os.path.expanduser(recipe)
    return None


def vllm_stop_cmd(node=None, recipe=None, port=None, tp=None,
                  served_model_name=None):
    """``sparkrun stop <TARGET> --hosts <node> [intent flags]`` — or None.

    The bare ``sparkrun stop --hosts <node>`` form this module used to emit is
    not a stop at all: sparkrun rejects it with ``Error: Must specify TARGET or
    --all`` and stops NOTHING. The daemon's auto-restart path logged that as a
    failed stop and launched anyway (2026-10-18 01:38, incident card
    t_b72dce57), so a target-less stop is treated here as *unbuildable* rather
    than emitted in a form that silently does nothing.

    The TARGET is the unit's recipe scoped to one host — the sanctioned form
    (hscc-cluster/ops.py:147 ``sparkrun stop <recipe> --hosts <node>``).
    ``--all`` is deliberately NOT a fallback: it would take the whole fleet
    down to restart one unit.

    The TARGET alone is ALSO not enough (t_8ad06a53, the 2.17.3 pause that
    "stopped" a node and left the container running): ``sparkrun stop`` does not
    match a workload by target+host, it matches by the INTENT HASH sparkrun
    recomputes from the recipe plus ``--port`` / ``--served-model-name`` /
    ``--tp`` (cli/_stop_logs.py's stop options → cli/_common.py
    ``build_cluster_id_overrides`` → orchestration/job_metadata.py
    ``generate_intent_id``). An omitted flag computes a DIFFERENT intent, sparkrun
    answers ``No running workload matches intent …`` and nothing stops. So every
    flag the launch carried has to ride on the stop; callers pass them from
    :func:`_unit_intent` (a declared unit) or
    :func:`stop_flags_from_run_argv` (a built start command) — never by hand,
    so this stays the ONE argv formatter and the values have one source.

    Returns None when no explicit target can be resolved (no recipe known) —
    callers must ABORT, never fall back to a broader stop.
    """
    node = node if node is not None else _topo_value("PRIMARY_NODE")
    recipe = recipe if recipe is not None else _topo_value("VLLM_RECIPE")
    recipe = os.path.expanduser(recipe) if recipe else ""
    if not recipe or not node:
        return None
    cmd = ["sparkrun", "stop", recipe]
    # Emission order mirrors `_unit_run_cmd`'s (hosts, port, then the served
    # name / parallelism pair) so the two commands for one unit read alike.
    for flag, value in (("--hosts", node), ("--port", port),
                        ("--served-model-name", served_model_name),
                        ("--tp", tp)):
        if value is None or value == "":
            continue
        cmd.extend([flag, str(value)])
    return cmd


def _unit_intent(unit):
    """The argv pairs that pin one unit's sparkrun INTENT, in emission order.

    ``[(flag, value), …]``: ``--hosts`` (the unit's WHOLE span — stopping one
    member of a span unit means stopping the span), ``--port``,
    ``--served-model-name`` (``_served_model_name``'s ``<concrete> <alias>``
    string) and ``--tp`` (tp=1 EXPLICIT, for the reason spelled out in
    :func:`_unit_run_cmd`).

    This is the SINGLE place those values are derived. :func:`_unit_run_cmd`
    splices them into the ``sparkrun run`` argv and :func:`unit_stop_cmd`
    splices the SAME pairs into the ``sparkrun stop`` argv, so the two commands
    for one declared unit cannot drift apart — and they must not, because
    ``sparkrun stop`` finds its workload through the intent hash these flags
    feed (see :func:`vllm_stop_cmd`). The 2.17.3 pause built its stop from
    recipe/hosts/port only, sparkrun computed another intent, printed ``No
    running workload matches intent <hash>`` and the container stayed up
    while the CLI reported ``1 unit(s) stopped``.

    ``-o`` recipe overrides are deliberately ABSENT: they are serve args, which
    sparkrun does not hash into the intent (job_metadata.generate_intent_id —
    deliberately narrow, so ``stop``/``status``/``logs`` keep matching a
    workload relaunched with a tweaked flag), and ``sparkrun stop`` has no
    ``-o``/``--option`` option at all — smuggling one in would make sparkrun
    exit 2 and turn a working stop into a hard failure.
    """
    pairs = [("--hosts", ",".join(n for n in (unit.get("nodes") or []) if n))]
    port = unit.get("port")
    if port is not None:
        pairs.append(("--port", str(port)))
    smn = _served_model_name(unit)
    if smn:
        pairs.append(("--served-model-name", smn))
    tp = unit.get("tp")
    pairs.append(("--tp", str(int(tp)) if tp is not None else "1"))
    return pairs


def unit_stop_cmd(unit):
    """The ``sparkrun stop`` argv that matches what ``_unit_run_cmd(unit)`` starts.

    Both argvs are built from the SAME declared unit and the SAME
    :func:`_unit_intent` pairs — that identity is the whole point (t_8ad06a53).
    Pass the placement-overridden unit exactly as the resume path does, e.g.
    ``unit_stop_cmd(dict(declared, nodes=nodes, port=port, tp=tp))``.

    Returns None when no explicit TARGET can be resolved (no recipe, or no
    node): callers must ABORT — ``--all`` is never the answer.
    """
    unit = unit or {}
    recipe = os.path.expanduser(unit.get("recipe") or "")
    if not recipe or not [n for n in (unit.get("nodes") or []) if n]:
        return None
    cmd = ["sparkrun", "stop", recipe]
    for flag, value in _unit_intent(unit):
        if value is None or value == "":
            continue
        cmd.extend([flag, value])
    return cmd


def stop_flags_from_run_argv(run_argv):
    """The intent flags a stop needs to match ``run_argv`` — kwargs for
    :func:`vllm_stop_cmd`.

    For the caller whose launch command is a built CONSTANT rather than a
    serving.json unit (the watchdog's ``VLLM_START_CMD``): the flags are read
    back out of that very argv with the same ``_flag_after`` the drift canary
    uses, so the stop mirrors the start even if the constant later gains, loses
    or renames a flag. Nothing is invented — an absent flag stays absent, which
    is what the launch did.
    """
    argv = list(run_argv or [])
    return {"port": _flag_after(argv, "--port"),
            "served_model_name": _flag_after(argv, "--served-model-name"),
            "tp": _flag_after(argv, "--tp")}


def _rebuild_vllm_cmds():
    """Rebuild the vLLM health URL + control commands from the current PRIMARY_NODE.

    Must be called after any change to PRIMARY_NODE. Internal reads of lazy
    topology names go through ``_topo_value`` (a bare global read in this
    module would not trigger resolution).

    ``VLLM_STOP_CMD`` carries an explicit TARGET whenever a recipe is known
    (t_b72dce57): the target-less form was a silent no-op. With no recipe it
    stays the legacy bare form, which ``lifecycle.restart_vllm`` REFUSES to use
    — a caller that needs a stop must resolve a target or abort.
    """
    global VLLM_HEALTH_URL, VLLM_STOP_CMD, VLLM_START_CMD
    primary = _topo_value("PRIMARY_NODE")
    recipe = _topo_value("VLLM_RECIPE")
    VLLM_HEALTH_URL = f"http://{primary}:{VLLM_PORT}/health"
    VLLM_START_CMD = ["sparkrun", "run", recipe,
                      "--cluster", HSCC_CLUSTER, "--hosts", primary,
                      "--port", str(VLLM_PORT), "--no-follow", "--ensure"]
    # The stop MIRRORS the start built immediately above (t_8ad06a53): sparkrun's
    # stop re-derives the intent hash from the recipe plus the flags the launch
    # passed, so a stop that dropped one of them computes another intent, matches
    # nothing and stops nothing while the caller logs a stop. Reading the flags
    # back out of VLLM_START_CMD keeps the pair in lockstep by construction —
    # if this constant ever carries `--served-model-name` or `--tp`, so does the
    # stop, and if it never does, the argv below is byte-identical to the one
    # this function emitted before the fix.
    VLLM_STOP_CMD = vllm_stop_cmd(
        node=primary, recipe=recipe,
        **stop_flags_from_run_argv(VLLM_START_CMD)) or [
        "sparkrun", "stop", "--hosts", primary]


def _env_keepalive_nodes():
    """Parse HSCC_KEEPALIVE_NODES (comma/space separated IPs) into a set."""
    raw = os.environ.get("HSCC_KEEPALIVE_NODES", "")
    return {tok for tok in re.split(r"[,\s]+", raw) if tok}


def keepalive_nodes(serving):
    """Set of worker nodes flagged keep-alive in serving.json ∪ env override."""
    nodes = set(_env_keepalive_nodes())
    if isinstance(serving, dict):
        for u in (serving.get("units", []) or []):
            if u.get("role") == "worker" and u.get("keepalive"):
                nodes.update(u.get("nodes") or [])
    return nodes


def keepalive_units(serving):
    """Unit-keyed keep-alive workers for multi-model-per-node supervision (G1).

    Returns a list of {node, port, recipe, id, nodes, tp} — one per keep-alive
    worker unit NODE. A node may appear multiple times on different ports
    (co-located models), so the daemon health-checks + relaunches each (node,port)
    independently. Port comes from the unit (v2 schema), else the serving-level
    port / VLLM_PORT.

    ``nodes`` (the unit's FULL span, list) and ``tp`` (the unit's tensor-parallel
    count) are carried on every per-node entry so a consumer that relaunches one
    member can rebuild the WHOLE span command (--hosts <span> --tp N) instead of
    dropping to a single-host solo. Legacy callers that only read node/port/
    recipe/id are unaffected; ``nodes`` falls back to [node] and ``tp`` to None
    whenever the unit does not carry them (env-derived nodes, tp<=1).
    """
    out = []
    pool = is_uniform_pool(serving)
    default_port = serving_port(serving) if isinstance(serving, dict) else VLLM_PORT
    seen = set()
    if isinstance(serving, dict):
        for u in (serving.get("units", []) or []):
            if u.get("role") != "worker" or not u.get("keepalive"):
                continue
            recipe = u.get("recipe")
            port = int(u.get("port") or default_port)
            unit_nodes = [n for n in (u.get("nodes") or []) if n]
            tp = u.get("tp")
            for node in unit_nodes:
                key = (node, port)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"node": node, "port": port,
                            "recipe": os.path.expanduser(recipe) if recipe else None,
                            "id": u.get("id") or f"{node}:{port}",
                            "nodes": unit_nodes or [node],
                            "tp": tp,
                            "model": u.get("model"),
                            "role": u.get("role"),
                            # Carried so a relaunch of THIS entry (health's
                            # gentle relaunch and auto-heal both feed these
                            # entries straight into serving._unit_run_cmd)
                            # re-issues the unit's declared concurrency cap
                            # instead of the recipe default. None = no cap.
                            "max_num_seqs": u.get("max_num_seqs"),
                            "uniform_pool": pool})
    for node in _env_keepalive_nodes():
        key = (node, default_port)
        if key not in seen:
            seen.add(key)
            out.append({"node": node, "port": default_port, "recipe": None,
                        "id": f"{node}:{default_port}",
                        "nodes": [node], "tp": None})
    return out


def fleet_down_cmd():
    """`sparkrun stop --all` — stop ALL sparkrun workloads fleet-wide.

    The SINGLE fleet-down command. The raw sparkrun stop string for a full
    fleet down is built HERE and here only, then consumed by BOTH the
    ``hscc cluster down`` CLI wrapper (hscc-cluster/hscc.py) and
    ``autodown.teardown()`` — autodown no longer constructs its own raw
    per-unit stop strings. ``--all`` stops every sparkrun container on the
    configured cluster, so a full teardown powers the ENTIRE serving layer
    down (orchestrator AND keepalive workers) — the whole point of the feature.
    """
    return ["sparkrun", "stop", "--all", "--cluster", HSCC_CLUSTER]


def is_uniform_pool(serving):
    """True when serving.json declares a ``uniform_pool`` fleet.

    Mirrors ``template_intent.ResolvedPlan.uniform_pool`` (written to
    serving.json by the template apply). Under a uniform pool every unit runs
    the SAME recipe and must serve EITHER role, so role-derived single aliases
    are wrong on the wake path. Top-level key, not per-unit: the flag describes
    the fleet.
    """
    if not isinstance(serving, dict):
        return False
    return bool(serving.get("uniform_pool"))


def _role_alias(role):
    """The stable logical alias a unit advertises, decided by ROLE identity.

    Mirrors ``cluster_template._unit_alias`` (hscc-cluster/cluster_template.py):
    the orchestrator advertises ``orchestrator-model``; every worker advertises
    ``worker-model``. Decided by role, never by index/name matching — a worker
    whose role string is literally 'orchestrator' still gets ``worker-model``.
    """
    return "orchestrator-model" if role == "orchestrator" else "worker-model"


def _concrete_model(u):
    """The concrete served model id for a unit.

    Prefers the unit's ``model`` field (authoritative in serving.json); falls
    back to the recipe's filename stem (basename without extension), matching
    the template intent's filename-stem heuristic when ``model`` is absent.
    Returns None only when neither yields a usable id.
    """
    m = (u.get("model") or "").strip()
    if m:
        return m
    recipe = (u.get("recipe") or "").strip()
    if recipe:
        return os.path.splitext(os.path.basename(recipe))[0]
    return None


def _served_model_name(u):
    """The ``--served-model-name`` value (``<concrete> <alias>``) for a unit.

    vLLM's multi-name ``--served-model-name`` (nargs='+', space-separated)
    registers BOTH the concrete id and the role alias against the endpoint, so
    a consumer that pins ``worker-model`` / ``orchestrator-model`` keeps
    working across a wake. The names are CARRIED THROUGH from the unit/template
    (this function), NOT trusted from ``serve_cmd`` — so a bogus ``serve_cmd``
    can never cause a wrong alias. Returns None when no concrete id can be
    determined (adds no flag, preserving current behaviour).
    """
    concrete = _concrete_model(u)
    if not concrete:
        return None
    # Under a uniform pool the unit advertises BOTH aliases, exactly as
    # cluster_template._unit_serve_names renders them on the apply path — the
    # two builders MUST agree or sparkrun derives a different intent hash for
    # the same logical unit (see _unit_run_cmd). The flag is stamped onto each
    # entry by fleet_up_plan/keepalive_units from serving.json's top level.
    if u.get("uniform_pool"):
        return f"{concrete} worker-model orchestrator-model"
    return f"{concrete} {_role_alias(u.get('role'))}"


def _flag_after(cmd, flag, default=None):
    """The argv token following ``flag`` in ``cmd``, or ``default``.

    CLI flags are ``(flag, value)`` argv pairs. Missing/empty ⇒ ``default``.
    """
    for i, tok in enumerate(cmd):
        if tok == flag and i + 1 < len(cmd):
            return cmd[i + 1]
    return default


# Recipe overrides ride as the repeatable `-o key=value` pair (sparkrun has no
# dedicated flag for them — verified against the live `sparkrun run --help`:
# "-o, --option TEXT  Override any recipe default: -o key=value (repeatable)").
# This is how `max_num_seqs` reaches vLLM, on both the apply path
# (cluster_template._render_serve_cmd) and the wake path (_unit_run_cmd).
OPTION_FLAGS = ("-o", "--option")


def _option_overrides(cmd):
    """{key: value} for every `-o key=value` / `--option key=value` in ``cmd``.

    Mirrors ``cluster_template._serve_cmd_flags``'s handling of the same pairs,
    which is the form the apply path RECORDS in serve_cmd. Folding both spellings
    (`-o`, `--option`) into the same key is what lets the drift canary compare a
    recorded command and a derived command without the spelling of the flag
    reading as drift, and without the `-o` token (no `--` prefix) being mistaken
    for a positional.
    """
    out = {}
    for i, tok in enumerate(cmd):
        if tok in OPTION_FLAGS and i + 1 < len(cmd):
            key, _, val = str(cmd[i + 1]).partition("=")
            out[key] = val
    return out


def _max_num_seqs_from(unit):
    """The unit's per-unit vLLM concurrency cap as an int, or None.

    Sanitised rather than trusted: serving.json is operator-editable, and a
    bool / float / string / non-positive value here would reach sparkrun as a
    malformed `-o max_num_seqs=…`. None of those are meaningful caps, so they
    degrade to "no cap" (the recipe default), which is the pre-existing
    behaviour for a unit that never stated one. The template parse path
    (template_intent._max_num_seqs_from) is the strict one that REJECTS such
    values; this one only has to avoid emitting garbage.
    """
    raw = unit.get("max_num_seqs")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 1 else None


def _recorded_launch_cmd(u):
    """The unit's recorded ``serve_cmd`` as a launch argv, or None.

    A usable record is the argv list the apply path wrote
    (``cluster_template._render_serve_cmd``): ``["sparkrun", "run", <recipe>,
    ...]``. Anything else — absent, a string, a non-run argv, a record with a
    non-string token — is None, i.e. "no usable record", which sends the caller
    to the field rebuild rather than to a half-trusted argv.

    The recipe token is ``expanduser``-ed HERE too (t_09708c17): the record is
    copied out of serving.json as written, and the command is executed WITHOUT a
    shell, so a recorded ``~/…`` would reach sparkrun as a literal tilde and it
    would answer "Recipe '~…' not found". Same rule as every other recipe read
    in this module (:func:`_concrete_model`'s callers, :func:`_serve_cmd_mismatch`).
    """
    sc = u.get("serve_cmd")
    if (not isinstance(sc, list) or len(sc) < 3
            or not all(isinstance(tok, str) for tok in sc)
            or sc[0] != "sparkrun" or sc[1] != "run"):
        return None
    cmd = list(sc)
    cmd[2] = os.path.expanduser(cmd[2])
    return cmd


def _serve_cmd_placement_mismatch(u):
    """'' when the recorded serve_cmd's PLACEMENT matches the unit's fields.

    Placement = the fields that decide WHERE a workload starts: the recipe path,
    the ``--hosts`` node set, the ``--port``. This is the half of
    :func:`_serve_cmd_mismatch` that a caller must clear before it is willing to
    EXECUTE a recorded command: a record whose placement is stale could start a
    model on the wrong node, so it is refused. Its flags (``--served-model-name``
    / ``--tp`` / ``-o``) are deliberately NOT compared here — that half is the
    drift CANARY, which exists to report a derived command that disagrees with
    the record; on the resume path the record IS the authority (see
    :func:`_unit_run_cmd`), so a flag the unit's own fields dropped must not
    read as a reason to discard the record.

    '' also answers a unit with no record, meaning "nothing to refuse".
    """
    sc = (u.get("serve_cmd") or [])
    if not isinstance(sc, list) or not sc:
        return ""
    recipe = os.path.expanduser(u.get("recipe") or "") or None
    if recipe and os.path.expanduser(_flag_after(sc, "run", "")) != recipe:
        return (f"serve_cmd recipe {_flag_after(sc, 'run', '')!r} != unit "
                f"recipe {recipe!r}")
    nodes = sorted(n for n in (u.get("nodes") or []) if n)
    if nodes:
        hosts = _flag_after(sc, "--hosts", "")
        if sorted(h.strip() for h in hosts.split(",") if h.strip()) != nodes:
            return (f"serve_cmd --hosts {hosts!r} != unit nodes {nodes!r}")
    port = str(u.get("port") or _flag_after(sc, "--port", "") or "")
    if port:
        sc_port = _flag_after(sc, "--port", "")
        if sc_port and sc_port != port:
            return f"serve_cmd --port {sc_port!r} != unit port {port!r}"
    return ""


def _serve_cmd_mismatch(u, cmd):
    """'' if unit's serve_cmd agrees with its authoritative fields, else a reason.

    ``serve_cmd`` in serving.json is a RECORDED artifact (the template apply
    writes it for drift comparison) and is NEVER an execution source on the
    fleet-up wake path — ``fleet_up_plan`` always builds each start command from
    the unit's real ``recipe``/``nodes``/``port``. But a ``serve_cmd`` that
    disagrees with those fields is a red flag (a rehosted unit, a changed
    alias, a stale record) that must be surfaced loudly rather than silently
    diverging. The placement half (recipe path, ``--hosts`` node set,
    ``--port``) is :func:`_serve_cmd_placement_mismatch`, shared with the one
    caller that DOES execute a record; the rest is compared here. Returns the
    first mismatch found, or '' when they agree (or the unit has no serve_cmd).
    """
    sc = (u.get("serve_cmd") or [])
    if not isinstance(sc, list) or not sc:
        return ""
    mism = _serve_cmd_placement_mismatch(u)
    if mism:
        return mism
    # The flags sparkrun folds into its INTENT HASH beyond recipe/hosts/port.
    # The apply path (cluster_template._render_serve_cmd) records them in
    # serve_cmd; this module derives them independently for the wake path. If
    # the two ever disagree, --ensure derives a different cluster_id and
    # recreates (or duplicates) the unit with the WRONG served aliases — the
    # uniform_pool collapse. Compared here so that drift is loud, not silent.
    for flag in ("--served-model-name", "--tp"):
        want = _flag_after(cmd, flag)
        got = _flag_after(sc, flag)
        if want is not None and got is not None and got != want:
            return f"serve_cmd {flag} {got!r} != derived {want!r}"
    # Recipe overrides (`-o key=value`) are NOT part of the intent hash —
    # sparkrun deliberately does not hash serve args
    # (sparkrun.orchestration.job_metadata.generate_intent_id hashes runtime/model/
    # container/port/served-model-name/parallelism only), so a disagreement here
    # can never spawn a duplicate container. It is still worth being loud,
    # because the recorded command is the only other place the fleet's intended
    # launch knobs live: a record that carries a `-o` the derived command lacks
    # means the unit's own fields DROPPED that knob, and the wake would restart
    # it at the RECIPE default instead of at the declared value (this is exactly
    # how a `max_num_seqs` cap went missing after an autodown cycle).
    rec_opts = _option_overrides(sc)
    der_opts = _option_overrides(cmd)
    for key in sorted(set(rec_opts) | set(der_opts)):
        got, want = rec_opts.get(key), der_opts.get(key)
        if got == want:
            continue
        if got is None:
            return (f"serve_cmd has no -o {key} but derived command uses "
                    f"-o {key}={want!r} — the record predates the declared "
                    f"override (the fleet is NOT running it)")
        if want is None:
            return (f"serve_cmd -o {key}={got!r} but derived command has no "
                    f"-o {key} — the unit's own fields dropped a knob the "
                    f"record still carries (wake would restart it at the "
                    f"recipe default)")
        return f"serve_cmd -o {key}={got!r} != derived -o {key}={want!r}"
    return ""


def _unit_run_cmd(unit, prefer_serve_cmd=False):
    """The ``sparkrun run`` command that (re)starts a unit AS DEFINED.

    SINGLE source of truth for the launch command, shared by ``fleet_up_plan``
    (``hscc cluster up`` / wake) and the daemon's gentle relaunch
    (health.check_workers). It MUST carry every input sparkrun folds into the
    intent hash (``recipe``, ``port``, ``--served-model-name``, ``--tp``) — if
    the two paths ever diverge here, sparkrun derives a DIFFERENT cluster_id
    for the same logical unit and ``--ensure`` then launches a PARALLEL
    DUPLICATE instead of re-issuing the declared workload (t_e1ff0e8e).

    ``unit`` needs ``recipe``, ``nodes``, ``port``, and (for the served name /
    parallelism) ``model``, ``role``, ``tp``. ``fleet_up_plan``'s plan entries
    and ``keepalive_units``' per-node entries both provide these.

    ``prefer_serve_cmd=True`` (the node-resume path only, t_09708c17) returns
    the unit's RECORDED ``serve_cmd`` verbatim when it carries a usable one,
    because a resume has to reproduce the EXACT argv the unit was launched with:
    the field rebuild below derives the served names from the unit's own fields,
    and for a ``uniform_pool`` unit those fields cannot reconstruct what the
    apply path actually advertised — two names instead of three is a different
    intent hash, so ``--ensure`` launches a DIFFERENT workload and the node
    leaves the pool. The record is refused (and the rebuild used) when its
    PLACEMENT disagrees with the unit's fields — see
    :func:`_serve_cmd_placement_mismatch`; starting a model on the wrong node is
    never what a stale record should cause. Every other caller leaves this False
    and keeps the field rebuild, so the autodown-cycle rule that a bogus
    ``serve_cmd`` must not be able to move the fleet still holds on those paths.

    The intent flags come from :func:`_unit_intent` — the same pairs
    :func:`unit_stop_cmd` splices into ``sparkrun stop``. A unit's run argv and
    stop argv are therefore built from ONE derivation (t_8ad06a53).

    Every derived launch ends with ``--no-ready-wait`` (t_86f20269): a
    multi-name ``--served-model-name`` poisons sparkrun's own startup probe
    (it sends the value verbatim as the probe's ``model``; vLLM resolves
    served names exactly), so readiness after a wake launch belongs to
    hscc's per-tick health checks. See the emission site for the full
    decision record. The ``prefer_serve_cmd`` path returns the RECORDED
    apply-path command and therefore does NOT carry the flag — a resume
    reproduces its unit's original launch verbatim (t_09708c17).
    """
    if prefer_serve_cmd:
        recorded = _recorded_launch_cmd(unit)
        if recorded is not None:
            why = _serve_cmd_placement_mismatch(unit)
            if not why:
                return recorded
            _serving_warn(f"_unit_run_cmd: recorded serve_cmd for unit "
                          f"{unit.get('id')!r} refused ({why}); derived "
                          f"command issued")
    pairs = dict(_unit_intent(unit))
    # expanduser the recipe (t_09708c17): serving.json is operator-editable and
    # stores "~/…" for some units, but this argv is executed WITHOUT a shell, so
    # a literal tilde reaches sparkrun and it answers "Recipe '~…' not found".
    # Every other recipe read in this module already expands; this builder was
    # the gap. Non-string values pass through untouched (a unit with no recipe
    # must fail the way it fails today, not here), and the recorded path above
    # expands its own token rather than rewriting an absolute one.
    recipe = unit["recipe"]
    if isinstance(recipe, str):
        recipe = os.path.expanduser(recipe)
    cmd = ["sparkrun", "run", recipe, "--cluster", HSCC_CLUSTER,
           "--hosts", pairs["--hosts"],
           # `--port` here, not `pairs["--port"]`: a unit whose port key exists
           # but is None used to reach sparkrun as `--port None`, and the stop's
           # builder drops that pair (a stop with no port is honest about not
           # knowing it). The launch's garbage-in behaviour is preserved rather
           # than quietly changing a launch argv in flight — `fleet_up_plan`
           # always fills the port, so the two builders still agree for every
           # real unit.
           "--port", pairs.get("--port", str(unit["port"])),
           "--no-follow", "--ensure"]
    # --served-model-name <concrete> <role-alias>: carry the served model
    # names through from the unit into the start command, the SAME way the
    # sanctioned template path renders them (cluster_template._render_serve_cmd).
    # This is what makes vLLM (re)started by a wake serve the alias, so the
    # 38 role profiles that pin worker-model / orchestrator-model keep
    # working after an autodown cycle. The names come from the unit's own
    # fields (role → alias, model/recipe → concrete), NEVER from serve_cmd —
    # and so does the stop's copy of them (`unit_stop_cmd` / `_unit_intent`).
    # The resume path that DOES take the record (``prefer_serve_cmd``, above) is
    # the operator's 11-22 ruling for resume only: reproduce the original
    # launch, record included — and it never reaches this derivation, so the
    # rule above still holds for every path that has to re-derive.
    # --tp rides with it, ALWAYS emitted, tp=1 included, because
    # cluster_template._render_serve_cmd does. Omitting it for tp=1 made this
    # builder's argv differ from the applied template's for every single-node
    # unit, which is precisely the intent-hash divergence the docstring above
    # warns about.
    for flag in ("--served-model-name", "--tp"):
        if flag in pairs:
            cmd.extend([flag, pairs[flag]])
    # Then the recipe overrides, LAST — the same position
    # cluster_template._render_serve_cmd puts them in, so a recorded serve_cmd
    # and a derived wake command for one unit read alike.
    #
    # `max_num_seqs` MUST ride here or the cap is silently lost on every wake:
    # serving.json is the only record of what the template declared (the
    # template itself is never re-read by this path), and sparkrun does NOT hash
    # serve args into the intent id — so an omitted cap is not a duplicate-
    # container hazard, it is a unit that comes back at its RECIPE default
    # (flash-next ships 8) after an autodown/reboot/heal cycle, while the
    # operator's per-node rule says <=5. Emitting it keeps the value faithful
    # across the whole lifecycle.
    cap = _max_num_seqs_from(unit)
    if cap is not None:
        cmd.extend(["-o", f"max_num_seqs={cap}"])
    # t_86f20269: every wake/relaunch launch skips sparkrun's startup
    # readiness WAIT. sparkrun's own probe sends
    # ``overrides["served_model_name"]`` VERBATIM as the probe request's
    # ``model`` (sparkrun orchestration/startup.py:224). This builder's
    # ``--served-model-name`` is deliberately multi-name (``<concrete>
    # <alias...>``), and vLLM resolves a served name exactly — so the probe
    # never sees a first non-empty token, the port+health+inference budgets
    # burn to ~66 min, and ``sparkrun run`` exits 1 on a unit that is in
    # fact serving (observed: relaunch-10.0.0.x-8003.log, 3944.6s total,
    # reason "inference"). Readiness after a wake launch is ALREADY hscc's
    # own job: ``health.check_workers`` re-probes every keep-alive unit each
    # tick with the load grace and heal machinery, and the per-unit wedge
    # probe (``health._probe_unit_generation``) discovers its model from the
    # unit's OWN ``/v1/models`` — so a multi-name value can never poison
    # hscc's probe the way it poisons sparkrun's. Rejected alternative —
    # sending only the first served name here: it drops the role aliases
    # AND changes sparkrun's intent hash, which is the t_e1ff0e8e
    # parallel-duplicate class. Never add a flag that changes an intent
    # input; ``--no-ready-wait`` is pure run-time behaviour, so
    # ``--ensure`` still re-issues the declared workload unchanged.
    cmd.append("--no-ready-wait")
    return cmd


def fleet_up_plan(serving=None):
    """Ordered start plan for EVERY serving.json unit (orchestrator FIRST, then
    workers sorted by id) — the full fleet-up set.

    **Fleet-up restores the WHOLE serving layer**, not just the non-keepalive
    non-orchestrator units: orchestrator AND keepalive AND non-keepalive
    workers all come back up. This is the exact reverse of ``fleet_down_cmd``
    (which takes everything down). Kept alive: there is no C4 exemption on the
    way up.

    Start commands reuse the existing start path (no new mechanism): the
    ``serving.VLLM_START_CMD`` form (serving.py:150-153) — ``sparkrun run
    <recipe> --cluster hscc --hosts <nodes> --port <port> --no-follow
    --ensure`` — with the unit's OWN recipe (``orchestrator_recipe`` for the
    orchestrator, ``u.recipe`` for a worker), falling back to the hardcoded
    ``VLLM_RECIPE`` (the same form autodown's per-unit start used before the
    fleet wrapper absorbed it).

    Each returned entry: ``{"kind", "nodes", "port", "unit_id", "cmd",
    "keepalive"}`` (``keepalive`` True for a keepalive worker). Empty/missing
    ``serving`` ⇒ ``[]`` (nothing to start). Used by BOTH ``hscc cluster up``
    and ``autodown.autoup()``.
    """
    if serving is None:
        serving = load_serving()
    if not isinstance(serving, dict):
        return []
    pool = is_uniform_pool(serving)
    orch = []
    workers = []
    for u in (serving.get("units", []) or []):
        if not isinstance(u, dict):
            continue
        nodes = [n for n in (u.get("nodes") or []) if n]
        if not nodes:
            continue
        role = u.get("role")
        unit_id = u.get("id") or ",".join(nodes)
        port = u.get("port") or serving_port(serving)
        if role == "orchestrator":
            recipe = orchestrator_recipe(serving) or _topo_value("VLLM_RECIPE")
            orch.append({"kind": "orchestrator", "role": role,
                         "nodes": nodes, "port": port, "unit_id": unit_id,
                         "recipe": recipe, "keepalive": False,
                         "model": u.get("model"), "serve_cmd": u.get("serve_cmd"),
                         "tp": u.get("tp"), "uniform_pool": pool,
                         "max_num_seqs": u.get("max_num_seqs")})
        elif role == "worker":
            # BOTH keepalive and non-keepalive workers come up on fleet-up.
            recipe = u.get("recipe") or _topo_value("VLLM_RECIPE")
            recipe = os.path.expanduser(recipe) if recipe else None
            workers.append({"kind": "worker", "role": role,
                            "nodes": nodes, "port": port, "unit_id": unit_id,
                            "recipe": recipe,
                            "keepalive": bool(u.get("keepalive")),
                            "model": u.get("model"),
                            "serve_cmd": u.get("serve_cmd"),
                            "tp": u.get("tp"), "uniform_pool": pool,
                            "max_num_seqs": u.get("max_num_seqs")})
    workers.sort(key=lambda e: e["unit_id"])
    plan = orch + workers
    cmds = []
    for e in plan:
        cmd = _unit_run_cmd(e)
        # Surface (loudly, but do NOT run) a serve_cmd that disagrees with the
        # authoritative recipe/nodes/port — refusing to act on a corrupt record
        # rather than starting a model on the wrong hosts. The unit's OWN
        # derived command is still issued (correct recipe/hosts/alias).
        mism = _serve_cmd_mismatch(e, cmd)
        if mism:
            _serving_warn(f"fleet_up_plan: unit {e['unit_id']!r} serve_cmd "
                          f"refused ({mism}); using derived command")
        cmds.append({"kind": e["kind"], "nodes": e["nodes"], "port": e["port"],
                     "unit_id": e["unit_id"], "cmd": cmd,
                     "keepalive": e["keepalive"]})
    return cmds


def _resolve_serving_overlay():
    """Overlay serving.json onto PRIMARY_NODE + ORCH_NODES.

    Returns True when topology was applied, False when serving.json is
    absent/invalid. No logging here: this runs inside the resolver, which may
    run inside the first read of a topology name.
    """
    global PRIMARY_NODE, ORCH_NODES, KEEPALIVE_NODES, VLLM_RECIPE
    serving = load_serving()
    if serving is None:
        ORCH_NODES = {_topo_value("PRIMARY_NODE")}
        KEEPALIVE_NODES = _env_keepalive_nodes()
        return False
    head = orchestrator_head(serving)
    if head:
        PRIMARY_NODE = head
    orch_recipe = orchestrator_recipe(serving)
    if orch_recipe:
        VLLM_RECIPE = orch_recipe
    ORCH_NODES = orchestrator_nodes(serving) or {_topo_value("PRIMARY_NODE")}
    KEEPALIVE_NODES = keepalive_nodes(serving) - ORCH_NODES
    return True


def resolve_cluster_config():
    """Resolve gateway/workers/NAS from cluster.json, falling back to sparkrun.

    The resolver — not the trigger (t_8d2eb400). First READ of a lazy topology
    name runs this once via the module ``__getattr__``; the daemon loop calls
    it explicitly at startup so its fleet checks run against resolved values,
    exactly as when a module-level call did it at import. Calling it directly
    always re-runs the resolution (operators/tests keep the eager contract),
    and it never raises: every failure path lands on the documented default or
    a loud warning.
    """
    global NAS_HOST, PRIMARY_NODE, ORCH_NODES, KEEPALIVE_NODES
    global _topo_resolved, _topo_resolving
    _topo_resolved = True   # set BEFORE resolving: a read inside this body
    _topo_resolving = True  # must not re-trigger the resolver
    try:
        _resolve_cluster_config_body()
    finally:
        _topo_resolving = False


def _resolve_cluster_config_body():
    """The resolution itself (no flag bookkeeping — see resolve_cluster_config)."""
    global NAS_HOST, PRIMARY_NODE, ORCH_NODES, KEEPALIVE_NODES
    try:
        with open(CLUSTER_JSON) as f:
            config = json.load(f)
        if not isinstance(config, dict):
            raise ValueError("cluster.json is not a JSON object")
        gateway = config.get("gateway", {})
        workers = config.get("workers", [])
        nas_devices = config.get("nasDevices", [])

        # Primary node = gateway
        if gateway:
            PRIMARY_NODE = gateway.get("ip", _topo_value("PRIMARY_NODE"))
        elif workers:
            PRIMARY_NODE = workers[0].get("ip", _topo_value("PRIMARY_NODE"))

        # NAS
        if nas_devices:
            NAS_HOST = nas_devices[0].get("ip", _topo_value("NAS_HOST"))

        # serving.json overlay
        _resolve_serving_overlay()
        _rebuild_vllm_cmds()
        return

    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError, ValueError) as e:
        _serving_warn(f"cluster.json present but unparseable ({e}) — trying "
                      f"sparkrun fallback")

    # Fallback: resolve the default cluster's primary host from sparkrun.
    #
    # t_be4b94ca: this used to be ``subprocess.run("timeout 2 sparkrun cluster
    # list --json", shell=True, ...)``. A shell string cannot be argv-rewritten
    # by sparkrun_bin.exec_argv, so the HSCC_SPARKRUN_BIN hermetic pin (and the
    # suite's sparkrun argv fence) were invisible to it — three tests that
    # deliberately hit this fallback exec'd the operator's LIVE CLI. It is now
    # a LIST argv built by sparkrun_bin.argv (the repo's single execution
    # chokepoint: PATH-first absolute resolution + the override), and the
    # `timeout` wrapper is the subprocess' own timeout= instead of the shell
    # binary (which is not even on every PATH — macOS keeps it in Homebrew).
    # timeout=3 keeps the old `timeout 2` fast-fail shape: topology resolution
    # runs on first USE of a daemon name and must not stall a health check.
    try:
        from .sparkrun_bin import argv as _sparkrun_argv
    except ImportError:  # standalone import context
        from sparkrun_bin import argv as _sparkrun_argv
    try:
        result = subprocess.run(
            _sparkrun_argv("cluster", "list", "--json"),
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0 and result.stdout.strip():
            clusters = json.loads(result.stdout.strip())
            for cluster in clusters:
                if cluster.get("default"):
                    hosts = cluster.get("hosts", [])
                    if hosts:
                        PRIMARY_NODE = hosts[0].split(":")[0]
                    break
    except (json.JSONDecodeError, KeyError, IndexError, AttributeError,
            subprocess.SubprocessError, OSError) as e:
        _serving_warn(f"sparkrun cluster fallback failed ({e})")

    # serving.json overlay applies on every path
    applied = _resolve_serving_overlay()
    if not applied:
        _serving_warn(f"no serving.json overlay; using PRIMARY_NODE="
                      f"{_topo_value('PRIMARY_NODE')} (cluster.json/sparkrun "
                      f"or hardcoded default), ORCH_NODES="
                      f"{sorted(_topo_value('ORCH_NODES'))}")
    _rebuild_vllm_cmds()


# ── Orchestrator follower helpers ─────────────────────────────────────────

ORCH_ENDPOINT_STATE = os.path.expanduser("~/.hscc/orch-endpoint")
PROFILES_DIR = os.path.expanduser("~/.hermes/profiles")


def _endpoint_healthy(endpoint, timeout=5):
    """True iff GET <endpoint>/models returns HTTP 200."""
    try:
        res = subprocess.run(
            ["curl", "-sf", "-o", "/dev/null", "-w", "%{http_code}",
             "--max-time", str(timeout), f"{endpoint}/models"],
            capture_output=True, text=True, timeout=timeout + 2,
        )
        return res.returncode == 0 and res.stdout.strip() == "200"
    except Exception:
        return False


_BASE_URL_RE = re.compile(
    r'^(?P<indent>\s*)base_url:\s*(?P<q>["\']?)(?P<url>\S+?)(?P=q)\s*$')


def _read_prev_orch_endpoint():
    try:
        with open(ORCH_ENDPOINT_STATE) as f:
            return f.read().strip() or None
    except (FileNotFoundError, OSError):
        return None


def _write_prev_orch_endpoint(endpoint):
    from .health import log  # lazy to avoid circular import
    try:
        tmp = ORCH_ENDPOINT_STATE + ".tmp"
        with open(tmp, "w") as f:
            f.write(endpoint)
        os.replace(tmp, ORCH_ENDPOINT_STATE)
    except OSError as e:
        log(f"base_url follower: could not persist orch endpoint: {e}", "WARN")


def update_orchestrator_followers():
    """Repoint managed profiles that track the OLD orchestrator endpoint to the
    NEW one when serving.json re-maps the orchestrator.

    Only profiles whose base_url == the previously-applied orchestrator endpoint
    are rewritten. Worker profiles point at their own node and never match,
    so the model split is preserved. The new endpoint is health-validated
    before any file is touched. No-op on first run.
    """
    from .health import log  # circular import guard
    
    serving = load_serving()
    new_endpoint = orchestrator_endpoint(serving)
    if not new_endpoint:
        return
    old_endpoint = _read_prev_orch_endpoint()
    if old_endpoint == new_endpoint:
        return
    if old_endpoint is None:
        _write_prev_orch_endpoint(new_endpoint)
        return
    
    if not _endpoint_healthy(new_endpoint):
        log(f"base_url follower: new orchestrator {new_endpoint} not healthy "
            f"(/models != 200); deferring profile rewrites", "WARN")
        return

    if not os.path.isdir(PROFILES_DIR):
        _write_prev_orch_endpoint(new_endpoint)
        return

    changed = 0
    had_failure = False
    for name in sorted(os.listdir(PROFILES_DIR)):
        cfg = os.path.join(PROFILES_DIR, name, "config.yaml")
        if not os.path.isfile(cfg):
            continue
        try:
            with open(cfg) as f:
                lines = f.readlines()
        except OSError as e:
            log(f"base_url follower: cannot read {cfg}: {e}", "WARN")
            had_failure = True
            continue
        dirty = False
        for i, line in enumerate(lines):
            m = _BASE_URL_RE.match(line.rstrip("\n"))
            if not m:
                continue
            repl = compute_base_url_change(m.group("url"), old_endpoint,
                                           new_endpoint)
            if repl:
                lines[i] = f'{m.group("indent")}base_url: {repl}\n'
                dirty = True
        if not dirty:
            continue
        try:
            tmp = cfg + ".tmp"
            with open(tmp, "w") as f:
                f.writelines(lines)
            os.replace(tmp, cfg)
            changed += 1
            log(f"base_url follower: {name} -> {new_endpoint}")
        except OSError as e:
            log(f"base_url follower: cannot write {cfg}: {e}", "WARN")
            had_failure = True

    if had_failure:
        log(f"base_url follower: {old_endpoint} -> {new_endpoint}, "
            f"{changed} updated but some profiles FAILED; endpoint state NOT "
            f"advanced — will retry next tick", "ERROR")
        return
    log(f"base_url follower: {old_endpoint} -> {new_endpoint}, "
        f"{changed} profile(s) updated")
    _write_prev_orch_endpoint(new_endpoint)


# NOTE (t_8d2eb400, audit BROKEN B11): this module used to end with a
# module-level ``resolve_cluster_config()`` call — importing the CLI shelled
# ``sparkrun cluster list --json`` on every invocation and every --help in a
# fresh HOME. Resolution is LAZY now: the first READ of a topology name
# resolves it (module __getattr__ above); the daemon resolves eagerly in
# ``daemon_ops.run_daemon_loop`` where it always belongs.
