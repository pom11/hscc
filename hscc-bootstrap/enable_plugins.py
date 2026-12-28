"""Idempotently wire HSCC into ~/.hermes/config.yaml.

Nine things must be true for the HSCC fleet to actually work:
  1. each plugin name is in ``plugins.enabled`` (Hermes only loads enabled plugins);
  2. each plugin's toolset is in the top-level ``toolsets`` (a tool is gated by its
     toolset — without it the tool registers but no agent can call it);
  3. kanban routing sends catch-all work to a WORKER, not the orchestrator
     (``kanban.default_assignee`` + concurrency caps);
  4. orchestrator subagents run on the WORKER pool, not the gateway GPU
     (``delegation.base_url`` → the load-balanced worker proxy);
  5. Bitwarden secrets manager is enabled when HSCC_BITWARDEN_PROJECT_ID is set,
     so API keys live in BSM instead of plaintext .env / config.yaml;
  6. prompt caching TTL is set to 1hr so long-running autonomous tasks (kanban
     workers, cron jobs) benefit from cached prompt prefixes across restarts;
  7. cluster-guard hook is installed and wired so provision/restart operations
     are capacity-gated and all cluster ops are audited;
  8. dashboard public_url is configured for network access;
  9. every root AND every profile config names ``memory.provider:
     memori_byodb`` (the fleet's local-SQLite long-term memory — a config
     without it silently runs Hermes' built-in provider; a foreign provider
     an operator set is warned about, never clobbered).

Bootstrap calls this so a fresh install is fully wired, not half-wired and
silently dumping all work onto the orchestrator. Safe to re-run: only fills
missing/default values, never clobbers a value the operator deliberately set,
preserves the rest of the config, backs up once before writing.

Model aliases: the defaults below name STABLE LOGICAL ALIASES
(``orchestrator-model``, ``worker-model``), NOT concrete model ids. The aliases
are resolved to a real served model id at the serving layer, so swapping a
model or template changes ONE thing (the alias mapping) instead of ~35 copied
concrete ids scattered across the config. An operator who wants a concrete id
regardless can still force one via the ``HSCC_*_MODEL`` env overrides — those
bypass the alias and are written verbatim. Bootstrap only emits the alias; the
serving layer is what resolves alias → concrete id.
"""
import argparse
import os
import sys

import _theme

# Sibling modules in hscc-bootstrap/. Installed runtimes get the whole directory
# (install_payload's DEFAULT_PAYLOAD ships hscc-bootstrap), so this import
# resolves in both the repo and the runtime dir; the sys.path fallback covers a
# caller that imported this file by absolute path without its dir on the path.
#
# ``doctor_rows`` is imported for ONE thing: ``under_pytest()``, the single
# child-visible in-suite predicate (t_eb768c2a). This module has a live probe of
# its own (``_probe_compaction_endpoint``) and a fence that has to be able to see
# the door this file is exec'd in by a test suite — see the ruling there.
try:
    import backup_util
    import doctor_rows
except ImportError:  # pragma: no cover - import-path robustness only
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import backup_util
    import doctor_rows

HSCC_PLUGINS = ["hscc-cluster", "hscc-commands", "sparkrun-hermes"]

# Cluster-guard hook — lives in hscc-bootstrap/hooks/cluster-guard.py in the
# repo; installed to ~/.hermes/hooks/cluster-guard.py at bootstrap time.
# HERMES_HOME-aware: bootstrap.sh exports it, and an install into an
# alternate home must not reach back into the operator's live ~/.hermes.
HOOKS_DIR = os.path.join(
    os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"), "hooks")
CLUSTER_GUARD_DST = os.path.join(HOOKS_DIR, "cluster-guard.py")
CLUSTER_GUARD_COMMAND = f"python3 {CLUSTER_GUARD_DST}"
# Set by tests/conftest.py to the throwaway dir it redirects the two paths
# above into. None in production — see _hooks_dst() for why the redirection
# exists (the suites run with HERMES_HOME exported at the operator's live
# profile, and these paths are bound from it at import time).
_CLUSTER_GUARD_SANDBOX = None
# Toolsets the orchestrator needs:
#   hscc-cluster — cluster ops (orchestrator-only)
#   sparkrun     — sparkrun_exec passthrough
#   delegation   — the delegate_task tool, so the orchestrator can actually spawn
#                  subagents (they run on the worker pool via delegation.base_url).
#                  Without this the orchestrator has no way to delegate and does
#                  everything inline.
# hscc-commands registers slash COMMANDS (not a toolset), so it is absent here.
HSCC_TOOLSETS = ["hscc-cluster", "sparkrun", "delegation"]

# Fleet-routing defaults. The worker proxy (sparkrun LiteLLM LB) load-balances
# every worker GPU behind one URL; env-overridable to match the generator.
WORKER_PROXY_URL = os.environ.get("HSCC_WORKER_PROXY_URL", "http://localhost:4000/v1")
WORKER_MODEL = os.environ.get("HSCC_WORKER_MODEL", "worker-model")
WORKER_PROXY_KEY = os.environ.get("HSCC_WORKER_PROXY_KEY", "sk-sparkrun")
DEFAULT_ASSIGNEE = os.environ.get("HSCC_DEFAULT_ASSIGNEE", "worker")
# Concurrency: board-wide cap + per-profile cap. Defaults are the FLEET answer
# — the same 10/3 that preserve_gateway_env.hscc_gateway_env() re-asserts into
# the gateway plist and that the live ~/.hermes/config.yaml carries. They used
# to be 30/10 (t_dd03a5c7 / W1 t_fa5bc898): the fleet's 10/3 lived ONLY as
# gateway-plist env, and a bootstrap CLI run never has that env, so every
# fresh home was fill-wired to the old loose pair — the named 30/10 footgun.
# Env stays the override; fill-if-absent keeps any cap a config already names.
MAX_IN_PROGRESS = int(os.environ.get("HSCC_MAX_IN_PROGRESS", "10"))
MAX_IN_PROGRESS_PER_PROFILE = int(os.environ.get("HSCC_MAX_IN_PROGRESS_PER_PROFILE", "3"))
# WS4 review flow: auto-pair a reviewer task behind each coder/role task, and
# escalate after N consecutive rejects (the circuit breaker's failure_limit).
REVIEW_ROLES = os.environ.get(
    "HSCC_REVIEW_ROLES",
    "worker,coder,backend-engineer,frontend-engineer,ml-engineer,data-engineer,devops-engineer").split(",")
REVIEWER_PROFILE = os.environ.get("HSCC_REVIEWER_PROFILE", "reviewer")
REJECT_ESCALATE_LIMIT = int(os.environ.get("HSCC_REJECT_ESCALATE_LIMIT", "3"))
# Subagent parallelism per delegate batch. Default 2 = live parity
# (t_dd03a5c7): the live config has carried 2 since the operator set it, and
# the old code default 9 was the same footgun shape as the 30/10 caps — a
# loose default a fresh home would be wired to. An operator who grows the
# worker pool raises this via HSCC_MAX_CONCURRENT_CHILDREN (or edits config;
# fill-if-absent then preserves it). Spawn depth stays flat (1) by default;
# nesting (2+) multiplies cost and is opt-in.
MAX_CONCURRENT_CHILDREN = int(os.environ.get("HSCC_MAX_CONCURRENT_CHILDREN", "2"))
# Gateway LAN IPs — env-overridable; defaults match the live HSCC topology.
# ORCH_MODEL_HOST: the orchestrator vLLM node (runs models :8000)
# GATEWAY_HOST: the gateway Mac Studio (runs Hermes + dashboard :3000 + LB :4000)
ORCH_MODEL_HOST = os.environ.get("HSCC_ORCH_MODEL_HOST", "192.0.2.244")
GATEWAY_HOST = os.environ.get("HSCC_GATEWAY_HOST", "192.0.2.245")

# Orchestrator model alias: the vLLM model served on ORCH_MODEL_HOST:8000/v1.
# Used by compaction + the text auxiliaries when their URL defaults to the
# orchestrator endpoint. Defaults to the STABLE ALIAS ``orchestrator-model``
# (resolved to a concrete served id at the serving layer), so swapping the
# orchestrator's served model changes ONE thing — the alias mapping — not
# every copied concrete id. MUST resolve to a model actually served there: a
# stale id 404s every call and the auxiliary-client fallback chain then
# reaches a cloud provider, whose credential read throws under the
# multiplexing secret-scope guard. Env-overridable via HSCC_ORCH_MODEL to
# force a concrete id and short-circuit the alias resolution.
ORCH_MODEL = os.environ.get("HSCC_ORCH_MODEL", "orchestrator-model")

# Context-compaction: compact rarely (high threshold) and run the summarization
# on a dedicated endpoint, not the main model — otherwise a big summary prompt
# competes with real work and wedges the orchestrator (H1). Default the summary
# endpoint to the orchestrator's vLLM (fast MoE A3B) so compaction never runs on
# the busy worker proxy; override with HSCC_COMPACT_URL/_MODEL.
COMPACT_THRESHOLD = float(os.environ.get("HSCC_COMPACT_THRESHOLD", "0.8"))
# When COMPACT_URL defaults to the orch endpoint (:8000), the model MUST be the
# orchestrator-model alias — the worker-model alias resolves to a model not
# registered on the orchestrator, so every compaction call would 404. The
# derivation below reads both aliases end-to-end: orch URL → orchestrator-model,
# any other URL → worker-model. The COMPACT_MODEL env override (HSCC_COMPACT_MODEL)
# still forces a concrete id at runtime.
# The compaction/auxiliary endpoint is DERIVED from ~/.hscc/serving.json, not
# from the ORCH_MODEL_HOST constant above. That constant is a bootstrap-time
# fallback for a machine with no serving.json yet; treating it as the answer was
# the t_417610e6 generator bug: on a uniform_pool fleet serving.json declares
# the orchestrator unit node, and stamping `http://<that node>:8000/v1` into
# every auxiliary.* made 9 of the orchestrator profile's auxiliary calls
# (compression + the 8 text tasks) target an address the gateway Mac cannot
# route to at all, while model/delegation/goal_judge — routed from
# WORKER_PROXY_URL — kept working. Read-only JSON here, no network, no ssh:
# serving.json is the fleet's own record of where things are served (the same
# source hscc_daemon.serving and hscc-roles.generator read).
#
# HSCC_SERVING_JSON overrides the path (tests pin it at a fixture; the deployed
# default is the live file).
SERVING_JSON = os.path.expanduser(
    os.environ.get("HSCC_SERVING_JSON", "~/.hscc/serving.json"))


def _serving_compact_route(path=None):
    """Derive the auxiliary/compaction route from serving.json.

    Returns ``(base_url, is_orchestrator_endpoint, fleet_node_hosts)`` or
    ``(None, None, set())`` when serving.json is missing/unparseable/has no
    usable unit — callers then fall back to the ORCH_MODEL_HOST default.

    * ``uniform_pool`` -> ``(WORKER_PROXY_URL, False, hosts)``. Every pool unit
      advertises BOTH aliases behind the one proxy, so the proxy is both the
      reachable and the correct summarization front; naming the node there
      wastes the pool and dies with the node (mirrors
      hscc-roles.generator._live_orchestrator_endpoint and
      cluster_template._update_hermes_config's uniform_pool branch).
    * pinned (non-uniform) fleet -> ``(http://<orch head>:<port>/v1, True,
      hosts)``, the historical direct form: there the role split is real and
      the orchestrator GPU is the idle summarization endpoint.

    ``fleet_node_hosts`` is every node named by any unit in serving.json. It is
    what lets the fill-empty writers tell "our own old node-direct default"
    apart from "an operator deliberately pointed this somewhere else".
    """
    import json
    try:
        with open(path or SERVING_JSON) as fh:
            data = json.load(fh)
    except Exception:  # missing/unreadable -> caller falls back
        return None, None, set()
    if not isinstance(data, dict):
        return None, None, set()
    units = [u for u in (data.get("units") or []) if isinstance(u, dict)]
    hosts = {str(n) for u in units for n in (u.get("nodes") or [])}
    if data.get("uniform_pool"):
        return WORKER_PROXY_URL, False, hosts
    for u in units:
        nodes = u.get("nodes") or []
        if u.get("role") == "orchestrator" and nodes:
            try:
                port = int(u.get("port") or 8000)
            except (TypeError, ValueError):
                port = 8000
            return f"http://{nodes[0]}:{port}/v1", True, hosts
    return None, None, hosts


_SERVING_URL, _SERVING_IS_ORCH, FLEET_NODE_HOSTS = _serving_compact_route()
# serving.json silent -> the documented bootstrap fallback (a machine with no
# plan applied yet). The node-direct form is only legitimate on that path.
_DEFAULT_COMPACT_URL = _SERVING_URL or f"http://{ORCH_MODEL_HOST}:8000/v1"
_DEFAULT_IS_ORCH = True if _SERVING_URL is None else bool(_SERVING_IS_ORCH)
_COMPACT_URL_RAW = os.environ.get("HSCC_COMPACT_URL", _DEFAULT_COMPACT_URL)
_COMPACT_MODEL_DEFAULT = ORCH_MODEL if (
    _COMPACT_URL_RAW == _DEFAULT_COMPACT_URL and _DEFAULT_IS_ORCH
) else WORKER_MODEL
COMPACT_URL = _COMPACT_URL_RAW
COMPACT_MODEL = os.environ.get("HSCC_COMPACT_MODEL", _COMPACT_MODEL_DEFAULT)
COMPACT_KEY = os.environ.get("HSCC_COMPACT_KEY", "sk-sparkrun")
COMPACT_TIMEOUT = int(os.environ.get("HSCC_COMPACT_TIMEOUT", "90"))

# ── t_417610e6: repair our OWN node-direct auxiliary default ────────────────
#
# Every auxiliary writer in this file is fill-empty, and that is right — an
# operator who pointed a task at their own provider must keep it. But fill-empty
# has a blind side: once the pre-fix default above stamped a node-direct URL
# onto disk, EVERY later bootstrap and every `doctor --fix` read that wrong
# value as a deliberate operator choice and refused to correct it. The poison
# could not be rewritten by the very code that wrote it. That is why the
# operator's hscc-orch config carried 9 unreachable base_urls through many
# re-enters of this function.
#
# So one narrow class is repaired rather than preserved: a base_url whose host
# is a FLEET NODE, on a fleet whose serving.json declares `uniform_pool`. That
# combination is never a deliberate choice — under a pool the gateway cannot
# route to a node at all (that is exactly the invariant
# hscc_daemon.verify.check_provider_routing asserts), so the value is
# unreachable-by-construction and only ever got there via this generator. Any
# other non-proxy value (a cloud provider, a localhost tool, a pinned-fleet
# orchestrator endpoint) is left byte-for-byte.
_POOL_REPAIR = (_SERVING_URL is not None and not _SERVING_IS_ORCH)


def _node_direct_aux_url(url):
    """True when ``url`` is a fleet-node base_url on a uniform-pool fleet.

    See ``_POOL_REPAIR``. Returns False whenever the pool invariant is not
    established (no serving.json, or a pinned fleet) — with no proof the value
    is unreachable, nothing is repaired.
    """
    if not _POOL_REPAIR or not FLEET_NODE_HOSTS or not isinstance(url, str):
        return False
    rest = url.strip()
    if "://" in rest:
        rest = rest.split("://", 1)[1]
    host = rest.split("/", 1)[0].rsplit(":", 1)[0].strip().lower()
    return host in {h.strip().lower() for h in FLEET_NODE_HOSTS}

# M5: a wedged orchestrator (200-but-hangs) should degrade to the worker LB
# instead of hanging. Seed one fallback provider = the worker proxy, using the
# worker-model alias (resolved to a concrete id at the serving layer).
FALLBACK_MODEL = os.environ.get("HSCC_FALLBACK_MODEL", WORKER_MODEL)
FALLBACK_URL = os.environ.get("HSCC_FALLBACK_URL", WORKER_PROXY_URL)
FALLBACK_KEY = os.environ.get("HSCC_FALLBACK_KEY", "sk-sparkrun")

# Bitwarden Secrets Manager integration. When HSCC_BITWARDEN_PROJECT_ID is set,
# bootstrap enables BSM so API keys live in Bitwarden instead of plaintext .env
# or config.yaml. HSCC_BITWARDEN_SERVER_URL is optional (defaults to US Cloud).
BITWARDEN_PROJECT_ID = os.environ.get("HSCC_BITWARDEN_PROJECT_ID", "")
BITWARDEN_SERVER_URL = os.environ.get("HSCC_BITWARDEN_SERVER_URL", "")

# Cross-session prompt caching. Kanban workers and cron jobs run for hours;
# a 1hr cache TTL keeps the prompt prefix cached across session restarts,
# slashing token costs for long autonomous tasks. Default 3600s (1hr).
PROMPT_CACHE_TTL_SECONDS = int(os.environ.get("HSCC_PROMPT_CACHE_TTL_SECONDS", "3600"))

# Dashboard: public_url for network access. Defaults to the gateway node
# (orchestrator) on port 3000. Env-overridable. Leave blank to skip.
DASHBOARD_PUBLIC_URL = os.environ.get(
    "HSCC_DASHBOARD_PUBLIC_URL",
    f"http://{GATEWAY_HOST}:3000")

# Approvals in single-query mode. Hermes defaults approvals.single_query_mode
# to ``deny`` (tools/approval.py:3552), so EVERY dispatched kanban worker —
# which runs ``hermes -c ... -p <profile>`` in single-query (-q) mode — has
# execute_code denied, and by definition NO human can approve in single-query
# mode. Hermes' own error text points at the remedy: "set
# approvals.single_query_mode: approve in config.yaml". A fresh HSCC install
# MUST get ``approve`` or every worker is born unable to run code. Only these
# values are valid; an operator-set value outside the set (e.g. a deliberate
# ``deny``) is preserved, never overwritten.
#
# That allowance is fleet-wide and branch-blind, so it is narrowed at the git
# layer: ``.githooks/pre-push`` -> ``scripts/worker_push_guard.py`` (MQ3) refuses
# a worker's non-fast-forward push unless the target is its own card branch.
# Do not "fix" a force-push failure by widening this mode or removing the hook.
SINGLE_QUERY_MODES = {"approve", "deny"}
SINGLE_QUERY_MODE = os.environ.get("HSCC_SINGLE_QUERY_MODE", "approve")

# Worktree placement for build/compiler-root repos (hermes patch 0012). The
# kanban dispatcher hardcodes <repo>/.worktrees/<task-id>, which lands INSIDE a
# project whose root is itself a compiler root (Microsoft AL, and Flutter for
# analyze/build). A compiler walks the whole tree, so half-finished branch code
# in those dirs gets compiled as part of the real app — .gitignore does NOT help
# (ignoring a path does not stop a compiler walking the filesystem). Repos listed
# here keep their kanban worktrees OUT of the tree under
# OUT_OF_TREE_WORKTREE_ROOT/<repo-name>/<task-id>. Env-overridable for a different
# topology.
OUT_OF_TREE_WORKTREE_ROOT = os.environ.get(
    "HSCC_OUT_OF_TREE_WORKTREE_ROOT", "~/dev/.worktrees")
# There is deliberately NO default repo list: hardcoding one operator's
# compiler-root projects here would publish their names in a public repo. An
# install that needs out-of-tree worktrees sets HSCC_OUT_OF_TREE_WORKTREE_REPOS
# (comma-separated absolute paths) explicitly.
OUT_OF_TREE_WORKTREE_REPOS = [
    r.strip() for r in os.environ.get(
        "HSCC_OUT_OF_TREE_WORKTREE_REPOS", "").split(",") if r.strip()
]


def _is_int_like(v) -> bool:
    """True if ``v`` is a whole number stored as int, float (``6.0``), or a
    digit string (``"6"``).

    Used to decide whether a concurrency cap is an operator-set value worth
    preserving. Purely additive over ``isinstance(v, int)`` — everything that
    was int before still qualifies, plus whole-valued floats and digit
    strings — so a cap stored as ``"6"`` or ``6.0`` is no longer silently
    clobbered back to the default.
    """
    if isinstance(v, int):  # includes bool, matching the prior isinstance check
        return True
    if isinstance(v, float):
        try:
            return v == int(v)
        except (ValueError, OverflowError):  # nan / inf
            return False
    if isinstance(v, str):
        return v.strip().isdigit()
    return False


def _ensure_plugins_enabled(cfg, plugins):
    """Append missing plugin names to plugins.enabled. Returns names added.

    Returns [] without mutating on a bad/unexpected config shape.
    """
    plug = cfg.setdefault("plugins", {})
    if not isinstance(plug, dict):
        return []
    enabled = plug.setdefault("enabled", [])
    if not isinstance(enabled, list):
        return []
    added = [p for p in plugins if p not in enabled]
    enabled.extend(added)
    return added


def _ensure_toolsets(cfg, toolsets):
    """Append missing toolset names to the top-level toolsets. Returns added.

    ``toolsets`` in config may be a JSON-string or a YAML list (Hermes'
    _normalize_toolsets accepts both). We normalize to a list and write it back
    as a list. Returns [] without mutating on a bad shape.
    """
    import json

    raw = cfg.get("toolsets")
    if isinstance(raw, str):
        try:
            current = json.loads(raw)
        except (ValueError, TypeError):
            return []
    elif isinstance(raw, list):
        current = raw
    elif raw is None:
        current = ["hermes-cli"]  # Hermes' own default
    else:
        return []
    if not isinstance(current, list):
        return []

    added = [t for t in toolsets if t not in current]
    current.extend(added)
    cfg["toolsets"] = current  # normalize to a list regardless
    return added


# ── the main-only cluster surface (card t_e98c6ad4) ──────────────────────────
#
# SOT: docs/audits/2026-11-23-main-only-surface.md §6 + the driver ruling
# (~/fleet-check/verdict-main-only.txt). Three of its findings decide what
# bootstrap may write:
#
#   * A Hermes profile is a SEPARATE root — there is no root→profile overlay
#     (§2), so ``enable()`` wiring the root config wires nothing else.
#   * ``_migrate_to_21`` (hermes_cli/config_migrations.py:328-347) writes
#     ``plugins.enabled`` = EVERY manifest-bearing dir under
#     ``$HERMES_HOME/plugins/`` for any config that LACKS the key. The audit
#     measured the key absent in 0 of 52 profile configs while every one of
#     those homes carries 21 plugin dirs: the next migration that touches a
#     profile silently hands it the whole cluster surface. Writing an explicit
#     value is what inoculates a home (R5) — that is the landmine this section
#     defuses, and it is the one part of §6 that is NOT belt-and-braces.
#   * The tier itself is resolved, never spelled (D-A): ``hscc-roles/main_orch``
#     owns which home is ``<main>``, and every other home keeps `hscc-cluster`
#     alone so its six hooks — the worker/dispatcher lanes — stay alive (D-C).
#
# Escape hatch for an operator who wants the old flat shape back:
# ``HSCC_CLUSTER_PLUGINS_MAIN_ONLY=0`` (tiering off, nothing pruned).
CLUSTER_PLUGINS_MAIN_ONLY = os.environ.get(
    "HSCC_CLUSTER_PLUGINS_MAIN_ONLY", "1").strip().lower() not in {
        "0", "false", "no", "off"}


def _load_main_orch():
    """Reach ``hscc-roles/main_orch.py`` — the resolver D-A requires — or None.

    The same loader shape as :func:`_compaction_cap` one screen below: the
    deployed payload ships ``hscc-roles`` next to ``hscc-bootstrap``, so the
    resolver is *reached* rather than copied. ``None`` (no file, no PyYAML, any
    import failure) makes the tier fail open to the flat :data:`HSCC_PLUGINS`
    shape: bootstrap must never half-wire a fleet because a resolver is
    missing, and never widen one either — the flat shape is the pre-existing
    state, which is why the plugins carry their own registration gate
    (slice 2, ``main_orch.plugin_tools_allowed`` /
    ``main_orch.plugin_commands_allowed``).
    """
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "hscc-roles", "main_orch.py")
    try:
        spec = importlib.util.spec_from_file_location("_enable_plugins_main_orch", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 - a missing resolver is a fallback, not an error
        return None


def _plugins_tier_for_home(home_dir):
    """``(tier_label, plugin_names)`` for the Hermes home at ``home_dir``.

    ``None`` when the tier cannot be resolved (escape hatch off, or no resolver
    on the path) — callers then keep the flat :data:`HSCC_PLUGINS` shape.

    The names come from ``main_orch.plugins_for_home`` — the ONE resolver — and
    the label is derived from its answer purely for reporting.
    """
    if not CLUSTER_PLUGINS_MAIN_ONLY:
        return None
    mod = _load_main_orch()
    if mod is None:
        return None
    home = os.path.abspath(os.path.expanduser(str(home_dir)))
    try:
        names = tuple(mod.plugins_for_home(home=home))
        if names == tuple(mod.CLUSTER_PLUGINS):
            label = "root" if mod.is_root_home(home) else os.path.basename(home)
        else:
            label = os.path.basename(home)
        return label, names
    except Exception:  # noqa: BLE001 - unresolvable -> flat shape, never a guess
        return None


def _prune_cluster_plugins(cfg, want):
    """Drop HSCC's OWN cluster plugins this home must not load; return them.

    Narrow on purpose: only names in :data:`HSCC_PLUGINS` are ever removed, so
    a third-party entry an operator enabled (the media provider key
    ``video_gen/openai_compat`` that ``install_payload`` mentions, anything
    else) survives untouched, as does every other key under ``plugins:``. What
    gets removed is HSCC taking back the surface HSCC put there — and the
    ruling is explicit that only ``<main>`` may hold ``hscc-commands`` and
    ``sparkrun-hermes``. The names are reported, never quietly dropped.
    """
    plug = cfg.get("plugins")
    if not isinstance(plug, dict):
        return []
    enabled = plug.get("enabled")
    if not isinstance(enabled, list):
        return []
    drop = {p for p in HSCC_PLUGINS} - {p for p in want}
    pruned = [p for p in enabled if p in drop]
    if not pruned:
        return []
    plug["enabled"] = [p for p in enabled if p not in drop]
    return pruned


def _write_plugins_tier(cfg, home_dir, plugins=HSCC_PLUGINS):
    """Apply the §6 shape to one config dict. Returns ``(added, pruned, tier)``.

    ``plugins`` still decides which names may be ADDED (callers override it),
    but a name HSCC owns and the tier forbids is neither added nor kept.
    """
    tier = _plugins_tier_for_home(home_dir)
    want = list(plugins)
    if tier is not None:
        allow, own = set(tier[1]), set(HSCC_PLUGINS)
        want = [p for p in want if p not in own or p in allow]
    added = _ensure_plugins_enabled(cfg, want)
    pruned = _prune_cluster_plugins(cfg, tier[1] if tier is not None else HSCC_PLUGINS)
    return added, pruned, (tier[0] if tier is not None else "flat")


def ensure_plugins_tier_everywhere(home=None):
    """Write an explicit ``plugins.enabled`` into the root config AND every profile.

    The root home and ``<main>`` get :data:`HSCC_PLUGINS`; every other profile
    home gets the hooks-only tier (``hscc-cluster`` alone). Same tree walk, same
    discipline as :func:`ensure_goal_judge_everywhere`: the root is derived from
    the argument — NEVER from ambient ``HERMES_HOME``, because a dispatched
    worker carries a profile-scoped home and an env-derived sweep would rewrite
    the live tree from a test (the t_267f9d88 class); a config that does not
    exist is Hermes' to create, not ours; a file is backed up and rewritten only
    when something actually changes, so a re-run is a no-op.

    Returns ``{path: {"tier", "added", "pruned"}}`` — empty in the steady state.
    """
    root = backup_util._hermes_root(home or os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))
    import yaml                                    # file-local convention (see enable())
    results = {}
    targets = [os.path.join(root, "config.yaml")]
    profiles_dir = os.path.join(root, "profiles")
    if os.path.isdir(profiles_dir):
        for name in sorted(os.listdir(profiles_dir)):
            targets.append(os.path.join(profiles_dir, name, "config.yaml"))
    for path in targets:
        if not os.path.isfile(path):
            continue                      # Hermes owns fresh profile creation
        try:
            with open(path) as fh:
                cfg = yaml.safe_load(fh) or {}
        except Exception:
            continue                      # unreadable/corrupt: Hermes' problem, not ours
        if not isinstance(cfg, dict):
            continue
        added, pruned, tier = _write_plugins_tier(cfg, os.path.dirname(path))
        if not added and not pruned:
            continue
        backup_util.backup_file(path)
        with open(path, "w") as fh:
            yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
        results[path] = {"tier": tier, "added": added, "pruned": pruned}
    return results


def ensure_plugins_tier_for_home(home):
    """Seed/repair ONE home's ``plugins.enabled`` — the NEW-profile half of R5.

    :func:`ensure_plugins_tier_everywhere` fixes the tree that exists; this is
    for the code path that CREATES a home, because a profile scaffolded after
    the last bootstrap would otherwise sit with no ``plugins`` key and let
    ``_migrate_to_21`` fill it with every plugin dir under its own ``plugins/``.
    R5 is explicit: bootstrap "MUST write an explicit plugins.enabled into EVERY
    profile home ... and must seed NEW profiles the same way" — a sweep that
    only runs at install time does not satisfy the second half.

    Exactly one config is written (the caller's own home), so a per-project
    provisioning path can never reach into the other homes. Same resolver, same
    tier, same "backup then write only on a real change" rule as the sweep.

    Returns ``{"tier", "added", "pruned"}``, or None when there was nothing to
    write — already tiered, or Hermes has not created that config yet (it owns
    that file; the next sweep seeds it).
    """
    home = os.path.abspath(os.path.expanduser(str(home)))
    path = os.path.join(home, "config.yaml")
    if not os.path.isfile(path):
        return None
    import yaml                                    # file-local convention (see enable())
    try:
        with open(path) as fh:
            text = fh.read()
        cfg = yaml.safe_load(text) or {}
    except Exception:
        return None                    # unreadable/corrupt: Hermes' problem
    if not isinstance(cfg, dict):
        return None
    added, pruned, tier = _write_plugins_tier(cfg, home)
    if not added and not pruned:
        return None
    backup_util.backup_file(path)
    with open(path, "w") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    return {"tier": tier, "added": added, "pruned": pruned}


def ensure_plugin_enabled_for_home(home, plugin):
    """Append ONE plugin name to one home's own ``plugins.enabled``.

    The per-home half of a single-plugin install (t_2d87d94d). Hermes resolves
    ``plugins.enabled`` from the ACTIVE home's config only: a profile is its own
    home, ``load_config()`` reads ``$HERMES_HOME/config.yaml``, and the
    dispatcher points ``HERMES_HOME`` at the profile dir. So a profile's list
    neither overlays nor inherits the root home's — a plugin whose files are
    installed but whose name is absent from THIS config never loads.

    Same single-home contract and write discipline as
    :func:`ensure_plugins_tier_for_home`: exactly the caller's home, backup
    before a real change, append-only (existing entries and their order are
    preserved), and no write at all in the steady state. A missing config is
    Hermes' to create and returns None; the caller's doctor row then reports the
    profile as not enabled.

    Returns ``{"added": [plugin]}`` when the name was appended, else None.
    """
    home = os.path.abspath(os.path.expanduser(str(home)))
    path = os.path.join(home, "config.yaml")
    if not os.path.isfile(path):
        return None
    import yaml                                    # file-local convention (see enable())
    try:
        with open(path) as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        return None                    # unreadable/corrupt: Hermes' problem
    if not isinstance(cfg, dict):
        return None
    added = _ensure_plugins_enabled(cfg, [plugin])
    if not added:
        return None
    backup_util.backup_file(path)
    with open(path, "w") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    return {"added": added}


def ensure_plugins_tier_for_new_home(home):
    """Seed the tier for a home that a provisioning step has JUST created.

    Same single-home, single-resolver contract as
    :func:`ensure_plugins_tier_for_home` — and one deliberate difference, which
    is the whole reason this function exists instead of that one.

    ``hermes profile create`` writes ``.env``, ``SOUL.md`` and ``skills/`` and
    NO ``config.yaml`` (measured: ``profiles_initialization.finish_profile_layout``
    reaches ``_migrate_profile_config_if_outdated``, which returns immediately
    when there is no config to migrate). So the new-profile caller meets a home
    with no config at all, and :func:`ensure_plugins_tier_for_home` correctly
    declines — which leaves R5 unsatisfied exactly where R5 says it must not be:
    the config HERMES later creates for that home is stamped with the current
    ``_config_version``, so ``_migrate_to_21`` never runs for it again and a
    missing ``plugins`` key is never filled by anything. For a per-project
    orchestrator home that is a home whose hooks never load, and — on a legacy
    or cloned home whose version *is* old — a home ``_migrate_to_21`` fills with
    EVERY manifest-bearing dir under its own ``plugins/`` (measured: 10, in a
    live ``<name>-orch`` home).

    So here a missing config is created, holding only ``plugins.enabled``. That
    is not the installer's policy — :func:`enable` deliberately reports
    ``config_missing`` rather than inventing a ROOT config, because at install
    time a missing root config means Hermes has never run and its own first-run
    seed is the authority. It is safe here for two reasons that do not hold for
    the installer: the home is a profile this very step provisioned (so the
    write cannot reach a config an operator is editing), and the key we write is
    self-defusing under the migration path — ``_migrate_to_21`` returns as soon
    as it sees ``plugins.enabled`` (``config_migrations.py``), so hermes'
    first-run migration of the file we just made cannot re-widen it.

    Returns the same ``{"tier", "added", "pruned"}`` record (``added`` is then
    the whole tier), or None when the config already carries the tier.
    """
    home = os.path.abspath(os.path.expanduser(str(home)))
    path = os.path.join(home, "config.yaml")
    if not os.path.isdir(home):
        return None                      # the profile was never provisioned
    import yaml                                    # file-local convention (see enable())
    if os.path.isfile(path):
        return ensure_plugins_tier_for_home(home)
    cfg = {}                                       # the whole doc: only the tier
    added, pruned, tier = _write_plugins_tier(cfg, home)
    if not added and not pruned:                   # pragma: no cover - tier empty
        return None
    with open(path, "w") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    return {"tier": tier, "added": added, "pruned": pruned}


def _caps_env_override() -> dict:
    """``{cap key: int}`` for the two operator variables EXPLICITLY passed to
    this run (t_598fae61).

    Before this card the env vars only moved the DEFAULT — a value no
    existing config asked for — so an operator who passed them against a
    stricter/lower existing pair believed a move that never happened. An
    explicit directive now applies, up or down. A garbage value RAISES: a
    half-read directive is an operator statement we cannot honour, and
    silently falling back to a default is the fail-open class.
    """
    out = {}
    for key, env in (("max_in_progress", "HSCC_MAX_IN_PROGRESS"),
                     ("max_in_progress_per_profile",
                      "HSCC_MAX_IN_PROGRESS_PER_PROFILE")):
        raw = os.environ.get(env)
        if raw is None or not str(raw).strip():
            continue
        try:
            out[key] = int(str(raw).strip())
        except ValueError:
            raise ValueError(
                f"{env}={raw!r} is not an int — refusing to guess the "
                "dispatch cap this run was meant to set")
    return out


#: Twin literal of ``cluster_template.CAPS_RECORD_NAME`` (hscc-cluster) and
#: ``doctor_kanban_caps.RECORD_NAME`` — the bootstrap leg never imports the
#: cluster leg, and a shared module for one filename invites a drift nobody
#: can bisect. Written there by ``_apply_caps_declaration`` and, since
#: t_6d1a393d, HERE by ``_write_caps_record`` whenever this run carried an
#: explicit cap directive: the doctor row's own fix text says "re-run
#: bootstrap WITH HSCC_MAX_IN_PROGRESS / HSCC_MAX_IN_PROGRESS_PER_PROFILE
#: set", and a fix that leaves the record at the OLD pair keeps the row red
#: forever. That is why the record is a GOVERNED-run record, not an
#: any-write record: a fill-only run that re-stamped the record from values
#: it resolved nothing FROM would launder an unsanctioned drift back to
#: green, so without a passed directive the record is not touched at all.
CAPS_RECORD_NAME = "caps-last-set.json"


def _write_caps_record(directory, resolved):
    """Record this run's per-key resolution beside the config it resolved.

    Mirrors ``cluster_template._write_caps_record`` (same payload shape —
    ``{generated_at, resolved: {key: {value, source}}}`` — same
    same-directory tmp + fsync + ``os.replace``, same swallow-OSError with
    a loud WARN: the config write this run did is already committed and a
    bookkeeping failure must not unwind a completed directive; the visible
    cost is the doctor row reading the OLD pair until the next governed
    run). Success prints its path — a bookkeeping write nobody can see is
    how the last-set record became an unsweepable guess.
    """
    import json
    import tempfile
    from datetime import datetime
    payload = {"generated_at": datetime.now().astimezone()
                                     .isoformat(timespec="seconds"),
               "resolved": {k: resolved[k] for k in sorted(resolved)}}
    path = os.path.join(directory, CAPS_RECORD_NAME)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".caps-last-set.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print(f"[WARN] caps: last-set record NOT written at {path}: {e} — "
              "doctor cannot compare live caps against last-set values",
              file=sys.stderr)
        return
    print(f"caps: last-set record written at {path}")


def _ensure_kanban_routing(cfg, config_dir=None):
    """Route catch-all kanban work to a worker + size concurrency. Returns the
    keys changed.

    Only fills an EMPTY/absent ``default_assignee`` (so an operator who set a
    specific assignee keeps it). Concurrency caps follow the same pattern as
    ``failure_limit`` in this function: a lower operator value is deliberate
    (STRICTER — limits concurrency or escalates sooner), so we preserve it.
    Only fill when absent or invalid (not an int).

    t_598fae61 adds the two exits the preserve rule never had: an EXPLICITLY
    passed HSCC_MAX_IN_PROGRESS / HSCC_MAX_IN_PROGRESS_PER_PROFILE now
    overrides an existing value (it used to only move the fill default), and
    EVERY cap key reports its resolution with its SOURCE on stdout — kept /
    explicit env / fresh-install default — because a bootstrap run that
    silently keeps or moves a live pair is what the release check could not
    attribute after the fact.

    t_6d1a393d adds the record: when an explicit directive WAS passed and
    ``config_dir`` names where the config lives, the run's full per-key
    resolution is written to ``caps-last-set.json`` beside it — the same
    record a governed template apply writes, so the doctor row the fix text
    points at actually clears. ``config_dir=None`` (the direct-call suites)
    writes nothing to a directory nobody named.
    """
    k = cfg.setdefault("kanban", {})
    if not isinstance(k, dict):
        return []
    changed = []
    if not (k.get("default_assignee") or "").strip():
        k["default_assignee"] = DEFAULT_ASSIGNEE
        changed.append("default_assignee")
    env_over = _caps_env_override()
    resolved = {}
    for key, want in (("max_in_progress", MAX_IN_PROGRESS),
                      ("max_in_progress_per_profile", MAX_IN_PROGRESS_PER_PROFILE)):
        cur = k.get(key)
        # Mirror the failure_limit pattern: a lower operator value is
        # deliberate — STRICTER concurrency. Only fill when absent / not a
        # number. Accept int-like values (a cap stored as "6" or 6.0 is still
        # an operator-set cap) so we never clobber a deliberate low cap back to
        # the default — the exact concurrency-reversion footgun this guards.
        if key in env_over:
            val = env_over[key]
            src = "explicit env (operator directive for this run)"
        elif not _is_int_like(cur):
            val = want
            src = "fresh-install default (fleet answer)"
        else:
            val, src = cur, ("kept existing value in root config "
                             "(pass HSCC_MAX_IN_PROGRESS / "
                             "HSCC_MAX_IN_PROGRESS_PER_PROFILE to move it)")
        resolved[key] = {"value": val, "source": src}
        if cur != val:
            k[key] = val
            changed.append(key)
        print(f"kanban.{key}={val!r} — {src}")
    if env_over and config_dir is not None:
        _write_caps_record(config_dir, resolved)
    # WS4: auto_review pairing — only fill when absent (operator override kept).
    # If the key exists but is not a dict, preserve it (operator intent) and warn.
    if "auto_review" not in k:
        k["auto_review"] = {
            "review_roles": [r.strip() for r in REVIEW_ROLES if r.strip()],
            "reviewer": REVIEWER_PROFILE,
        }
        changed.append("auto_review")
    elif not isinstance(k.get("auto_review"), dict):
        _theme.make_console(file=sys.stderr).print(
            "[warn]" + _theme.escape(
                f"[WARN] HSCC could not wire kanban.auto_review: expected "
                f"dict, got {type(k.get('auto_review')).__name__}") + "[/warn]")
    # WS4: escalate after N consecutive rejects. Only FILL when absent/invalid —
    # a lower operator limit is deliberately STRICTER (escalates sooner), so it
    # must be preserved, not raised.
    cur = k.get("failure_limit")
    if not isinstance(cur, int) or cur < 1:
        k["failure_limit"] = REJECT_ESCALATE_LIMIT
        changed.append("failure_limit")
    return changed


def _ensure_worktree_placement(cfg):
    """Register compiler-root repos so their kanban worktrees stay OUT of the tree.

    The kanban dispatcher hardcodes ``<repo>/.worktrees/<task-id>``. For a repo
    whose project root is itself a build/compiler root that path sits inside the
    compiler's walk, and half-finished branch code gets compiled as part of the
    real app (Microsoft AL has no exclude key; ``.gitignore`` does not stop a
    compiler walking the filesystem). Listing such repos here makes the patched
    dispatcher place their worktrees under ``<out_of_tree_root>/<repo-name>/<id>``
    instead. Only FILLS the keys when ABSENT — an operator who set their own list
    or root keeps it. Returns keys changed.
    """
    k = cfg.setdefault("kanban", {})
    if not isinstance(k, dict):
        return []
    wt = k.setdefault("worktree", {})
    if not isinstance(wt, dict):
        return []
    changed = []
    if not (wt.get("out_of_tree_root") or "").strip():
        wt["out_of_tree_root"] = OUT_OF_TREE_WORKTREE_ROOT
        changed.append("worktree.out_of_tree_root")
    if "out_of_tree_repos" not in wt:
        wt["out_of_tree_repos"] = list(OUT_OF_TREE_WORKTREE_REPOS)
        changed.append("worktree.out_of_tree_repos")
    return changed


def _ensure_delegation(cfg):
    """Point orchestrator subagents at the worker proxy. Returns keys changed.

    Only fills EMPTY fields, so an operator-chosen delegation endpoint is kept.
    """
    d = cfg.setdefault("delegation", {})
    if not isinstance(d, dict):
        return []
    changed = []
    for key, want in (("base_url", WORKER_PROXY_URL), ("model", WORKER_MODEL),
                      ("provider", "custom"), ("api_key", WORKER_PROXY_KEY)):
        if not (d.get(key) or "").strip():
            d[key] = want
            changed.append(key)
    # Subagent parallelism (`delegation.max_concurrent_children`). Mirror the
    # kanban-concurrency pattern (_ensure_kanban_routing): a LOWER operator value
    # is deliberate — it throttles fan-out to protect the fleet under load — so
    # we preserve it and NEVER raise it back toward the default. Only fill when
    # the key is absent or not an int-like value. This is a safety cap; silently
    # replacing the operator's 1 with the default is exactly the reversion a
    # bootstrap must not do.
    cur = d.get("max_concurrent_children")
    if not _is_int_like(cur):
        d["max_concurrent_children"] = MAX_CONCURRENT_CHILDREN
        changed.append("max_concurrent_children")
    return changed


def _compaction_cap():
    """(cap, legacy_caps) from hscc-roles — the single source of truth.

    Imported rather than duplicated: the literal lives in
    ``hscc-roles/generator.py`` and a second copy here would drift the moment
    one side is raised. Falls back to the shipped values only when hscc-roles
    is not importable (bootstrap can run before every plugin is on the path).
    """
    try:
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "_hscc_roles_generator",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "hscc-roles", "generator.py"))
        if _spec and _spec.loader:
            _gen = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_gen)
            return (int(_gen.SESSION_COMPACTION_THRESHOLD_TOKENS),
                    tuple(_gen._LEGACY_COMPACTION_CAPS))
    except Exception:  # noqa: BLE001 - bootstrap must never die on this
        pass
    return int(os.environ.get("HSCC_COMPACT_THRESHOLD_TOKENS", "200000")), (100000,)


def _ensure_compaction(cfg):
    """Set context-compaction to compact rarely + summarize off the main model.

    Raises compression.threshold toward the default (never lowers). Points
    auxiliary.compression at HSCC_COMPACT_URL if provided (else leaves it to
    Hermes' default). Only fills empty aux fields — operator choices survive.
    """
    changed = []
    comp = cfg.setdefault("compression", {})
    if isinstance(comp, dict):
        cur = comp.get("threshold")
        if not isinstance(cur, (int, float)) or cur < COMPACT_THRESHOLD:
            comp["threshold"] = COMPACT_THRESHOLD
            changed.append("threshold")
        # threshold_tokens is an absolute cap and compaction fires at the LOWER
        # of it and the ratio, so a stale low cap silently overrides the ratio.
        # The generator emits this into every profile it writes; bootstrap has
        # to carry the same rule or the flat config (which the generator never
        # touches) keeps the old value and still governs.
        cap, legacy = _compaction_cap()
        cur_tok = comp.get("threshold_tokens")
        # A value the operator deliberately set is preserved. The only values
        # we RAISE to the cap are the known-stale legacy caps emitted by older
        # generators (which fire compaction far too aggressively) — and a
        # missing/non-numeric value. A HIGH threshold_tokens is an operator
        # "compact even more rarely" choice and must be preserved, not lowered
        # back to the cap (raising a low stale cap is the goal; lowering a
        # deliberate high one would revert the operator's choice).
        operator_set = (isinstance(cur_tok, (int, float))
                        and not isinstance(cur_tok, bool)
                        and cur_tok not in legacy)
        if not operator_set and cur_tok != cap:
            comp["threshold_tokens"] = cap
            changed.append("threshold_tokens")
    # Only wire the aux endpoint if an operator gave one (no safe generic default
    # for the summarization host — it's cluster-specific).
    if COMPACT_URL:
        aux = cfg.setdefault("auxiliary", {}).setdefault("compression", {})
        if isinstance(aux, dict):
            # t_417610e6: a node-direct base_url on a uniform-pool fleet is
            # this generator's own old default, not an operator choice —
            # re-aim it (and its model) instead of preserving it. See
            # _node_direct_aux_url.
            stale = _node_direct_aux_url(aux.get("base_url"))
            # Same provider guard as _ensure_text_auxiliaries: a deliberate
            # non-custom provider is an operator statement even when the URL
            # looks like ours.
            if stale and (aux.get("provider") or "").strip() not in ("", "auto", "custom"):
                stale = False
            for key, want in (("base_url", COMPACT_URL), ("model", COMPACT_MODEL),
                              ("provider", "custom"), ("api_key", COMPACT_KEY)):
                if not want:
                    continue
                if stale and key in ("base_url", "model"):
                    if aux.get(key) != want:
                        aux[key] = want
                        changed.append(f"aux.{key}")
                    continue
                if not (aux.get(key) or "").strip():
                    aux[key] = want
                    changed.append(f"aux.{key}")
            # Only fill timeout when absent or non-int — a higher operator value
            # is deliberate and preserved (no lowering above COMPACT_TIMEOUT).
            if not isinstance(aux.get("timeout"), int):
                aux["timeout"] = COMPACT_TIMEOUT
                changed.append("aux.timeout")
    return changed


# Text-only auxiliary LLM tasks that run in the orchestration path. Left at the
# Hermes default (provider: auto), each falls through the auxiliary-client chain
# to a cloud provider (OpenAI/OpenRouter); under multiplexing that credential
# read runs with no active secret scope and THROWS, silently breaking the task
# (e.g. kanban_decomposer could not decompose any card). Route them to the local
# orchestrator model like compaction. vision + web_extract are intentionally
# excluded — they need capability-specific providers, not a text model.
_LOCAL_TEXT_AUX_TASKS = (
    "kanban_decomposer", "triage_specifier", "profile_describer",
    "curator", "title_generation", "skills_hub", "approval", "mcp",
)


def _ensure_text_auxiliaries(cfg):
    """Point the text orchestration auxiliaries at the local orchestrator model.

    Mirrors _ensure_compaction: only fills EMPTY fields (operator choices and any
    pre-set provider survive) and only when a local endpoint is available.
    Prevents the multiplexing secret-scope throw from an auto→cloud fall-through.

    One exception to fill-empty: a base_url naming a fleet NODE on a
    uniform-pool fleet is repaired (see ``_node_direct_aux_url``) — that value
    is this module's own pre-fix default and is unreachable by construction, not
    an operator choice.
    """
    changed = []
    if not COMPACT_URL:
        return changed
    aux_root = cfg.setdefault("auxiliary", {})
    if not isinstance(aux_root, dict):
        return changed
    for task in _LOCAL_TEXT_AUX_TASKS:
        aux = aux_root.setdefault(task, {})
        if not isinstance(aux, dict):
            continue
        # t_417610e6: a node-direct base_url on a uniform-pool fleet is this
        # generator's own pre-fix default (the value that broke all 8 text
        # auxiliaries for the orchestrator profile), not an operator choice —
        # claim it even though provider/base_url are non-empty. See
        # _node_direct_aux_url.
        stale = _node_direct_aux_url(aux.get("base_url"))
        # A deliberate NON-custom provider (openrouter, openai, ...) is an
        # operator statement even when the base_url looks like ours — only the
        # auto/empty/custom shapes can be our own output.
        prov = (aux.get("provider") or "").strip()
        if stale and prov not in ("", "auto", "custom"):
            stale = False
        # Only claim a task still at the default auto/empty provider — never
        # override an operator who deliberately set a provider for it.
        if prov not in ("", "auto") and not stale:
            continue
        # provider must become 'custom': 'auto' is the very value that triggers
        # the cloud fall-through, so it is replaced (not fill-empty-preserved).
        if prov != "custom":
            aux["provider"] = "custom"
            changed.append(f"aux.{task}.provider")
        for key, want in (("base_url", COMPACT_URL),
                          ("model", COMPACT_MODEL), ("api_key", COMPACT_KEY)):
            if not want:
                continue
            if stale and key in ("base_url", "model"):
                if aux.get(key) != want:
                    aux[key] = want
                    changed.append(f"aux.{task}.{key}")
                continue
            if not (aux.get(key) or "").strip():
                aux[key] = want
                changed.append(f"aux.{task}.{key}")
    return changed


# ── goal_judge auxiliary (t_proxy_outage_20261011) ──────────────────────────
#
# Hermes' goal-loop judge (cron/gateways judge a worker's turn against the
# card before allowing it to stop) reads auxiliary.goal_judge. Bootstrap never
# wrote it: every profile without it fell through to provider:auto → a cloud
# credential read with no active secret scope → the judge call threw → goals
# silently degraded (the 2026-10-11 audit found root config.yaml carrying it
# and NOT ONE role profile). Route it at the local worker proxy exactly like
# the delegation/compression aux entries above, with a generous timeout: a
# goal judge runs a full reasoning turn.

GOAL_JUDGE = {
    "provider": "custom",
    "model": WORKER_MODEL,
    "base_url": WORKER_PROXY_URL,
    "api_key": WORKER_PROXY_KEY,
    "timeout": 600,
}


def _ensure_goal_judge(cfg):
    """Point auxiliary.goal_judge at the local worker proxy. Returns keys changed.

    NEVER overwrites an existing goal_judge that already names a model — an
    operator (or another project's bootstrap) that configured one wins. A
    present-but-empty block (``goal_judge:`` with no model, or all-empty
    fields) is treated as missing and filled, matching _ensure_delegation's
    fill-empty philosophy.
    """
    aux_root = cfg.setdefault("auxiliary", {})
    if not isinstance(aux_root, dict):
        return []
    gj = aux_root.get("goal_judge")
    if isinstance(gj, dict) and (gj.get("model") or "").strip():
        return []           # deliberately configured — hands off
    changed = []
    gj = aux_root.setdefault("goal_judge", {})
    if not isinstance(gj, dict):
        # A scalar there is an operator statement we cannot honour — leave it.
        return changed
    for key, want in GOAL_JUDGE.items():
        if not (str(gj.get(key) or "")).strip():
            gj[key] = want
            changed.append(f"aux.goal_judge.{key}")
    return changed


def ensure_goal_judge_everywhere(home=None):
    """Apply _ensure_goal_judge to the root config AND every profile config.

    enable() only wires the config.yaml it is pointed at; role profiles live at
    <root>/profiles/<name>/config.yaml and Hermes loads each as its own root,
    so a profile never wired by bootstrap keeps provider:auto and its goal
    judge throws. Runs at the ROOT home (profiles-grandparent rule, same as
    doctor/backup_util sweep) so a dispatched worker's profile-scoped
    HERMES_HOME still reaches every config in the tree. Never creates a config
    that does not exist (Hermes owns fresh profile creation), never touches a
    file without a goal_judge change, and backs up atomically like enable()
    itself. Returns {config_path: [changed keys]} — empty when nothing needed
    fixing (the steady state, and the safe repeat-run answer).
    """
    root = backup_util._hermes_root(home or os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))
    import yaml                                    # file-local convention (see enable())
    results = {}
    targets = [os.path.join(root, "config.yaml")]
    profiles_dir = os.path.join(root, "profiles")
    if os.path.isdir(profiles_dir):
        for name in sorted(os.listdir(profiles_dir)):
            targets.append(os.path.join(profiles_dir, name, "config.yaml"))
    for path in targets:
        if not os.path.isfile(path):
            continue
        try:
            with open(path) as fh:
                cfg = yaml.safe_load(fh) or {}
        except Exception:
            continue                      # unreadable/corrupt: Hermes' problem, not ours
        if not isinstance(cfg, dict):
            continue
        changed = _ensure_goal_judge(cfg)
        if not changed:
            continue
        backup_util.backup_file(path)
        with open(path, "w") as fh:
            yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
        results[path] = changed
    return results


# ── memori provider wiring (card t_a13e4f18) ────────────────────────────────
# The fleet's long-term memory is memori_byodb: a local-SQLite (BYODB)
# provider — no API keys, no cloud, per-root capture. A config with no
# ``memory`` section runs Hermes' built-in provider instead, so every root
# AND every profile (profiles are separate roots — same rule as the
# goal_judge sweep above) must name it explicitly.
#
# Fill-empty, never clobber: an explicit ``provider:`` that names something
# else is an operator statement — warn (profile + current value) and leave
# it alone, exactly like _ensure_goal_judge's "deliberately configured —
# hands off". A present-but-None/empty provider is NOT a statement; it is a
# hole (matches _ensure_delegation's fill-empty philosophy) and gets filled.
#
# Round-trip discipline: the file is rewritten ONLY when a status says a key
# actually changes, and the write re-emits through the library that read it —
# ruamel (round-trip: comments, key order, per-node styles survive) when
# importable, else this file's house PyYAML shape. A config that does not
# exist stays Hermes' to create; an unreadable one stays Hermes' problem.
MEMORY_PROVIDER = "memori_byodb"


def _ensure_memory_provider(cfg):
    """Ensure ``memory.memory_enabled`` + ``memory.provider`` on ONE config.

    Returns ``(status, notes)`` where status is one of the four reported
    states — ``created-section`` (no ``memory:`` block existed), ``wired``
    (keys filled into an existing block), ``already-wired`` (nothing to do),
    ``foreign-provider-warned`` (explicit other provider — hands off) — and
    notes carries the changed key paths (or, for foreign, the current value
    so the caller can name it in the warning).
    """
    mem = cfg.get("memory")
    if mem is None:
        cfg["memory"] = {"memory_enabled": True, "provider": MEMORY_PROVIDER}
        return "created-section", ["memory.memory_enabled", "memory.provider"]
    if not isinstance(mem, dict):
        # A scalar/list under ``memory:`` is an operator statement we cannot
        # honour and cannot edit safely — warn, hands off.
        return "foreign-provider-warned", [f"memory section is {type(mem).__name__}, not a mapping"]
    prov = mem.get("provider")
    have = str(prov).strip() if prov is not None and str(prov).strip() else ""
    if have and have != MEMORY_PROVIDER:
        return "foreign-provider-warned", [have]
    changed = []
    if mem.get("memory_enabled") is not True:
        mem["memory_enabled"] = True
        changed.append("memory.memory_enabled")
    if not have:  # absent, None, or blank — a hole, not a statement
        mem["provider"] = MEMORY_PROVIDER
        changed.append("memory.provider")
    return ("wired" if changed else "already-wired"), changed


def _load_config_preserving(path):
    """Load one config for the memory ensure. Returns ``(data, write)``, or
    ``(None, None)`` when the file is not parseable at all.

    ``write(path, data)`` re-emits the data with the library that read it: a
    ruamel round-trip keeps comments, key order, and per-node styles intact
    (the card's round-trip discipline); a PyYAML-loaded file goes back out in
    this file's house shape (``safe_dump(sort_keys=False)`` — the same call
    ``enable()`` itself uses). ruamel load failures fall through to PyYAML so
    a file ruamel dislikes is still judged by the parser the rest of the step
    uses, not skipped.
    """
    try:
        from ruamel.yaml import YAML
    except ImportError:
        YAML = None
    if YAML is not None:
        try:
            with open(path) as fh:
                data = YAML().load(fh)
        except Exception:  # noqa: BLE001 - retry below under the house parser
            data = None
        if data is not None:
            def _write_rt(p, d):
                with open(p, "w") as fh2:
                    YAML().dump(d, fh2)
            return data, _write_rt

    import yaml
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
    except Exception:
        return None, None
    if data is None:
        data = {}

    def _write_house(p, d):
        with open(p, "w") as fh2:
            yaml.safe_dump(d, fh2, sort_keys=False, default_flow_style=False)
    return data, _write_house


def ensure_memory_provider_everywhere(home=None, dry_run=False):
    """Wire ``memory.provider=memori_byodb`` across the ROOT config AND every profile.

    Same tree walk, same discipline as :func:`ensure_goal_judge_everywhere`:
    the root is derived from the argument — NEVER from ambient
    ``HERMES_HOME``, because a dispatched worker carries a profile-scoped
    home and an env-derived sweep would rewrite the live tree from a test
    (the t_267f9d88 class); a config that does not exist is Hermes' to
    create, not ours; a file is backed up and rewritten only when a status
    says something changes, so a re-run is a no-op that reports
    ``already-wired`` everywhere.

    Reports ONE entry per config examined — ``{config_path: status}`` — that
    is the card's one-line-per-profile report; ``main()`` folds it into a
    count line for the captured (bootstrap) path. A foreign provider warns
    to stderr naming the profile and its current value, and is never
    rewritten. ``dry_run`` writes nothing and prints one ``[dry-run]`` plan
    line per config.
    """
    root = backup_util._hermes_root(home or os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))
    targets = [os.path.join(root, "config.yaml")]
    profiles_dir = os.path.join(root, "profiles")
    if os.path.isdir(profiles_dir):
        for name in sorted(os.listdir(profiles_dir)):
            targets.append(os.path.join(profiles_dir, name, "config.yaml"))
    report = {}
    for path in targets:
        if not os.path.isfile(path):
            continue                      # Hermes owns config creation
        home_dir = os.path.dirname(os.path.abspath(path))
        label = "root" if home_dir == root else os.path.basename(home_dir)
        cfg, write = _load_config_preserving(path)
        if cfg is None or write is None:
            continue                      # unreadable/corrupt: Hermes' problem, not ours
        if not isinstance(cfg, dict):
            continue
        status, notes = _ensure_memory_provider(cfg)
        report[path] = status
        if status == "foreign-provider-warned":
            print(f"[WARN] {label}: memory provider is {notes[0]!r}, not "
                  f"'{MEMORY_PROVIDER}' — left as the operator set it",
                  file=sys.stderr)
            continue
        if dry_run:
            if status in ("created-section", "wired"):
                print(f"[dry-run] {label}: would set {', '.join(notes)} "
                      f"-> {MEMORY_PROVIDER} ({path})")
            else:
                print(f"[dry-run] {label}: {status}")
            continue
        if status in ("created-section", "wired"):
            backup_util.backup_file(path)
            write(path, cfg)
    return report


# ── 1.0.2 tuning assert (card t_499a6f0c) ──────────────────────────────────
# The reviewer's 2026-12-11 cutover tuning, applied by hand to the root config
# and all 59 profiles during the Hermes 1.0.2 cutover and verified on-disk
# this card (root + devops + orchestrator read back 7/7 shared keys, root 8/8).
# Bootstrap must KEEP asserting them — a config written after the cutover
# (a fresh profile, a ``--clone-from`` seed, a repaired config) otherwise comes
# up untuned; in particular profiles do NOT inherit root's
# ``delegation.max_iterations``, so every profile config needs its own 50.
#
# Fill-missing, never clobber — the house rule (see _ensure_goal_judge /
# _ensure_memory_provider): an explicit value, however strict, is an operator
# statement and stays byte-identical; only a MISSING key or an explicit
# ``null`` is a hole and gets the fleet value. A non-mapping section
# (``compression: on``) is an operator statement we cannot edit safely —
# skipped, named on stderr, file untouched.
#
# The 8 MiB kanban value is ROOT-ONLY (measured: profiles have no ``kanban.
# worker_log_rotate_bytes``; the rotate knob belongs to the dispatcher that
# lives at the root, not to a profile).
TUNING_1_0_2 = (
    # (dotted key, fleet value, scope)
    ("compression.idle_compact_after_seconds", 3600, "everywhere"),
    ("compression.prepare_ahead", True, "everywhere"),
    ("compression.max_attempts", 6, "everywhere"),
    ("compression.proactive_prune_tokens", 64000, "everywhere"),
    ("delegation.auto_resume", True, "everywhere"),
    ("delegation.max_iterations", 50, "everywhere"),
    ("skills.index_desc_limit", 200, "everywhere"),
    ("kanban.worker_log_rotate_bytes", 8 * 1024 * 1024, "root"),
)


def _tuning_match(want, got):
    """True iff ``got`` IS the fleet value — bool-safe (True != 1) and
    type-strict, so a float ``50.0`` where an int 50 is the fleet value is a
    different operator statement, not a match."""
    if isinstance(want, bool) or isinstance(got, bool):
        return got is want
    return type(got) is type(want) and got == want


def _ensure_tuning(cfg, is_root):
    """Assert the 1.0.2 tuning on ONE config dict (in place).

    Returns ``(changed, asserted, skipped)`` key-path lists: filled holes,
    keys already carrying the fleet value, and explicit operator values left
    byte-identical (the card's changed / asserted / skipped-stricter report).
    Skipped entries carry the current value inline (``key=<value>``) so a
    caller can name it; a non-mapping section is reported the same way.
    """
    changed, asserted, skipped = [], [], []
    for dotted, want, scope in TUNING_1_0_2:
        if scope == "root" and not is_root:
            continue
        section, key = dotted.split(".", 1)
        sec = cfg.get(section)
        if sec is None:
            cfg[section] = {}
            sec = cfg[section]
        if not isinstance(sec, dict):
            skipped.append(f"{dotted}={sec!r} (section is {type(sec).__name__}, "
                           "not a mapping)")
            continue
        if key not in sec:
            sec[key] = want
            changed.append(dotted)
        elif sec[key] is None:                # explicit null — a hole, not a statement
            sec[key] = want
            changed.append(dotted)
        elif _tuning_match(want, sec[key]):
            asserted.append(dotted)
        else:
            skipped.append(f"{dotted}={sec[key]!r}")
    return changed, asserted, skipped


def ensure_tuning_everywhere(home=None, dry_run=False):
    """Assert the 1.0.2 tuning on the ROOT config AND every profile config.

    Same tree walk and discipline as :func:`ensure_memory_provider_everywhere`
    — and for the same t_267f9d88-class reason the root is derived from the
    ARGUMENT, never ambient ``HERMES_HOME``: a dispatched worker carries a
    profile-scoped home and an env-derived sweep would rewrite the live tree
    from a test. A config that does not exist is Hermes' to create; a file is
    backed up and rewritten ONLY when a key actually changes, so the steady
    state and every re-run writes nothing.

    Reports ``{config_path: {"changed": [...], "asserted": [...],
    "skipped": [...]}}`` — the card's per-profile changed/asserted/
    skipped-stricter detail; ``main()`` folds it to one count line. Skipped
    entries also warn to stderr naming the label, key and current value (the
    folded stdout count keeps the signal through bootstrap.sh's capture).
    ``dry_run`` writes nothing and prints one ``[dry-run]`` plan line per
    config.
    """
    root = backup_util._hermes_root(home or os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))
    targets = [os.path.join(root, "config.yaml")]
    profiles_dir = os.path.join(root, "profiles")
    if os.path.isdir(profiles_dir):
        for name in sorted(os.listdir(profiles_dir)):
            targets.append(os.path.join(profiles_dir, name, "config.yaml"))
    report = {}
    for path in targets:
        if not os.path.isfile(path):
            continue                      # Hermes owns config creation
        home_dir = os.path.dirname(os.path.abspath(path))
        label = "root" if home_dir == root else os.path.basename(home_dir)
        cfg, write = _load_config_preserving(path)
        if cfg is None or write is None:
            continue                      # unreadable/corrupt: Hermes' problem, not ours
        if not isinstance(cfg, dict):
            continue
        is_root = home_dir == root
        changed, asserted, skipped = _ensure_tuning(cfg, is_root)
        report[path] = {"changed": changed, "asserted": asserted,
                        "skipped": skipped}
        for note in skipped:
            print(f"[WARN] {label}: {note} — left as the operator set it",
                  file=sys.stderr)
        if dry_run:
            if changed:
                print(f"[dry-run] {label}: would assert "
                      f"{', '.join(changed)} ({path})")
            elif not skipped:
                print(f"[dry-run] {label}: already asserted "
                      f"({len(asserted)} key(s))")
            continue                      # skipped-only: the WARN line above IS the line
        if changed:
            backup_util.backup_file(path)
            write(path, cfg)
    return report


# ── kanban cap propagation (card t_100699c2) ────────────────────────────────
# The 2026-12-25 incident: a manual ``hermes kanban dispatch`` run from a
# profile path spawned 19 workers against the fleet's slots. Hermes resolves
# ``kanban.max_in_progress`` / ``max_in_progress_per_profile`` from the config
# of the home the dispatch RUNS UNDER — and only the ROOT config carried
# them: ``enable()`` wires the kanban section into exactly the one config it
# is handed, and the tree sweeps here (memory provider, 1.0.2 tuning, goal
# judge) never touched the kanban section. A dispatch from any profile was
# therefore UNCAPPPED by config — every entry point (CLI, dashboard,
# standalone loop, gateway tick) honestly resolved "no cap" from the profile
# file it could see.
#
# Profiles get DIFFERENT semantics than the tuning sweep above, on purpose:
# a per-profile cap that disagrees with root is not an operator statement to
# preserve, it is a silent widening (or narrowing) of the fleet-wide gate —
# the same boot-snapshot-vs-live-config disagreement class carrier patch 0009
# fixed for the gateway, arriving through config instead of code. So root is
# the SOT and its value OVERWRITES profile drift. Root itself is never
# rewritten here: the fill-when-absent / stricter-wins law for the root
# kanban section stays with ``_ensure_kanban_routing``, the single writer.
KANBAN_CAP_KEYS = ("max_in_progress", "max_in_progress_per_profile")


def _root_kanban_caps(root_cfg) -> dict:
    """``{cap key: int}`` the ROOT config declares — int-like values only.

    Acceptance mirrors :func:`_is_int_like` (``"8"`` and ``8.0`` are
    statements); the value is COERCED to a plain int so profiles always
    receive the canonical form — hermes' own ``_positive_int`` accepts the
    loose shapes, but a doctor diff and every equality assert do not.
    Absent, non-positive, bool, or unparseable is "root declares no intent"
    for that key: nothing propagates, and filling the root's own defaults is
    ``_ensure_kanban_routing``'s job, not this sweep's.
    """
    k = root_cfg.get("kanban") if isinstance(root_cfg, dict) else None
    out = {}
    if not isinstance(k, dict):
        return out
    for key in KANBAN_CAP_KEYS:
        v = k.get(key)
        if isinstance(v, bool) or not _is_int_like(v):
            continue
        try:
            iv = int(float(v))
        except (TypeError, ValueError):        # digit-strings only get here; belt
            continue
        if iv >= 1:
            out[key] = iv
    return out


def _ensure_kanban_caps_profile(cfg, want: dict):
    """Assert ``want`` (root's caps) on ONE profile config, in place.

    Returns ``(changed, asserted, skipped)`` — changed entries carry
    ``key=<old>-><new>`` so a drifted profile is named with BOTH sides of the
    overwrite; a missing kanban section is a hole, so it is created; a
    non-mapping kanban section is an operator statement we cannot edit
    safely — skipped, named, file untouched.
    """
    changed, asserted, skipped = [], [], []
    if "kanban" not in cfg:
        cfg["kanban"] = {}
    sec = cfg["kanban"]
    if not isinstance(sec, dict):
        return [], [], [f"kanban={sec!r} (section is {type(sec).__name__}, "
                        "not a mapping)"]
    for key, wv in want.items():
        cur = sec.get(key)
        if cur is None:                        # absent or explicit null: a hole
            sec[key] = wv
            changed.append(f"kanban.{key}={'-' if cur is None else 'null'}->{wv}")
        elif type(cur) is int and cur == wv:   # type-strict: "8" is drift to fix
            asserted.append(f"kanban.{key}")
        else:
            sec[key] = wv
            changed.append(f"kanban.{key}={cur!r}->{wv}")
    return changed, asserted, skipped


def ensure_kanban_caps_everywhere(home=None, dry_run=False):
    """Propagate the root config's kanban caps into EVERY profile config.

    Tree walk and discipline per the family above: the root is resolved from
    the ARGUMENT, never ambient ``HERMES_HOME`` (t_267f9d88); a config that
    does not exist is Hermes' to create; a file is backed up and rewritten
    ONLY when a key actually changes, so the steady state writes nothing.
    Profiles are enumerated through ``skill_guard.discover_profiles`` —
    ``profiles/.deleted`` is a recycle dir and a config under it must stay
    byte-identical (skill hscc-doctor-row: a finding there can never be
    fixed).

    Reports ``{config_path: {"changed": [...], "asserted": [...],
    "skipped": [...]}}`` for the profiles EXAMINED (root is the source,
    never rewritten, so it is not a row). Overwritten drift also warns to
    stderr naming profile + key + both values: silent widening was the
    incident. ``dry_run`` writes nothing and prints one plan line each.
    """
    from skill_guard import discover_profiles

    root = backup_util._hermes_root(home or os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))
    root_cfg, _ = _load_config_preserving(os.path.join(root, "config.yaml")) \
        if os.path.isfile(os.path.join(root, "config.yaml")) else (None, None)
    want = _root_kanban_caps(root_cfg)
    report = {}
    if not want:
        print("[WARN] kanban caps: the root config declares no positive "
              "kanban.max_in_progress / max_in_progress_per_profile — nothing "
              f"to propagate (checked {os.path.join(root, 'config.yaml')})",
              file=sys.stderr)
        return report
    for _name, pdir in discover_profiles(root):
        path = os.path.join(str(pdir), "config.yaml")
        if not os.path.isfile(path):
            continue                           # Hermes owns config creation
        cfg, write = _load_config_preserving(path)
        if cfg is None or write is None or not isinstance(cfg, dict):
            continue                           # unreadable/corrupt: not ours
        changed, asserted, skipped = _ensure_kanban_caps_profile(cfg, want)
        report[path] = {"changed": changed, "asserted": asserted,
                        "skipped": skipped}
        label = os.path.basename(str(pdir))
        for note in skipped:
            print(f"[WARN] {label}: {note} — left as the operator set it",
                  file=sys.stderr)
        for note in changed:
            if dry_run:
                print(f"[dry-run] {label}: would set {note} ({path})")
            else:
                print(f"[WARN] {label}: {note} — root config is the source for "
                      "dispatch caps", file=sys.stderr)
        if dry_run or not changed:
            continue
        backup_util.backup_file(path)
        write(path, cfg)
    return report


def _ensure_fallback(cfg):
    """Seed a fallback provider = the worker LB (M5), so a wedged orchestrator
    degrades to the worker tier instead of hanging. Only fills an EMPTY
    fallback_providers — an operator-defined chain is preserved.
    """
    cur = cfg.get("fallback_providers")
    if cur is not None and not isinstance(cur, list):
        # Key present but wrong shape — preserve operator value and warn.
        _theme.make_console(file=sys.stderr).print(
            "[warn]" + _theme.escape(
                f"[WARN] HSCC could not wire fallback_providers: expected "
                f"list, got {type(cur).__name__}") + "[/warn]")
        return []
    if isinstance(cur, list) and cur:
        return []          # operator already has a chain — keep it
    cfg["fallback_providers"] = [{
        "provider": "custom",
        "model": FALLBACK_MODEL,
        "base_url": FALLBACK_URL,
        "api_key": FALLBACK_KEY,
    }]
    return ["fallback_providers"]


def _parse_cache_ttl_seconds(ttl_str: str | None) -> int:
    """Parse a cache TTL string (e.g. '5m', '1hr', '3600') into seconds.

    Supports: plain integers (seconds), 'm' suffix (minutes), 'hr'/'h' suffix
    (hours), 'd' suffix (days). Returns 0 on parse failure.
    """
    if not ttl_str or not isinstance(ttl_str, str):
        return 0
    ttl_str = ttl_str.strip().lower()
    if ttl_str.endswith("d"):
        try:
            return int(ttl_str[:-1]) * 86400
        except ValueError:
            return 0
    if ttl_str.endswith(("hr", "h")):
        try:
            return int(ttl_str[:-2 if ttl_str.endswith("hr") else -1]) * 3600
        except ValueError:
            return 0
    if ttl_str.endswith("m"):
        try:
            return int(ttl_str[:-1]) * 60
        except ValueError:
            return 0
    try:
        return int(ttl_str)
    except ValueError:
        return 0


def _ensure_bitwarden(cfg):
    """Enable Bitwarden Secrets Manager when HSCC_BITWARDEN_PROJECT_ID is set.

    Writes ``bitwarden.enabled: true`` + ``project_id``. Optionally sets
    ``server_url`` for EU Cloud or self-hosted instances. Leaves
    ``access_token_env`` and other defaults alone (Hermes handles them).

    Only activates when BITWARDEN_PROJECT_ID is non-empty. Returns keys changed.
    """
    if not BITWARDEN_PROJECT_ID:
        return []

    bw = cfg.setdefault("bitwarden", {})
    if not isinstance(bw, dict):
        return []

    changed = []
    # Enable BSM + set the project ID (the minimum required config).
    # Only set enabled=true when the key is ABSENT — an explicit false is an
    # operator deliberate disable, never overridden.
    if "enabled" not in bw:
        bw["enabled"] = True
        changed.append("enabled")
    if bw.get("project_id", "") != BITWARDEN_PROJECT_ID:
        bw["project_id"] = BITWARDEN_PROJECT_ID
        changed.append("project_id")
    # Optional: set server URL for non-default regions.
    if BITWARDEN_SERVER_URL:
        cur_url = (bw.get("server_url") or "").strip()
        if cur_url != BITWARDEN_SERVER_URL:
            bw["server_url"] = BITWARDEN_SERVER_URL
            changed.append("server_url")
    return changed


def _ensure_prompt_caching(cfg):
    """Set prompt caching TTL for long-running autonomous tasks.

    HSCC workers run for hours (up to max_runtime_seconds per kanban task);
    a 1hr cache TTL keeps the system prompt + early context cached across
    session restarts, avoiding redundant token billing for cached prefixes.

    Only raises the TTL — an operator-set higher value is preserved. Returns
    keys changed.
    """
    pc = cfg.setdefault("prompt_caching", {})
    if not isinstance(pc, dict):
        return []

    changed = []
    current_ttl = _parse_cache_ttl_seconds(pc.get("cache_ttl", "") or "")
    if current_ttl < PROMPT_CACHE_TTL_SECONDS:
        # Format: seconds → human-readable string for config.yaml.
        if PROMPT_CACHE_TTL_SECONDS >= 86400:
            pc["cache_ttl"] = f"{PROMPT_CACHE_TTL_SECONDS // 86400}d"
        elif PROMPT_CACHE_TTL_SECONDS >= 3600:
            pc["cache_ttl"] = f"{PROMPT_CACHE_TTL_SECONDS // 3600}hr"
        elif PROMPT_CACHE_TTL_SECONDS >= 60:
            pc["cache_ttl"] = f"{PROMPT_CACHE_TTL_SECONDS // 60}m"
        else:
            pc["cache_ttl"] = str(PROMPT_CACHE_TTL_SECONDS)
        changed.append("cache_ttl")
    return changed


def _ensure_multiplex(cfg):
    """Enable gateway multiplexing for per-profile session isolation.

    Hermes 0.17 gateway loader (gateway/config.py::load_gateway_config) only
    reads a TOP-LEVEL ``multiplex_profiles`` key from config.yaml — it never
    looks inside the nested ``gateway.multiplex_profiles`` that we historically
    wrote here. The nested fallback only works for the legacy ``gateway.json``.
    To make multiplexing actually activate we write BOTH forms: the top-level
    key (for the 0.17 loader) and the nested ``gateway.multiplex_profiles`` (for
    forward compatibility and for any code that still reads the nested form).

    Fill-only semantics with a cross-form disable guard: if the operator set
    EITHER form to explicit ``false``, we bail and write nothing — a
    deliberate disable is never overridden through the other form. Otherwise
    each absent form is filled. Filling the top-level key when only the
    nested one is present is the whole point: every install bootstrapped
    before this fix has nested ``true`` and no top-level key — the exact
    state where multiplexing silently stays off.

    When ``gateway`` exists but is not a dict (operator damage), we skip the
    nested write — never clobber the value with a dict — and only fill the
    top-level key.
    Returns keys changed.
    """
    gw_raw = cfg.get("gateway")
    nested_raw = gw_raw.get("multiplex_profiles") if isinstance(gw_raw, dict) else None
    if cfg.get("multiplex_profiles") is False or nested_raw is False:
        return []

    changed = []
    if "multiplex_profiles" not in cfg:
        cfg["multiplex_profiles"] = True
        changed.append("multiplex_profiles")

    if "gateway" not in cfg:
        cfg["gateway"] = {}
    gw = cfg["gateway"]
    if isinstance(gw, dict) and "multiplex_profiles" not in gw:
        gw["multiplex_profiles"] = True
        changed.append("gateway.multiplex_profiles")

    return changed


def _ensure_approvals(cfg):
    """Wire approvals.single_query_mode so workers can execute code.

    Dispatched kanban workers run single-query (-q) mode, where deny means
    execute_code is blocked with no interactive approver available. Default
    it to ``approve`` for a working fleet. Mirror the preserve-the-operator
    semantics of delegation.max_concurrent_children (see _ensure_delegation):
    only set the key when it is ABSENT or NOT a valid value. If the operator
    has deliberately set a valid mode (e.g. ``deny``), DO NOT overwrite it —
    that is their call, and silently flipping an approval setting is worse
    than the bug it fixes. Returns keys changed.
    """
    a = cfg.setdefault("approvals", {})
    if not isinstance(a, dict):
        return []
    if "single_query_mode" in a and a["single_query_mode"] in SINGLE_QUERY_MODES:
        return []  # operator-set valid value — preserve it
    a["single_query_mode"] = SINGLE_QUERY_MODE
    return ["single_query_mode"]


# Default flightdeck config path (this file holds the fleet's general config).
_FLIGHTDECK_CONFIG = "~/.flightdeck/config.yaml"


def _flightdeck_config_path() -> str:
    return os.path.expanduser(_FLIGHTDECK_CONFIG)


def _ensure_dashboard(cfg):
    """Ensure the dashboard block has a public_url for network access.

    Only fills ``dashboard.public_url`` when it is empty and DASHBOARD_PUBLIC_URL
    is configured. Does NOT touch basic_auth (operator manages credentials).
    Returns keys changed.
    """
    d = cfg.setdefault("dashboard", {})
    if not isinstance(d, dict):
        return []
    changed = []
    # public_url: only fill when empty — operator overrides are preserved.
    if DASHBOARD_PUBLIC_URL and not (d.get("public_url") or "").strip():
        d["public_url"] = DASHBOARD_PUBLIC_URL
        changed.append("public_url")
    return changed


def _compact_models_url(compact_url):
    """Normalize a COMPACT_URL to its `/models` probe URL.

    Mirrors doctor._models_url semantics: the version path is PRESERVED
    (``http://host:port/v1`` -> ``http://host:port/v1/models``, never
    ``/v1/v1/models``). A COMPACT_URL that already ends in ``/v1`` (the default
    and the documented form) stays ``/v1/models``; a bare host gets
    ``/models``. Returns "" for blank input.
    """
    url = (compact_url or "").strip().rstrip("/")
    if not url:
        return ""
    if "/v1" in url:
        head = url.split("/v1", 1)[0].rstrip("/")
        return head + "/v1/models"
    return url + "/models"


def _skip_compaction_probe(env=None):
    """True when the network sanity-probe is opted out via HSCC_SKIP_COMPACT_PROBE.

    WHY THIS EXISTS (t_ecb84764). `_probe_compaction_endpoint()` is a real
    `urlopen(timeout=5)` against the fleet compaction endpoint, and `enable()`
    calls it. That is correct for bootstrap on a real machine — one probe, one
    warning if the model is missing. It is not correct inside the test suite:
    conftest pins HSCC_SERVING_JSON at a missing file for determinism
    (t_417610e6), which selects the FALLBACK COMPACT_URL, and that address is
    unreachable rather than refused. A refused port returns instantly; an
    unreachable one burns the whole 5 s connect timeout, so every test that
    calls `enable()` as if it were the pure config function it looks like paid
    5.04 s of dead wall time — measured 66 cases = 333 s, 48 % of the whole
    700 s hscc-bootstrap leg. Tests that shell out to the real bootstrap.sh pay
    it again per stage, which is why an autouse monkeypatch could not fix it
    (it only patches this process); an env opt-out reaches the children too.

    Read per call, not at import, so `monkeypatch.setenv` works and a child
    process's own env is honoured. Unset/empty/0/false => probe runs, so the
    operator path is unchanged by default.
    """
    v = (env if env is not None else os.environ).get("HSCC_SKIP_COMPACT_PROBE", "")
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def _compact_probe_default_fetch(models_url):
    """The live transport: one GET of ``models_url``, parsed JSON back.

    Split out of :func:`_probe_compaction_endpoint` so the probe has ONE named seam:
    a rig injects ``_probe_compaction_endpoint(_fetch=...)`` instead of patching
    ``urllib.request`` for the whole process (the shape
    ``hscc_daemon/api_cli.py::launchd_status(_run_probe=...)`` already uses), and a
    guard test can count calls on the real one. Raises on any transport error —
    the caller owns the (non-fatal) verdict.
    """
    import json
    import urllib.request

    req = urllib.request.Request(models_url)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def _probe_compaction_endpoint(_fetch=None):
    """Sanity-probe the compaction endpoint at bootstrap.

    Hit <COMPACT_URL>/models and assert that COMPACT_MODEL is present.
    Print a warning (non-fatal) if the model is missing so the user knows
    compression is silently dead (abort_on_summary_failure=False means workers
    limp on with degraded summaries).

    Returns True if the model is present in the endpoint's model list, False
    otherwise. Silently skips on connection errors (no live orch in test env).

    Two things keep a test run off the network, and they are NOT the same thing:

      * ``HSCC_SKIP_COMPACT_PROBE`` (``_skip_compaction_probe``) is a deliberate
        opt-out — the runner sets it because the unreachable fallback endpoint
        costs 5.04 s per ``enable()`` call. It answers "the operator/runner chose
        not to probe"; it is not a fence, and a suite that never sets it (a leg run
        straight through ``pytest`` instead of ``scripts/run_tests.sh``, or any
        child spawned without that environment) has nothing in front of the socket.
      * the in-suite fence below answers "a test forgot to seal anything".

    RULING (t_8bf34130): NO — a child the suite SPAWNED must not open a socket to
    the configured endpoint. Measured with the door loaded in a fresh interpreter,
    planted HOME/HERMES_HOME and the opt-out deliberately absent: with
    ``PYTEST_CURRENT_TEST`` set (i.e. a child of a pytest item — the shape
    ``doctor.py``'s reconcile row drives, since it calls ``enable()`` from the door
    ``doctor_tools.doctor_findings`` execs) the probe still opened
    ``http://<endpoint>/v1/models`` twice and returned True, so the suite read the
    operator's live orch and got the "model present" verdict for free. The env seam
    IS honoured on every path into the probe (``enable()`` is the only production
    caller) — the gap was never a second call path, it was that the only seal is an
    env var the caller may not have, plus a print gate that read ``sys.modules``
    and so saw nothing in a child. Refusing here is visible, names the seam to
    inject, and keeps the "nothing to warn about" verdict: a probe that could not
    run is not an endpoint whose model is missing.
    """
    import sys

    if not COMPACT_URL:
        return True  # no aux endpoint configured — nothing to probe

    if _skip_compaction_probe():
        # Deliberate opt-out (tests, or an operator who knows the orch is down).
        # Checked BEFORE the fence on purpose: this is a chosen answer, it must stay
        # silent and free, and the suite's 66 enable() cases must not start printing
        # a refusal each. The fence below only ever sees the forgot-to-seal case.
        # Report "nothing to warn about" rather than False: False is the
        # unreachable-endpoint verdict and callers/ readers must not confuse an
        # opt-out with a failed probe.
        return True

    if _fetch is None and doctor_rows.under_pytest():
        # An injected transport is ownership, not a leak: the fence stops the
        # DEFAULT transport, which is the one that would dial out of a child.
        _theme.make_console(file=sys.stderr).print(
            "[warn]" + _theme.escape(
                "[WARN] HSCC compaction probe refused inside a pytest process "
                "— inject _probe_compaction_endpoint(_fetch=...) or set "
                "HSCC_SKIP_COMPACT_PROBE") + "[/warn]")
        return True

    models_url = _compact_models_url(COMPACT_URL)
    try:
        data = (_fetch or _compact_probe_default_fetch)(models_url)
        listed = {m["id"] for m in data.get("data", [])}
        # vLLM sometimes returns fully-qualified IDs; check substring match too.
        present = COMPACT_MODEL in listed or any(
            COMPACT_MODEL.split("/")[-1] in mid for mid in listed
        )
        if not present:
            # Log a warning-like message so it surfaces in gateway logs.
            _theme.make_console(file=sys.stderr).print(
                "[warn]" + _theme.escape(
                    f"[WARN] HSCC compaction model mismatch: endpoint "
                    f"{models_url} lists {len(listed)} model(s) — "
                    f"'{COMPACT_MODEL}' not found. Compression will fail "
                    f"with 404. Fix: set HSCC_COMPACT_MODEL or update the "
                    f"endpoint.") + "[/warn]")
        return present
    except Exception as exc:
        # Silent skip in tests (no live orch); only warn in real runs. The
        # predicate is the child-visible one (t_8bf34130): ``sys.modules`` is empty
        # of pytest in a suite-spawned child, so the old test let that child print
        # a live-probe warning the parent process would have kept to itself.
        if not doctor_rows.under_pytest() and "unittest" not in sys.modules:
            _theme.make_console(file=sys.stderr).print(
                "[warn]" + _theme.escape(
                    f"[WARN] HSCC compaction probe failed: {exc}") + "[/warn]")
        return False


def _hooks_dst():
    """Resolve the cluster-guard destination *at call time*.

    ``CLUSTER_GUARD_DST`` is bound at import from ``HERMES_HOME`` (correct for
    bootstrap, which exports it). But a test run with ``HERMES_HOME`` exported —
    which is exactly how the worker-env suites are invoked — would otherwise
    have every ``enable()`` call that forgot to patch write a real backup into
    the live profile's ``hooks/``. Reading the module attribute here keeps
    ``monkeypatch.setattr(enable_plugins, "CLUSTER_GUARD_DST", ...)``
    authoritative while making the leak impossible to reintroduce silently.
    """
    return CLUSTER_GUARD_DST


def _ensure_hooks_file(hooks_source):
    """Copy cluster-guard.py from the repo's hooks/ dir to ~/.hermes/hooks/.

    Args:
        hooks_source: path to hscc-bootstrap/hooks/ in the repo.

    Returns {"installed": True/False, "backed_up": str|None}.
    """
    import shutil
    from pathlib import Path

    src = Path(hooks_source) / "cluster-guard.py"
    if not src.is_file():
        return {"installed": False, "reason": "source cluster-guard.py not found"}

    dst = Path(_hooks_dst())
    dst.parent.mkdir(parents=True, exist_ok=True)

    backed_up = None
    if dst.exists():
        # Atomic snapshot + retain-limited (t_9462260b): the old
        # `shutil.copy2(dst, bak)` truncated the backup path before streaming,
        # so an interrupted run left a zero-byte .bak where the rollback point
        # should have been — and nothing ever pruned them, which is how the
        # hooks dir reached 27k files.
        backed_up = backup_util.backup_file(dst)  # str path, or None

    shutil.copy2(src, dst)
    os.chmod(dst, 0o755)
    return {"installed": True, "backed_up": backed_up}


def _ensure_hooks(cfg):
    """Wire cluster-guard shell hooks into config.yaml hooks section.

    Adds three hook entries (pre_tool_call, post_tool_call, on_session_start)
    only when a cluster-guard entry is not already present for that hook type.
    Preserves any operator-added hooks.  Returns keys changed.
    """
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return []

    changed = []

    # Build the desired hook entries
    pre_hook = {
        "matcher": "hscc-cluster",
        "command": CLUSTER_GUARD_COMMAND,
        "timeout": 10,
    }
    post_hook = {
        "matcher": "hscc-cluster",
        "command": CLUSTER_GUARD_COMMAND,
        "timeout": 5,
    }
    session_hook = {
        "command": CLUSTER_GUARD_COMMAND,
        "timeout": 5,
    }

    for hook_type, hook_entry in [
        ("pre_tool_call", pre_hook),
        ("post_tool_call", post_hook),
        ("on_session_start", session_hook),
    ]:
        entries = hooks.get(hook_type)
        if entries is None:
            # Key absent — create a fresh list and append cluster-guard.
            entries = []
            hooks[hook_type] = entries
        elif not isinstance(entries, list):
            # Key present but wrong shape — preserve operator value and warn.
            _theme.make_console(file=sys.stderr).print(
                "[warn]" + _theme.escape(
                    f"[WARN] HSCC could not wire hooks.{hook_type}: expected "
                    f"list, got {type(entries).__name__}") + "[/warn]")
            continue

        # Check if cluster-guard is already wired for this hook type
        has_guard = any(
            isinstance(e, dict) and e.get("command", "").endswith("cluster-guard.py")
            for e in entries
        )
        if not has_guard:
            entries.append(hook_entry)
            changed.append(hook_type)

    return changed


def enable(config_path, plugins=HSCC_PLUGINS, toolsets=HSCC_TOOLSETS,
           hooks_source=None) -> dict:
    """Ensure HSCC plugins + toolsets + fleet routing + hooks are wired.

    Returns {"plugins": [...], "plugins_pruned": [...], "plugins_homes": {path: {...}},
    "toolsets": [...], "kanban": [...], "delegation":
    [...], "compaction": [...], "fallback": [...], "bitwarden": [...],
    "prompt_caching": [...], "dashboard": [...], "multiplex": [...], "hooks": [...],
    "worktree": [...], "hooks_file": {...}} of what
    changed (plus, on ``hooks_file``, the cluster-guard script install status:
    ``{"installed": bool, "backed_up": str|None, "reason": str?}``). Writes (with
    one backup) only if something changed. No-op + no
    backup if already wired or if the config is missing/malformed.

    Args:
        hooks_source: path to hscc-bootstrap/hooks/ in the repo.  Auto-detected
            from this module's location when None.
    """
    import yaml

    # Auto-detect hooks source: ../hscc-bootstrap/hooks/ relative to this file
    if hooks_source is None:
        hooks_source = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "hooks"
        )

    empty = {"plugins": [], "plugins_pruned": [], "toolsets": [], "kanban": [],
             "delegation": [],
             "compaction": [], "text_aux": [], "goal_judge": [],
             "goal_judge_profiles": [], "fallback": [],
             "bitwarden": [],
             "prompt_caching": [], "dashboard": [], "multiplex": [], "hooks": [],
             "approvals": [], "worktree": []}
    if not os.path.exists(config_path):
        # NOT the same as "already wired". A fresh install has no config.yaml
        # yet (Hermes owns that file and creates it on first run), so wiring
        # genuinely did not happen. Returning the bare `empty` dict made the
        # caller report "already wired (no changes)" — success for a step that
        # did nothing, on exactly the fresh-install path bootstrap exists for.
        out = dict(empty)
        out["config_missing"] = config_path
        return out
    with open(config_path) as fh:
        cfg = yaml.safe_load(fh) or {}
    if not isinstance(cfg, dict):
        return empty

    # The tier itself is reported per home by the sweep below (`plugins_homes`);
    # the home this call targets shows its answer in `plugins`/`plugins_pruned`,
    # so the result dict stays "every value is a changed-list" (the contract
    # test_fully_wired_is_noop pins) apart from the two named dict keys.
    # The memory-provider sweep is NOT a fourth: a third dict key would break
    # that pinned contract, so main() — the installer entry — runs it and
    # reports it, and enable()'s shape is frozen exactly as the legacy suites
    # read it (t_a13e4f18 constraint: no test-file edits in this PR).
    added_plugins, pruned_plugins, _tier = _write_plugins_tier(
        cfg, os.path.dirname(os.path.abspath(config_path)), plugins)
    added_toolsets = _ensure_toolsets(cfg, toolsets)
    changed_kanban = _ensure_kanban_routing(
        cfg, config_dir=os.path.dirname(os.path.abspath(config_path)))
    changed_worktree = _ensure_worktree_placement(cfg)
    changed_delegation = _ensure_delegation(cfg)
    changed_compaction = _ensure_compaction(cfg)
    changed_text_aux = _ensure_text_auxiliaries(cfg)
    changed_goal_judge = _ensure_goal_judge(cfg)
    changed_fallback = _ensure_fallback(cfg)
    changed_bitwarden = _ensure_bitwarden(cfg)
    changed_prompt_caching = _ensure_prompt_caching(cfg)
    changed_dashboard = _ensure_dashboard(cfg)
    changed_multiplex = _ensure_multiplex(cfg)
    changed_approvals = _ensure_approvals(cfg)

    # Sanity-probe the compaction endpoint (prints a warning to gateway logs
    # if the model is missing — non-fatal but alerts the operator).
    _probe_compaction_endpoint()

    # Install the hook script to disk FIRST (idempotent, backup-then-overwrite),
    # and only then wire the config hook commands that invoke it. Wiring hook
    # entries that reference a script we could not actually install would write
    # a dangling reference — every hook call at runtime silently fails. So if
    # the script is not installed, do NOT add new hook commands (existing
    # already-wired entries are left intact) and warn instead of staying silent.
    hooks_file_result = _ensure_hooks_file(hooks_source)
    if hooks_file_result.get("installed", False):
        changed_hooks = _ensure_hooks(cfg)
    else:
        changed_hooks = []
        print(
            f"[WARN] HSCC could not install the cluster-guard hook script "
            f"(source missing/unreadable: "
            f"{hooks_file_result.get('reason', 'unknown')}) — hook commands "
            f"NOT wired into config; cluster ops will not be capacity-gated "
            f"or audited",
            file=sys.stderr,
        )

    if (added_plugins or pruned_plugins or added_toolsets or changed_kanban
            or changed_worktree
            or changed_delegation or changed_compaction or changed_text_aux
            or changed_goal_judge
            or changed_fallback or changed_bitwarden or changed_prompt_caching
            or changed_dashboard or changed_multiplex or changed_hooks
            or changed_approvals):
        # Atomic + retain-limited (t_9462260b). The old shutil.copy truncated
        # the .bak path before streaming it, so an interrupted run could zero
        # the operator's only rollback copy of a live profile config.
        backup_util.backup_file(config_path)
        with open(config_path, "w") as fh:
            yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)

    # Role profiles are separate roots for Hermes, so wiring only the config
    # enable() was pointed at left every profile's goal judge at provider:auto
    # (2026-10-11 audit: not one role profile carried auxiliary.goal_judge).
    # Sweep the whole tree — but derive the root from config_path, NEVER from
    # ambient HERMES_HOME: a dispatched worker carries HERMES_HOME=<root>/
    # profiles/<name>, and an env-derived sweep would let a test wiring a tmp
    # config silently rewrite the LIVE profile tree (the t_267f9d88 class of
    # ambient-state bug, one config.yaml at a time).
    sweep_root = backup_util._hermes_root(os.path.dirname(os.path.abspath(config_path)))
    gj_profiles = ensure_goal_judge_everywhere(home=sweep_root)

    # R5: the _migrate_to_21 landmine is defused per HOME, not per file, so the
    # sweep walks the whole tree. It runs only when the config we were pointed at
    # IS the root of that tree — which is exactly bootstrap's path (``main()``
    # resolves through ``_root_home``). An operator who deliberately wires ONE
    # profile with ``--home`` gets that profile's tier, applied above, and not a
    # rewrite of the other homes they did not ask about.
    plugins_homes = {}
    if os.path.dirname(os.path.abspath(config_path)) == sweep_root:
        plugins_homes = ensure_plugins_tier_everywhere(home=sweep_root)

    return {"plugins": added_plugins, "plugins_pruned": pruned_plugins,
            "plugins_homes": plugins_homes,
            "toolsets": added_toolsets,
            "kanban": changed_kanban, "delegation": changed_delegation,
            "compaction": changed_compaction, "text_aux": changed_text_aux,
            "goal_judge": changed_goal_judge,
            "goal_judge_profiles": sorted(
                os.path.relpath(p, sweep_root) for p in gj_profiles),
            "fallback": changed_fallback,
            "bitwarden": changed_bitwarden,
            "prompt_caching": changed_prompt_caching,
            "dashboard": changed_dashboard,
            "multiplex": changed_multiplex,
            "hooks": changed_hooks,
            "approvals": changed_approvals,
            "worktree": changed_worktree,
            "hooks_file": hooks_file_result}


def _root_home(env=None, *, home=None):
    """The Hermes ROOT home this installer seeds.

    ``__main__`` is the INSTALLER entry (bootstrap.sh's only caller) and seeds
    the install's ``config.yaml``. Hermes exports
    ``HERMES_HOME=<root>/profiles/<name>`` under a profile — its normal run
    mode — so a raw env join wires the caller's profile and leaves the ROOT
    config unseeded. Resolve through the profiles-grandparent rule, the same
    rung of the shared homes ladder as
    ``hscc_daemon.hermes_python.hermes_homes`` (and the rule F2 landed in
    ``install_review_skill.default_home`` via ``backup_util._hermes_root``).

    An explicit ``--home`` never goes through here: it is used exactly as
    given, so an operator can deliberately wire one profile.
    """
    env = os.environ if env is None else env
    raw = (env.get("HERMES_HOME") or "").strip()
    if not raw:
        raw = os.path.join(os.path.expanduser(str(home or "~")), ".hermes")
    return backup_util._hermes_root(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Wire HSCC into a Hermes config.yaml (the ROOT install "
                    "by default; --home to target one profile deliberately).")
    parser.add_argument("--home", default=None,
                        help="explicit Hermes home to wire, used as given "
                             "(default: $HERMES_HOME resolved to the Hermes "
                             "ROOT, else ~/.hermes)")
    parser.add_argument("--plugins-tier-only", dest="plugins_tier_only",
                        action="store_true",
                        help="seed ONLY plugins.enabled for --home and exit — "
                             "the new-profile tier write (R5), for a "
                             "provisioning step that has just created one home "
                             "and must not touch anything else. Requires "
                             "--home; never runs the toolset/kanban/delegation/"
                             "hooks wiring.")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true",
                        help="plan only: print the memory-provider wiring and "
                             "the 1.0.2 tuning assert (one line per config in "
                             "the tree, per action) and exit WITHOUT running "
                             "the full enable() wiring and WITHOUT writing "
                             "anything. The enable() family has no plan mode, "
                             "so --dry-run deliberately plans just the two "
                             "tree sweeps — the writes a re-run is most "
                             "likely to make.")
    args = parser.parse_args(argv)
    if args.dry_run:
        # Nothing in the enable() family is plan-capable today, so a dry run
        # must not call it at all — "dry" that writes is worse than no flag.
        home = args.home if args.home is not None else _root_home()
        report = ensure_memory_provider_everywhere(home=home, dry_run=True)
        print(f"[dry-run] {len(report)} config(s) examined under {backup_util._hermes_root(home)}; "
              "nothing written")
        tune_report = ensure_tuning_everywhere(home=home, dry_run=True)
        print(f"[dry-run] tuning: {len(tune_report)} config(s) examined; "
              "nothing written")
        return 0
    if args.plugins_tier_only:
        # Deliberately a different code path, not a flag on enable(): the full
        # wire would silently provision a per-project orchestrator with the
        # toolsets, kanban routing, delegation and hooks of the main install,
        # which is far beyond "this home must not be key-less".
        if args.home is None:
            parser.error("--plugins-tier-only needs --home <dir>: it seeds "
                         "exactly ONE home and must never sweep the tree")
        rec = ensure_plugins_tier_for_new_home(args.home)
        if rec is None:
            body = f"plugins.enabled already tiered (no change): {args.home}"
        else:
            body = (f"plugins.enabled tiered for {args.home}: "
                    f"tier={rec['tier']} added={', '.join(rec['added']) or '-'}"
                    f" pruned={', '.join(rec['pruned']) or '-'}")
        if sys.stdout.isatty():
            _theme.make_console().print(
                _theme.panel("bootstrap", _theme.escape(body)))
        else:
            print(body)
        return 0
    home = args.home if args.home is not None else _root_home()
    path = os.path.join(os.path.expanduser(home), "config.yaml")
    res = enable(path)
    # Memory provider — the ninth thing (module docstring). Run from main(),
    # the installer entry, not from enable(): enable()'s result-shape is
    # pinned by a legacy contract test this card may not touch. Same
    # root-from-argument rule as every sweep (t_267f9d88 class): the root is
    # resolved from the config we were pointed at, never from ambient
    # HERMES_HOME. A foreign provider warns to stderr naming the profile and
    # its current value and is never rewritten.
    mem_report = ensure_memory_provider_everywhere(
        home=backup_util._hermes_root(os.path.dirname(os.path.abspath(path))))
    # The 1.0.2 tuning assert (TUNING_1_0_2) runs from main() exactly like the
    # memory sweep above: same root-from-argument rule, same write discipline,
    # enable()'s result-shape stays untouched. Skipped-stricter values warn to
    # stderr naming label + key + current value; the folded line below keeps
    # the count visible through bootstrap.sh's stdout capture.
    tune_report = ensure_tuning_everywhere(
        home=backup_util._hermes_root(os.path.dirname(os.path.abspath(path))))
    # kanban dispatch caps (t_100699c2): root config is the SOT and every
    # profile must carry it — a dispatch run under a profile resolves its caps
    # from THAT home's config, and 2026-12-25 proved an uncapped profile file
    # means an uncapped dispatch. Same root-from-argument rule as the sweeps
    # above; drift is overwritten and each overwrite already WARNs to stderr.
    caps_report = ensure_kanban_caps_everywhere(
        home=backup_util._hermes_root(os.path.dirname(os.path.abspath(path))))
    # Media provider surface (t_c618b57b, MEDIA 09): the ONE place the
    # video_gen/openai_compat enable stops being a hand-step
    # (docs/ops/hermes-media.md §2) — but GATED, never blind: it writes
    # only when serving.json names a kind: image|video unit or
    # HSCC_MEDIA_ENABLE=1 says so (0 is a kill-switch). No media, no keys —
    # a provider with no unit behind it 400s "Invalid model name" and
    # advertises a dead capability (media-4node-shape-t_5cb98093.md §6).
    # Wired HERE (main(), the installer entry) and NOT inside enable():
    # enable()'s result shape is frozen by the pinned changed-list contract,
    # exactly like the memory/tuning/caps sweeps above — all of which read
    # fleet state at call time, which is why the media gate reads
    # serving.json HERE and not at import (a template can be applied AFTER
    # this module is first imported; the compaction-route constants above
    # pay that import-time freeze, the media gate must not).
    # Home scope: the home this invocation was pointed at — bootstrap's
    # default is the root, a `--home` operator gets exactly that profile.
    # No tree sweep: which profiles actually run media tools is an operator
    # fact, and fill-empty means a per-profile `--home` run is the honest
    # way to widen it.
    try:
        import media_enable
    except ImportError:  # pragma: no cover - ships beside this file
        media_report = {"status": "module-missing"}
    else:
        media_report = media_enable.ensure_media_provider_for_home(
            os.path.dirname(os.path.abspath(path)))
    missing = res.get("config_missing")
    parts = [f"{k}: {', '.join(v)}" for k, v in res.items()
             if v and isinstance(v, (list, tuple))]
    # The per-home tiering sweep is a dict, so the line above cannot report it.
    # It must not be silent: "bootstrap wrote plugins.enabled into N homes" is
    # the whole point of R5, and a home left unseeded is a home the next
    # _migrate_to_21 pass can re-widen.
    homes = res.get("plugins_homes") or {}
    if homes:
        named = ", ".join(sorted(homes)[:8])
        more = f" (+{len(homes) - 8} more)" if len(homes) > 8 else ""
        parts.append(f"plugins.enabled seeded in {len(homes)} home(s): {named}{more}")
    # The memory-provider report is a {path: status} mapping, so the changed-
    # list join above cannot report it. Fold to per-status counts (every
    # config counted exactly once) — the full one-line-per-profile report is
    # this sweep's return value and the --dry-run output; a foreign-provider
    # warning is already on stderr naming the profile.
    if mem_report:
        tally = {}
        for status in mem_report.values():
            tally[status] = tally.get(status, 0) + 1
        parts.append("memory " + ", ".join(
            f"{n} {status}" for status, n in sorted(tally.items())))
    # The tuning report is per-config KEY LISTS, so the memory fold above
    # cannot count it. changed/asserted count CONFIGS; skipped counts KEYS —
    # a skipped key is the unit an operator has to look at, and each one is
    # already an individual WARN line on stderr.
    if tune_report:
        n_changed = sum(1 for r in tune_report.values() if r["changed"])
        n_skipped = sum(len(r["skipped"]) for r in tune_report.values())
        n_asserted = sum(1 for r in tune_report.values()
                         if not r["changed"] and not r["skipped"])
        parts.append(f"tuning {n_changed} changed, {n_asserted} asserted, "
                     f"{n_skipped} skipped-stricter")
    # The caps sweep is per-profile changed/asserted/skipped lists too; the
    # count that matters through bootstrap's capture is "how many profiles
    # were still uncapped-by-config until now".
    if caps_report:
        n_caps_changed = sum(1 for r in caps_report.values() if r["changed"])
        n_caps_ok = sum(1 for r in caps_report.values()
                        if not r["changed"] and not r["skipped"])
        parts.append(f"kanban caps: {n_caps_changed} profile(s) capped, "
                     f"{n_caps_ok} already in sync")
    # The media surface is ONE home's status, never a changed-list, so the
    # join above cannot carry it. It reports even when nothing was written
    # — "gate-off (no media unit serving)" is the answer to "why is my
    # video model not configured", and a silent line here would just move
    # that question to the operator's evening.
    if media_report:
        m_status = media_report.get("status", "?")
        m_wrote = media_report.get("wrote") or []
        m_reason = media_report.get("reason") or ""
        parts.append(f"media: {m_status}"
                     + (f" ({', '.join(m_wrote)})" if m_wrote else "")
                     + (f" — {m_reason}" if m_reason else ""))
    # The hook-script install status is a dict, not a "changed" section; report
    # it separately as a status line if it failed so it is never silent.
    hf = res.get("hooks_file") or {}
    if hf.get("installed") is False:
        parts.append("hook script NOT installed")
    if missing:
        body = (f"NOT WIRED: no config.yaml at {missing} — Hermes creates it on "
                "first run; start Hermes once, then re-run bootstrap")
    else:
        body = " | ".join(parts) if parts else "already wired (no changes)"
    # bootstrap.sh CAPTURES this stdout and embeds it in its own status line, so
    # a Rich panel here ended up pasted into that line as box-drawing noise.
    # Panel only for a human at a TTY; a plain line when captured.
    if sys.stdout.isatty():
        _theme.make_console().print(_theme.panel("bootstrap", _theme.escape(body)))
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())