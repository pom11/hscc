"""Smoke-test checks for a future `hscc verify` command.

Each check returns {"name": str, "ok": bool|None, "detail": str} and never raises.
ok=None means the check could not be verified (not a pass, not a hard fail).
"""

import json
import os
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

try:
    import subprocess
except ImportError:  # pragma: no cover - subprocess is stdlib, safety net only
    subprocess = None

try:
    import yaml
except ImportError:
    yaml = None

try:
    from . import serving as _serving
except Exception:  # pragma: no cover - import-time safety
    _serving = None

try:
    from . import health as _health
except Exception:  # pragma: no cover - import-time safety
    _health = None

try:
    from . import sparkrun_bin as _sparkrun_bin
except Exception:  # pragma: no cover - import-time safety
    _sparkrun_bin = None


def _repo_root():
    """Absolute path to the checked-out repo root from verify.py's location.

    verify.py always ships at ``<repo>/hscc_daemon/verify.py``, so the repo
    root is two levels up. Used to locate the existing scripts/ payload
    (api_route_sweep.py, the plugin trees to diff against) rather than
    duplicating their logic here.
    """
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _capture(cmd, timeout=None):
    """Run ``cmd`` (no shell) and return (returncode, combined output).

    Degrades to a synthetic failure instead of raising, so a check never
    crashes verify. ``cmd`` is a list — never a shell string — so no path or
    argument can be interpreted as a shell metacharacter.
    """
    if subprocess is None:
        return (2, "subprocess unavailable")
    timeout = timeout or 120
    try:
        cp = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
        )
        out = (cp.stdout or "") + ("\n" + cp.stderr if cp.stderr else "")
        return cp.returncode, out
    except FileNotFoundError:
        return (2, f"command not found: {cmd[0]}")
    except (OSError, ValueError) as exc:
        return (2, str(exc))


# ---------------------------------------------------------------------------
# GAP-F-8 — deployed cluster-tool assertion (the plugins row's second leg)
# ---------------------------------------------------------------------------
# The plugins row used to assert only that hscc-commands/__init__.py mentions
# three strings, so it printed ✓ while the DEPLOYED hscc-cluster payload was
# missing whole tools (live: orch_message.py absent from the 2.14.0 payload
# while main registers it — audit F GAP-F-8 == audit A GAP-A-5). "A check
# that asserts nothing is not green" (GAP-F-2 principle, made cross-cutting):
# the row now unions the repo-side tool registry (hscc-cluster/__init__.py
# `_*_TOOLS` tables + `from . import <mod>` handler modules) with the repo
# plugin.yaml `provides_tools` manifest — the union stays belt-and-braces
# even after GAP-A-7 closed (t_19dbb9de reconciled the manifest;
# hscc_daemon/tests/test_plugin_manifest_drift.py keeps it honest): the
# registry remains the source of truth, so a manifest that drifts again can
# only ever ADD to the expectation, never hide a tool — and
# requires each declared tool AND its handler module to exist in the
# DEPLOYED tree. A missing tool is named by name (and its module by file
# name) under the explicit category "missing vs deployed payload": that is
# how the KNOWN-pending-release gap (GAP-A-5, closes with the 2.15.0
# bootstrap) stays distinguishable from every other failure class instead
# of hiding under a ✓. Read-only: parses files, writes nothing.

_CLUSTER_TOOLS_CATEGORY = "cluster tools missing vs deployed payload"
# A deployed __init__.py without register() is not a registry at all — the
# payload sha-diff (check_plugin_payload) owns broken-file content; this row
# stays unassertive rather than inventing a verdict from garbage.
_REGISTER_MARKER = "def register("


def _registered_tool_names(init_text):
    """Tool names from `_…_TOOLS = [ ("name", …), … ]` tables in a plugin
    __init__.py (regex over text — same no-exec safety the file's other
    parses use). One capture per tuple head: `(` + string literal."""
    tools = set()
    for block in re.findall(r"^\w*_TOOLS\s*=\s*\[.*?^\]", init_text,
                            re.MULTILINE | re.DOTALL):
        tools.update(re.findall(r'^\s*\(\s*"([^"]+)"', block, re.MULTILINE))
    return tools


def _imported_handler_modules(init_text):
    """Sibling-module handler files a plugin __init__.py requires: the
    `from . import mod [as alias]` lines that make register() importable at
    all, resolved to real module names (aliases mapped back)."""
    mods, aliases = set(), {}
    for name, alias in re.findall(
            r"^from \. import (\w+) as (\w+)", init_text, re.MULTILINE):
        aliases[alias] = name
    for name in re.findall(r"^from \. import (\w+)", init_text, re.MULTILINE):
        mods.add(name)
    return {aliases.get(m, m) for m in mods}


def _manifest_tools(plugin_dir):
    """`provides_tools` names from a plugin.yaml, via yaml when importable
    else a line scan (verify must not gain a hard PyYAML dependency)."""
    path = os.path.join(plugin_dir, "plugin.yaml")
    try:
        with open(path, "r") as f:
            text = f.read()
    except (OSError, IOError):
        return set()
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
            if isinstance(data, dict):
                declared = data.get("provides_tools") or []
                if isinstance(declared, list):
                    return {str(t) for t in declared if t}
        except Exception:
            pass  # fall through to the line scan
    names, inside = set(), False
    for line in text.splitlines():
        if line.startswith("provides_tools:"):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s+-\s*([\w.\-]+)\s*$", line)
            if m:
                names.add(m.group(1))
            elif line.strip() and not line.startswith((" ", "\t")):
                inside = False
    return names


def _cluster_tools_verdict(plugins_dir, repo_root):
    """Check repo-declared hscc-cluster tools against the DEPLOYED tree.

    Returns (ok, extra_detail, next_step) where ok is True (asserted clean),
    False (drift — `extra_detail` names every missing tool/file), or None
    (UNASSERTIVE — `extra_detail` says why). Never raises, never writes.
    """
    deployed_dir = os.path.join(plugins_dir, "hscc-cluster")
    repo_dir = os.path.join(repo_root, "hscc-cluster") if repo_root else None

    def unassertive(why):
        return None, f"cluster tools not asserted ({why})", None

    if not os.path.isdir(deployed_dir):
        return unassertive("hscc-cluster not deployed")
    if not repo_dir or not os.path.isfile(os.path.join(repo_dir, "__init__.py")):
        return unassertive("no repo hscc-cluster/__init__.py to assert against")
    try:
        same_tree = os.path.realpath(repo_dir) == os.path.realpath(deployed_dir)
    except OSError:
        same_tree = False
    if same_tree:
        # repo root IS the deployed tree (in-place layout): comparing a tree
        # with itself is vacuous — a ✓ here would be a fabricated assertion.
        return unassertive("repo tree is the deployed tree — in-place layout")

    try:
        with open(os.path.join(repo_dir, "__init__.py"), "r") as f:
            repo_init = f.read()
        with open(os.path.join(deployed_dir, "__init__.py"), "r") as f:
            dep_init = f.read()
    except (OSError, IOError) as exc:
        return unassertive(f"unreadable __init__.py: {exc}")
    if _REGISTER_MARKER not in repo_init or _REGISTER_MARKER not in dep_init:
        return unassertive("an __init__.py lacks register() — not a registry")

    expected_tools = (_registered_tool_names(repo_init)
                      | _manifest_tools(repo_dir))
    if not expected_tools:
        return unassertive("repo side declares no tools")
    # Files the deployed payload must carry for the repo-side registry to be
    # deployable at all: every handler module the repo __init__ imports.
    expected_files = {m + ".py" for m in _imported_handler_modules(repo_init)}

    deployed_tools = (_registered_tool_names(dep_init)
                      | _manifest_tools(deployed_dir))
    missing_tools = sorted(expected_tools - deployed_tools)
    missing_files = sorted(f for f in expected_files
                           if not os.path.isfile(os.path.join(deployed_dir, f)))
    # A tool whose module file is absent counts even if the deployed manifest
    # name-matched it — the file IS the tool.
    missing_files = sorted(set(missing_files))
    if not missing_tools and not missing_files:
        try:
            with open(os.path.join(plugins_dir, "VERSION")) as f:
                ver = f.read().strip()
        except (OSError, IOError):
            ver = ""
        ver_note = f" (deployed payload {ver})" if ver else ""
        return (True, f"cluster tools asserted against deployed payload: "
                      f"{len(expected_tools)} tools + {len(expected_files)} "
                      f"modules all present{ver_note}", None)

    named = [f for f in missing_files] + [t for t in missing_tools]
    try:
        with open(os.path.join(plugins_dir, "VERSION")) as f:
            ver = f.read().strip()
        ver_note = f" (deployed payload VERSION {ver})" if ver else ""
    except (OSError, IOError):
        ver_note = ""
    detail = (f"{_CLUSTER_TOOLS_CATEGORY}: {', '.join(named)}{ver_note} — "
              f"declared by repo {repo_dir} (__init__.py registry"
              f"{' + plugin.yaml' if _manifest_tools(repo_dir) else ''})")
    next_step = ("deploy the repo payload: hscc-bootstrap/bootstrap.sh (or "
                 "install_payload.py) then re-run verify. If this is a "
                 "pending-release gap (deployed payload predates the repo "
                 "tools — GAP-A-5), it closes with the next release bootstrap.")
    return False, detail, next_step


def check_plugins(plugins_dir=None, repo_root=None):
    """Check that the hscc-commands plugin dir exists and contains core commands.

    Looks for \"workers-up\", \"cluster-restart\", \"template\" strings in __init__.py.

    GAP-F-8 second leg: also asserts the DEPLOYED hscc-cluster payload
    actually carries every tool the repo-side registry/manifest declares
    (see _cluster_tools_verdict). The core-commands verdict strings are
    preserved verbatim for existing consumers; the cluster leg can only ADD
    signal — every unassertive case keeps the row's legacy shape. ``repo_root``
    defaults to verify.py's own tree (same convention as check_plugin_payload).
    """
    if plugins_dir is None:
        plugins_dir = os.path.expanduser("~/.hermes/plugins")
    else:
        plugins_dir = os.path.expanduser(plugins_dir)

    plugin_path = os.path.join(plugins_dir, "hscc-commands")
    init_file = os.path.join(plugin_path, "__init__.py")

    required = ["workers-up", "cluster-restart", "template"]

    try:
        if not os.path.isdir(plugin_path):
            return {"name": "plugins", "ok": True, "detail": f"skipped: {plugin_path} not found"}
        if not os.path.isfile(init_file):
            return {"name": "plugins", "ok": True, "detail": f"skipped: {init_file} not found"}

        with open(init_file, "r") as f:
            source = f.read()

    except (OSError, IOError) as exc:
        return {"name": "plugins", "ok": True, "detail": f"skipped: {exc}"}

    missing = [s for s in required if s not in source]
    core_ok = not missing
    detail = ("all core commands found" if core_ok
              else f"missing: {', '.join(missing)}")

    try:
        c_ok, c_extra, c_next = _cluster_tools_verdict(
            plugins_dir, repo_root or _repo_root())
    except Exception as exc:  # pragma: no cover - defense: never abort the row
        c_ok, c_extra, c_next = None, f"cluster tools not asserted ({exc})", None
    result = {"name": "plugins", "ok": core_ok and c_ok is not False,
              "detail": f"{detail}; {c_extra}"}
    if c_ok is False:
        result["next_step"] = c_next
    return result


def check_multiplex(gateway_state=None, config=None, profiles_dir=None):
    """Check multiplex configuration and profile coverage.

    Reads multiplex_profiles from config and served_profiles from gateway state.
    OK if multiplex is truthy, served_profiles is non-empty, and it covers every
    REAL profile under ``profiles_dir`` — as decided by the shared
    ``profile_roster`` gate (Hermes' own rule), not "every directory", so
    tombstone dirs and marker-less stubs are never demanded of the gateway.
    """
    if config is None:
        config = os.path.expanduser("~/.hermes/config.yaml")
    else:
        config = os.path.expanduser(config)

    if gateway_state is None:
        gateway_state = os.path.expanduser("~/.hermes/gateway_state.json")
    else:
        gateway_state = os.path.expanduser(gateway_state)

    if profiles_dir is None:
        profiles_dir = os.path.expanduser("~/.hermes/profiles")
    else:
        profiles_dir = os.path.expanduser(profiles_dir)

    # Load config
    try:
        if yaml is None:
            return {"name": "multiplex", "ok": True, "detail": "skipped: pyyaml not installed"}
        if not os.path.isfile(config):
            return {"name": "multiplex", "ok": True, "detail": "skipped: config not found"}
        with open(config, "r") as f:
            cfg = yaml.safe_load(f)
    except (OSError, IOError):
        return {"name": "multiplex", "ok": True, "detail": "skipped: cannot read config"}

    if cfg is None:
        return {"name": "multiplex", "ok": True, "detail": "skipped: empty config"}

    if not cfg.get("multiplex_profiles"):
        return {"name": "multiplex", "ok": True, "detail": "multiplex disabled"}

    # Load gateway state
    try:
        if not os.path.isfile(gateway_state):
            return {"name": "multiplex", "ok": None, "detail": "multiplex enabled but gateway state missing — coverage unverified"}
        with open(gateway_state, "r") as f:
            gw = json.load(f)
    except (OSError, IOError, json.JSONDecodeError):
        return {"name": "multiplex", "ok": None, "detail": "multiplex enabled but cannot read gateway state — coverage unverified"}

    served = gw.get("served_profiles", [])
    if not served:
        return {"name": "multiplex", "ok": False, "detail": "served_profiles is empty"}

    served_set = set(served)

    # Check profile dirs are covered. Uses the SHARED roster helper so this
    # check and the daemon's multiplex stream (health._check_multiplex_profiles
    # -> gateway.json) demand exactly the same set (t_1c545ebb): Hermes builds
    # ``served_profiles`` from its own enumeration, which is not "every
    # directory under profiles/" — dot-directories (``.deleted`` is Hermes'
    # tombstone dir), names outside the profile-id grammar, and marker-less
    # stub directories are never served, and must never be counted as missing.
    from . import profile_roster
    if os.path.isdir(profiles_dir):
        expected = profile_roster.list_profiles_on_disk(profiles_dir)
        missing = [d for d in expected if d not in served_set]
    else:
        missing = []

    if missing:
        return {"name": "multiplex", "ok": False, "detail": f"profiles not served: {', '.join(missing)}"}

    return {"name": "multiplex", "ok": True, "detail": f"all {len(served)} profiles served"}


def _intentional_window_verdict():
    """Return the intentional-autodown window verdict, or None.

    Reuses ``autodown.classify()`` — the SINGLE decision table the watchdog
    (lifecycle.py:219), trigger engine (trigger.py:162) and check_workers
    resurrection guard (health.py:1024) all consult — rather than re-deriving
    the rule here. Returns one of:

    ``"expected_down"``
        The watchdog block is latched with ``intentional == "autodown"`` AND
        autodown state is confirmed ``"down"`` — the serving layer is OFF BY
        DESIGN (an operator-configured teardown).
    ``"waking"``
        The block is latched with ``intentional == "autodown"`` AND autodown
        state is ``"waking"`` — a NORMAL, expected transition: the wake is
        bringing the serving layer up, so the streams are legitimately not
        healthy yet. NOT a fault; the layer is coming back, not off.

    Returns None in every other case (no intentional block, state up/error/
    missing, or classify() raising) ⇒ verify treats ``ok is False`` exactly as
    before (a failure). This is the gate for excusing ``hscc verify`` streams
    that are unhealthy because of an intentional autodown transition. It is NOT
    sufficient on its own: a stream is excused only when it ALSO carries its own
    ``intentional == "autodown"`` marker (see check_daemon_streams), so a real
    fault in an untagged stream still fails even during the window.

    Fail-safe: any inability to read the block/config (or classify raising)
    ⇒ None ⇒ verify treats ``ok is False`` exactly as before (a failure).
    """
    try:
        from . import autodown
        from .lifecycle import load_watchdog_block
        verdict = autodown.classify(
            load_watchdog_block(), autodown.load_config())
        if verdict in ("expected_down", "waking"):
            return verdict
        return None
    except Exception:
        return None


def _intentional_window_label(verdict):
    """Human wording for an intentional-autodown window verdict, so an operator
    can tell "off on purpose" (down) from "coming back" (waking) from a real
    fault. ``expected_down`` ⇒ "intentionally down by autodown"; ``waking`` ⇒
    "waking from autodown (serving layer starting)". A ``None`` verdict (no
    window) is not labelled — callers only invoke it inside the window."""
    if verdict == "waking":
        return "waking from autodown (serving layer starting)"
    return "intentionally down by autodown"


def _operator_down_verdict(deliberately_down_fn=None):
    """Return the durable stay-down record ``{set_at, reason}``, or None.

    STAY-DOWN-VERIFY (t_97f2b38c) — the READER half. An operator who types
    `hscc cluster down` has given an instruction, not caused a fault, yet the
    serving streams (dgx, gateway, workers, proxy) truthfully report
    ``ok: False`` because the models really are stopped. ``hscc verify`` that
    calls an instruction RED is worse than useless: it trains the operator to
    ignore the command, and a scheduled check pages for nothing. So the command
    needs ONE durable fact saying "off because someone said so" — that fact is
    :func:`post_boot.deliberately_down`, read here through the same injectable
    seam shape as :func:`_intentional_window_verdict` and
    ``trigger._operator_down``, so tests never touch ``~/.hscc`` and this module
    never re-implements (or drifts from) the record's shape. Nothing is cached
    in memory: the record is on disk or it does not exist.

    WHICH WRITERS THIS TREATS AS A STAY-DOWN (decided here, never by string
    match): ``post_boot.clear_expected_up(reason)`` is called from two places —
    ``hscc-cluster/hscc.py`` (the fleet-down engine) and ``autodown.py``
    (``"autodown: intentional idle teardown"``, the fleet went idle) — but THREE
    surfaces stamp it, because ``/cluster-down`` (``hscc-commands``) delegates to
    the engine and passes its own ``"/cluster-down"`` reason since t_bf8577f9
    (it used to call ``clear_expected_up`` itself). So the record means "someone
    deliberately cleared the footprint", NOT "an operator typed the verb", and
    the reason text names which surface did. ALL THREE are honoured, and the
    ``reason`` TEXT is copied into the label and nowhere else: no substring of it
    is ever tested, because that would make an operator-chosen string a safety
    property. Pinned verbatim in
    tests/test_verify_stay_down.py::test_every_record_producer_wording_excuses.

    INDEPENDENT of the autodown window above (D2): a manual `cluster down`
    never latches the intentional watchdog block, so
    :func:`_intentional_window_verdict` is None in exactly the case this record
    explains. Not merged with it, and not a replacement for it — the autodown
    wording, labels and branch stay byte-identical, and check_daemon_streams
    judges the window branch FIRST, so a stream tagged ``autodown`` during a
    window keeps the autodown wording even when a record is also present.

    Fail-safe toward REPORTING FAULTS (D1) — the opposite direction from
    ``trigger._operator_down`` (which fails toward paging): a raising predicate,
    a non-dict, or a record with no ``set_at`` reads as NO evidence and
    ``hscc verify`` reports every ``ok is False`` stream exactly as it did
    before this record existed. A lost or corrupt marker must never be able to
    make a real fault invisible. NEVER raises.
    """
    if deliberately_down_fn is None:
        from . import post_boot
        deliberately_down_fn = post_boot.deliberately_down
    try:
        record = deliberately_down_fn()
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    # `set_at` is stamped by every sanctioned writer
    # (post_boot.clear_expected_up); a value without it is not a record this
    # gate can vouch for, so it fails toward reporting the fault. `reason` is
    # deliberately NOT required — it only decorates the label, and a record
    # that has a timestamp but no reason still says "deliberately down".
    if not record.get("set_at"):
        return None
    return record


def _operator_down_label(record):
    """Human wording for a confirmed stay-down record, so the operator reading
    ``hscc verify`` sees WHY the serving layer is off instead of a wall of red
    — the streams here are unhealthy for a reason the operator chose, which is
    precisely why they are not a fault. The reason is read off the record so
    the line names the real cause: ``fleet deliberately down (hscc cluster
    down)``. A record whose reason is missing or blank renders as
    ``fleet deliberately down`` — the verdict never depends on the reason text,
    so the label must not invent one. Callers only invoke it on a confirmed
    record (see :func:`_operator_down_verdict`)."""
    reason = record.get("reason")
    if isinstance(reason, str) and reason.strip():
        return f"fleet deliberately down ({reason.strip()})"
    return "fleet deliberately down"


# How long a daemon stay-down stamp counts as CURRENT evidence for a live-probe
# row (t_374d7363). Same convention :func:`check_daemon_streams` uses for
# staleness: a 600 s floor, never less than ~2 full check cycles of THAT stream
# plus jitter — so a stream the daemon is still renewing (proxy/workers/dgx/
# gateway all tick at 60 s) always counts, and one it stopped renewing does not.
_STAY_DOWN_WITNESS_FLOOR_S = 600
_STAY_DOWN_WITNESS_EXTRA_CYCLES = 2
_STAY_DOWN_WITNESS_JITTER_S = 90


def _stay_down_witness_current(name, now=None):
    """True when the daemon has JUST stamped stay-down on stream ``name``.

    The stream is read through the daemon's own funnel
    (``state.read_state``) — the same published file ``check_daemon_streams``
    reads, not a second copy of the fact. True requires ALL of: the stream is a
    dict, it carries ``intentional == "operator_down"`` (the marker the
    stay-down supervisors write — health.py proxy/workers, dgx/gateway), and its
    ``last_check``/``timestamp`` is inside :data:`_STAY_DOWN_WITNESS_FLOOR_S`
    scaled by that stream's own cadence.

    Fail-safe toward REPORTING FAULTS, identical in direction to
    :func:`_operator_down_verdict` (D1): unreadable file, non-dict, no marker,
    no timestamp, unparseable timestamp, a timestamp in an uncomparable shape,
    or a stamp the daemon stopped renewing ⇒ False ⇒ the caller reports the
    fault exactly as before this marker existed. NEVER raises.
    """
    from . import state as _state
    try:
        data = _state.read_state(name)
        if not isinstance(data, dict):
            return False
        if data.get("intentional") != "operator_down":
            return False
        ts_str = data.get("last_check") or data.get("timestamp")
        if not ts_str:
            return False
        ts = datetime.fromisoformat(ts_str)
    except Exception:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)
    limit = max(_STAY_DOWN_WITNESS_FLOOR_S,
                _STAY_DOWN_WITNESS_EXTRA_CYCLES
                * (_live_stream_intervals().get(name) or 0)
                + _STAY_DOWN_WITNESS_JITTER_S)
    try:
        return (now - ts) <= timedelta(seconds=limit)
    except TypeError:
        # naive/aware mix or a non-datetime: no usable evidence, not a pass.
        return False


def _stay_down_probe_verdict(witnesses, deliberately_down_fn=None, now=None):
    """Excuse label for a LIVE-PROBE row during a deliberate down, else None.

    STAY-DOWN-VERIFY-2 (t_374d7363). ``check_proxy`` and
    ``check_chat_roundtrip`` are not stream readers — they probe the serving
    layer over HTTP right now, so there is no ``intentional`` key of their own
    to agree with the durable record. That does NOT mean the record alone can
    excuse them: one key is one key, and a stale ``deliberate_down`` record is
    exactly the thing that would otherwise hide a dead serving layer (the
    2026-11-08 incident was a fleet left down while surfaces still insisted it
    was supervising).

    So the second key is the DAEMON'S OWN CURRENT STATEMENT about the thing this
    row probes, read off the stream the daemon writes when it stands that part
    of the serving layer down:

    * ``check_proxy`` probes the local LiteLLM proxy on :4000 — witnessed by the
      stream that supervises THAT PROCESS (``proxy``, health.check_proxy's
      stay-down gate), one witness, per-component, as strict as
      :func:`check_daemon_streams`'s own-marker rule.
    * ``check_chat_roundtrip`` probes EVERY unit in ``serving.json`` — its
      subject is the serving layer as a whole, so its witnesses are the
      streams that supervise it (``workers``, ``dgx``, ``gateway``, ``proxy``),
      and ANY one of them freshly stamped is enough. "Any", not "all", on
      purpose: ``check_workers`` stamps nothing at all when serving.json
      declares no keep-alive units, and an orchestrator-only fleet would then
      never be excusable — while "all" buys nothing, because during a real
      stay-down every one of those supervisors takes the same gate on the same
      tick.

    Both keys must be present: the record says the operator ordered the stay-down,
    the witness says the daemon is obeying it RIGHT NOW. Either alone ⇒ None ⇒
    the row reports its fault. Fail-safe direction is the same as every other
    stay-down gate in this module: an inability to read either key reads as NO
    EVIDENCE. NEVER raises.
    """
    record = _operator_down_verdict(deliberately_down_fn)
    if record is None:
        return None
    if not any(_stay_down_witness_current(name, now=now) for name in witnesses):
        return None
    return _operator_down_label(record)


def _pause_covering_unit(label):
    """The recorded pause that parked the unit a stream calls ``label``.

    Streams name a unit by its unit NAME (``workers.json``) or by
    ``host:port``; the overlay entry lists the unit names it stopped in
    ``units``. Name first, then the host part.
    """
    from . import node_pauses
    label = str(label)
    for host, entry in (node_pauses.load().get("pauses") or {}).items():
        if isinstance(entry, dict) and label in (entry.get("units") or []):
            return dict(entry, host=host)
    return node_pauses.covering(label.rsplit(":", 1)[0])


def _pause_covered_reasons(hosts, covering_fn=None):
    """A recorded pause holding ALL of ``hosts`` — a skip with its reason.

    2.23.0 release finding (t_075ed406 defect 4): a node paused ON PURPOSE
    (``hscc node pause`` → the ``node_pauses`` overlay) really stops that
    node's units, and streams like ``workers.json`` truthfully say
    ``ok: false``. A ``hscc verify`` that calls an operator's recorded
    pause a FAILURE trains the operator to ignore ``hscc verify`` — the
    exact anti-pattern the autodown/stay-down excuses above exist for. A
    pause READS as a skip carrying its recorded reason; a host that is
    down with NO recorded pause stays a failure. Any inability to read the
    overlay is NO EVIDENCE ⇒ None ⇒ the fault is reported as before.
    """
    if covering_fn is None:
        from . import node_pauses
        covering_fn = node_pauses.covering
    parts = []
    for h in hosts:
        try:
            entry = covering_fn(h)
        except Exception:
            return None
        if not isinstance(entry, dict):
            return None
        reason = entry.get("reason")
        h = entry.get("host") or h
        parts.append(f"{h}: {reason.strip()}"
                     if isinstance(reason, str) and reason.strip()
                     else f"{h}: pause recorded without a reason")
    return "; ".join(parts) if parts else None


def _live_stream_intervals():
    """Return the live daemon's per-stream check cadence (stream -> seconds).

    Reads ``daemon_ops.PERIODIC_INTERVALS`` — the single source of truth the
    daemon actually runs on. Purely defensive: if the import ever fails, return
    an empty map so staleness falls back to the flat ``max_age_s`` window
    (identical to the pre-fix behaviour, no worse). Never raises.
    """
    try:
        from .daemon_ops import PERIODIC_INTERVALS
        return dict(PERIODIC_INTERVALS)
    except Exception:
        return {}


def _declared_worst_cases():
    """Return the live streams' declared worst-case tick durations
    (stream -> seconds), read from ``daemon_ops.declared_worst_cases()``.

    A declared DURATION is orthogonal to a cadence interval: the interval
    says how often a stream wakes, the duration says how long one legal
    tick may run before it re-stamps (AUDIT gateway-leak F5 — the
    drain+kickstart+verify sequence spends ~690 s before its tail stamp).
    Purely defensive like ``_live_stream_intervals``: if the read ever
    fails, return an empty map and every stream keeps the plain
    cadence-based limit (the pre-F5 behaviour). Never raises.
    """
    try:
        from .daemon_ops import declared_worst_cases
        return dict(declared_worst_cases())
    except Exception:
        return {}


def _json_shape_name(value):
    """Short, stable name for a JSON value's shape, used when a state file is
    reported as ``unrecognized schema`` (GAP-F-1): the operator should see
    ``list`` / ``str`` / ``int`` / ``float`` / ``bool`` / ``null``, not a dump
    of the file's contents (a ledger can hold 8 days of samples)."""
    if value is None:
        return "null"
    if isinstance(value, list):
        return f"list len={len(value)}"
    if isinstance(value, bool):
        return "bool"
    return type(value).__name__


#: State-dir files that are NOT periodic daemon streams, by file stem
#: (t_a3636f8f). They ride the SAME exclusion code path as the cron-watcher
#: stamps (see :func:`_watcher_stream_names`), because the freshness sweep
#: judges a stream — it asks "did this refresh inside ~2 of its own ticks?" —
#: and a record a writer refreshes on some other schedule is not stale for
#: sitting still, it is a record doing its job. Four writers live in the state
#: dir today:
#:
#: * ``proxy_launch`` — the proxy's recorded start argv
#:   (``health.PROXY_LAUNCH_STREAM``, written by ``record_proxy_launch_argv``).
#:   Written ONCE PER PROXY START as a durable replay seed, so a proxy that
#:   started cleanly six days ago carries a six-day-old record forever: under
#:   the 600 s window the row read ``ok=False`` on a fleet whose proxy was
#:   healthy. Judging a replay seed for freshness would also be self-defeating
#:   — nothing about a start is refreshed, and nothing should be.
#: * ``kmon_orch_tokens`` / ``kmon_orch_tokens_v2`` — the cards-monitor token
#:   LEDGER (``kanban_live.LEDGER_PATH``). A ledger is a top-level JSON LIST of
#:   samples, so it never had a schema this check could read; GAP-F-1 reported
#:   it as ``unrecognized schema``, which held the whole row UNVERIFIED
#:   (``ok=None``) on every healthy fleet. It is a known ledger, not an unknown
#:   shape, so it is skipped BY NAME and says nothing.
#: * ``kanban_paused`` — the paused-board POLICY document
#:   (``kanban_pause.PAUSED_FILENAME``, written by ``save_state`` on operator
#:   ``pause``/``resume`` and by ``enforce`` when a hold re-blocks a card).
#:   Literally ``{}`` when nothing is paused: a policy written on operator
#:   action has no ticks, and GAP-F-2 was right to refuse to call ``{}``
#:   healthy — the fix is that the freshness sweep has no business judging it
#:   either. Its liveness is ALREADY a real stream two doors down:
#:   ``kanban_enforce`` (``kanban_pause.enforce_tick`` stamps it through
#:   ``state.write_state`` on EVERY 60 s tick, deliberately-idle included),
#:   and this sweep judges that stream like any other — so the pause feature
#:   is covered HERE as a stream, while the policy document's own content is
#:   judged directly by ``kanban_pause.doctor_check``, which reads the
#:   document and calls a paused entry without a cards list incoherent.
#:   Stamping the document itself is the option the FEATURE already rejected
#:   (``kanban_pause.STREAM_NAME``: the document's non-``_`` keys are
#:   enumerated as BOARD NAMES, so an ``ok`` key would read as a paused board
#:   named "ok", and a second full-document writer on a CLI-owned file is the
#:   t_fa9a2faf collision shape).
#: * ``reasoning_policy`` — the template's reasoning-tier CONFIG SNAPSHOT
#:   (``cluster_template._apply_reasoning_declaration`` writing
#:   ``{template, tiers}`` at ``hscc template apply``, only when it differs).
#:   One write per template apply, idempotent between applies, so an
#:   unchanged template is a months-old file by design: a stream contract
#:   would stamp an ``ok`` nobody asserts (GAP-F-2 again) or a timestamp the
#:   freshness math would call stale on a healthy fleet — the exact
#:   proxy_launch false red above. What needs the policy reads it directly
#:   and always: ``generator.load_reasoning_policy`` at role generate and the
#:   ``reasoning-sync`` report at apply.
#:
#: Names are literal, not derived from the writers, and
#: ``tests/test_verify_state_schema.py`` pins that the CURRENT ledger path, the
#: current proxy-launch stream name, the pause document's name and the current
#: reasoning-policy path are ALL in this set — a rename that forgets to add the
#: new name fails there instead of re-opening the false red.
_NON_STREAM_STATE_NAMES = frozenset({
    "proxy_launch",
    "kmon_orch_tokens",
    "kmon_orch_tokens_v2",
    "kanban_paused",
    "reasoning_policy",
})


def _watcher_stream_names():
    """Stamp names owned by the cron watchers (GAP-B-4), as a set.

    Their liveness verdict belongs to the doctor row
    (``cron_watchers.doctor_check``), NOT to ``check_daemon_streams``: the
    daily dep-watcher would be RED under the flat 600 s window 23 h of every
    day, and a dead watcher must warn rather than fail the cluster smoke test.
    Kept in sync with the cadence map above by the same import-defence rule —
    an unavailable module means no exclusions, which only restores the
    pre-GAP-B-4 behaviour for streams that did not exist before it.
    """
    try:
        from .cron_watchers import STREAMS
        return set(STREAMS)
    except Exception:
        return set()


def _non_stream_state_names():
    """Every state-dir stem this sweep has NO business judging, as a set.

    One list, one predicate, one code path (t_a3636f8f): the cron-watcher
    stamps (:func:`_watcher_stream_names`) plus the launch records and ledgers
    of :data:`_NON_STREAM_STATE_NAMES`.
    """
    return _watcher_stream_names() | _NON_STREAM_STATE_NAMES


def check_daemon_streams(state_dir=None, max_age_s=None, stream_intervals=None,
                         covering_fn=None,
                         stream_worst_cases=None):
    """Check all daemon state files are healthy and recent.

    OK if every *.json has ok==True and last_check within max_age_s of now,
    EXCEPT streams that are deliberately down by an intentional autodown.

    SCHEMA TOLERANCE (GAP-F-1). The state dir is shared with non-stream
    writers, so no file shape may ever crash this check or abort the loop: a
    non-dict JSON file is reported ``unrecognized schema`` and skipped. Known
    non-stream writers are excluded BEFORE the sweep and are not reported at
    all — the cron-watcher stamps (verdict belongs to the doctor row) and the
    launch records / token ledgers of :data:`_NON_STREAM_STATE_NAMES` (t_a3636f8f).
    A file that is a dict but carries neither ``ok`` nor
    ``last_check``/``timestamp`` asserts nothing, so it is reported
    ``not-checked`` and the row goes UNVERIFIED (``ok=None``), never green
    (GAP-F-2 — an aggregate that asserts nothing must not claim health).

    An intentional, operator-configured teardown is not a fault: while the
    whole serving layer is down by design, the serving streams (watchdog, dgx,
    gateway, proxy, workers) truthfully report ``ok: False`` because the models
    really are stopped. A health command that reads RED during normal operation
    would train the operator to ignore it — and a scheduled check would page
    for nothing. So a stream whose data carries its own ``intentional ==
    "autodown"`` marker, AND an intentional autodown is confirmed in effect
    (``classify() == expected_down``), is treated as a NON-failing "expected"
    state that still tells the truth: the detail names the intentional autodown
    so ``hscc verify``'s human output says the cluster is intentionally down
    rather than silently claiming everything is normal.

    Genuine failures are NOT blanket-suppressed: any ``ok is False`` stream
    WITHOUT the intentional marker (or outside a confirmed intentional window)
    still fails — the intended negative control.

    A second, INDEPENDENT excuse covers the deliberate `hscc cluster down`
    (t_97f2b38c, see :func:`_operator_down_verdict`): a stream that carries its
    own ``intentional == "operator_down"`` marker AND is confirmed by the
    durable stay-down record is excused the same way — non-failing, and named in
    the detail as ``fleet deliberately down (<reason>)`` so the operator sees
    the instruction rather than a fault. Same two-key agreement, different
    evidence: the window branch above still wins (it is judged first), and a
    stream that cannot explain itself stays a fault.

    Staleness is per-stream, keyed off the stream's OWN cadence
    (``daemon_ops.PERIODIC_INTERVALS`` — the live loop's source of truth), not
    one flat window. A stream that only checks every 900s (nas) must not be
    flagged stale by a 600s flat window — that was the "cries wolf on a healthy
    cluster" bug (verify.py:206 max_age_s=600 < daemon_ops.py nas:900). Each
    stream's limit is ``max(max_age_s, 2*interval + JITTER)``, so slow streams
    get room for real jitter while fast streams stay tight and any genuinely
    dead stream is still caught within ~2 missed ticks. ``stream_intervals``
    is injectable for tests; defaulting to the live cadence.

    WARN channel (AUDIT t_f73d5f21 F2). ``ok`` is a boolean contract — there
    is no third state a stream may put in it (a string sails past the
    ``ok is False`` sweep unnoticed). A stream that is healthy but wants to
    NAME a degradation therefore rides the repo's established warn shape (the
    cron-watcher and proxy-router rows do the same): ``ok: True`` plus a
    top-level detail field whose value starts with ``"WARN: "``. This sweep
    composes its own detail from the files, so without a channel those
    episodes would be visible nowhere; every judged file is scanned for such
    a field and each hit is named verbatim on EVERY verdict path, under the
    same law as ``aside`` above — a failure must never hide a named WARN, and
    a WARN never changes this row's ok (it is not a fault).

    A stream may also DECLARE a worst-case tick duration
    (``daemon_ops.declared_worst_cases()`` — AUDIT gateway-leak F5). A cadence
    bounds when a stamp is MISSING; a duration bounds how long a stamp may
    legitimately age while the stream is INSIDE one legal tick. The limit
    grows to ``declared + JITTER`` for declaring streams (gateway_leak
    declares 690 s: drain 600 + kickstart 30 + restart-verify 60, all before
    its tail stamp — the guard used to read stale mid-drain). The cadence
    arms still decide: a declaration only ever WIDENS a limit, and a stream
    that declares nothing is judged exactly as before.
    """
    if state_dir is None:
        state_dir = os.path.expanduser("~/.hscc/state")
    else:
        state_dir = os.path.expanduser(state_dir)

    if max_age_s is None:
        max_age_s = 600
    if stream_intervals is None:
        stream_intervals = _live_stream_intervals()
    if stream_worst_cases is None:
        stream_worst_cases = _declared_worst_cases()
    # Non-stream files are excluded here, before the count, so the healthy
    # total stays "streams the daemon owns": cron-watcher stamps are judged by
    # the doctor row, and launch records / token ledgers refresh on a schedule
    # of their own and are not streams at all. See _non_stream_state_names().
    excluded_streams = _non_stream_state_names()

    # How long each stream may stay silent before it is "stale": at least the
    # caller's flat window, but never less than ~2 full check cycles — so a
    # healthy slow stream (nas: 900s) is never flagged stale between ticks,
    # while a genuinely dead one (more than ~2 missed ticks) still is.
    _JITTER_S = 90
    _EXTRA_CYCLES = 2

    def _limit_for(stream):
        interval = stream_intervals.get(stream)
        limit = max_age_s
        if interval:
            limit = max(limit, _EXTRA_CYCLES * interval + _JITTER_S)
        declared = stream_worst_cases.get(stream)
        if (isinstance(declared, (int, float))
                and not isinstance(declared, bool) and declared > 0):
            # A declared DURATION never doubles (that is the cadence arm's
            # "2 missed ticks" law — a duration has no missed-tick notion:
            # one full worst-case tick is a COMPLETE tick, not a missed
            # one). One jitter margin covers the read racing the tick's
            # tail write; the cadence arms stay in the max, so a stream
            # whose declaration under-cuts its own cadence cannot
            # TIGHTEN below the cadence rule.
            limit = max(limit, declared + _JITTER_S)
        return limit

    try:
        if not os.path.isdir(state_dir):
            return {"name": "daemon_streams", "ok": True, "detail": "skipped: state dir not found"}
        entries = os.listdir(state_dir)
    except OSError as exc:
        return {"name": "daemon_streams", "ok": True, "detail": f"skipped: {exc}"}

    json_files = [e for e in entries if e.endswith(".json")]
    # One predicate for every exclusion (t_a3636f8f): a file this sweep must not
    # judge at all is dropped here, so it is never counted, never checked, and
    # never reported. Judging a watcher stamp or a once-per-start record under
    # the flat 600 s window is the "cries wolf on a healthy cluster" class: the
    # file is exactly as old as it should be and the row says otherwise.
    excluded_files = [f for f in json_files if f[:-5] in excluded_streams]
    json_files = [f for f in json_files if f[:-5] not in excluded_streams]
    if not json_files:
        if excluded_files:
            return {"name": "daemon_streams", "ok": True,
                    "detail": "no daemon stream files yet "
                              f"({len(excluded_files)} non-stream file(s) excluded "
                              "— watcher stamps are judged by the 'cron watchers' "
                              "check)"}
        return {"name": "daemon_streams", "ok": True, "detail": "no state files found"}

    now = datetime.now(timezone.utc)
    issues = []
    expected = []
    expected_operator = []  # t_97f2b38c: excused by the stay-down record
    expected_pause = []     # t_075ed406: skipped by a recorded node pause
    unchecked = []      # GAP-F-2: dict-shaped but nothing assertable
    unrecognized = []   # GAP-F-1: non-dict JSON (e.g. the cards-monitor ledger)
    warned = []         # F2: named "WARN: " details carried by judged stamps
    checked = 0
    window_verdict = _intentional_window_verdict()
    window_label = (_intentional_window_label(window_verdict)
                    if window_verdict else None)
    # The parallel excuse for a deliberate `cluster down` (see
    # _operator_down_verdict): its OWN evidence, read once per pass like the
    # window verdict above, never merged with it.
    operator_record = _operator_down_verdict()
    operator_label = (_operator_down_label(operator_record)
                      if operator_record else None)

    for fn in sorted(json_files):
        filepath = os.path.join(state_dir, fn)
        try:
            with open(filepath, "r") as f:
                data = json.load(f)
        except (OSError, IOError, json.JSONDecodeError):
            issues.append(f"{fn}: unreadable")
            continue

        # GAP-F-1 (schema tolerance). A KNOWN non-stream file is already gone —
        # the token ledgers are skipped by name upstream (see
        # _NON_STREAM_STATE_NAMES). This arm is what remains: a shape this check
        # has never seen, from a writer it does not know. Such a file used to be
        # fatal: ``data.get("ok")`` on a top-level JSON LIST died with
        # AttributeError — which did not just fail the row, it killed the ENTIRE
        # verify table (every later check, incl. the served-profile endpoint
        # guard, never ran and `verify --json` printed nothing). An unknown
        # shape is named and skipped: never crashed on, never silently counted
        # as healthy, and never aborts the loop.
        if not isinstance(data, dict):
            unrecognized.append(
                f"{fn}: unrecognized schema ({_json_shape_name(data)})")
            continue

        ok = data.get("ok")
        has_ts = bool(data.get("last_check") or data.get("timestamp"))
        if ok is None and not has_ts:
            # GAP-F-2 (assert-nothing is not green). Live shapes this used to
            # wave through as "healthy" while asserting nothing at all:
            # orch_waker.json (stopgap {last,pending,sent}), kanban_paused.json
            # ({}), reasoning_policy.json (config snapshot). Of those, the two
            # non-stream writers are now excluded BY NAME upstream (see
            # _NON_STREAM_STATE_NAMES, t_a889dbee) — this arm is what GAP-F-2
            # was for and stays exactly that: a dict nobody has declared a
            # non-stream that still asserts nothing. No `ok`, no
            # timestamp ⇒ nothing here is verifiable ⇒ the row goes
            # UNVERIFIED (ok=None) and names the file — "could not check
            # this", never a false green.
            unchecked.append(f"{fn}: not-checked (no ok/timestamp)")
            continue

        checked += 1
        # F2 WARN channel (see docstring): a healthy stamp may NAME its
        # degradation in a "WARN:"-prefixed top-level field — collect it
        # verbatim regardless of this file's own verdict, so a real failure
        # elsewhere never hides it and a WARN never becomes a fault.
        warned.extend(f"{fn}: {val}" for val in data.values()
                      if isinstance(val, str) and val.startswith("WARN: "))
        if ok is False:
            # A stream is excused ONLY when an intentional autodown window is
            # in effect (down by design or waking) AND the stream itself says
            # it is unhealthy because of the intentional transition. Either
            # condition missing ⇒ genuine failure.
            if (window_verdict and data.get("intentional") == "autodown"):
                reason = data.get("message") or data.get("reason") or "autodown"
                expected.append(f"{fn}: {window_label} ({reason})")
                # fall through to the recency check below — stale is still stale
            elif (operator_label
                    and data.get("intentional") == "operator_down"):
                # The deliberate-down excuse, judged AFTER the window branch so
                # an autodown-tagged stream in an autodown window keeps its
                # wording (D2: two independent reasons, never merged). Same
                # two-key agreement as above — this stream's OWN marker AND the
                # durable record — so a stream that does not explain itself is
                # still a fault. The label already names the record's reason, so
                # this line carries no second parenthetical.
                expected_operator.append(f"{fn}: {operator_label}")
                # fall through to the recency check below — stale is still stale
            elif (isinstance(data.get("paused"), list) and data["paused"]
                  and not [d for d in (data.get("down") or [])
                           if d not in set(data["paused"])]):
                # PAUSE-VERIFY (t_075ed406 defect 4): the stream's OWN
                # ``paused`` list already names the units a recorded pause
                # left down. When EVERY down unit is such a unit, a pause
                # the overlay still CONFIRMS reads as a skipped stream with
                # its recorded reason — a stale/paused-in-the-meantime
                # stream (overlay no longer covering) stays a real failure.
                why = _pause_covered_reasons(
                    sorted({str(lbl) for lbl in data["paused"]}),
                    covering_fn or _pause_covering_unit)
                if why:
                    expected_pause.append(
                        f"{fn}: skipped — node(s) paused ({why})")
                    # fall through to the recency check — stale is still stale
                else:
                    issues.append(f"{fn}: ok=False")
            else:
                issues.append(f"{fn}: ok=False")

        # Check recency via last_check or timestamp (applies to ALL streams,
        # intentional or not — an intentionally-down stream still must publish
        # fresh state every tick; silence there is a real fault).
        ts_str = data.get("last_check") or data.get("timestamp")
        if ts_str:
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if now - ts > timedelta(seconds=_limit_for(fn[:-5])):
                    issues.append(f"{fn}: stale ({ts_str})")
            except (ValueError, TypeError):
                issues.append(f"{fn}: unparseable timestamp ({ts_str})")

    # Everything this check could NOT assert anything about (bad shape or no
    # ok/timestamp) is surfaced by name on EVERY verdict path, so a real
    # failure can never hide the un-verifiable files and vice versa.
    aside = "; ".join(unrecognized + unchecked)
    # F2: named WARNs ride EVERY path — never dropped, never a fault.
    warn_note = "; ".join(warned)

    # Both excuses render through the SAME convention — "<label>: <the streams it
    # covers>" — and are joined, because a fleet can genuinely mix them: the
    # proxy's stay-down gate sits above its own autodown tagging (health.py), so
    # one tick of an idle teardown can tag proxy operator_down while the other
    # streams are tagged autodown. With only autodown streams this string is
    # exactly what the check produced before this second excuse existed.
    notes = []
    if expected:
        notes.append(f"{window_label}: {'; '.join(expected)}")
    if expected_operator:
        notes.append(f"{operator_label}: {'; '.join(expected_operator)}")
    if expected_pause:
        # A pause is not an excuse for a stream that does not explain itself:
        # only streams whose OWN paused list + the overlay agree get here.
        notes.append("; ".join(expected_pause))
    expected_note = "; ".join(notes)
    excused = len(expected) + len(expected_operator) + len(expected_pause)

    if issues:
        detail = "; ".join(issues)
        if expected_note:
            detail = f"{expected_note}; REAL FAILURES: {detail}"
        if aside:
            detail = f"{detail}; {aside}"
        if warn_note:
            detail = f"{detail}; {warn_note}"
        return {"name": "daemon_streams", "ok": False, "detail": detail}

    # Nothing failed. But a file this check could not assert anything about
    # makes the row UNVERIFIED (ok=None — run_all's established vocabulary:
    # "could not check this" is not "this is broken" and not "all green").
    partial = bool(unchecked or unrecognized)
    head = (f"checked={checked} healthy" if partial
            else f"all {len(json_files)} streams healthy")
    if expected_note:
        return {
            "name": "daemon_streams", "ok": None if partial else True,
            "detail": (f"ok={checked - excused} healthy, {expected_note}"
                       + (f"; {aside}" if aside else "")
                       + (f"; {warn_note}" if warn_note else "")),
        }
    if partial:
        return {"name": "daemon_streams", "ok": None,
                "detail": f"{head}; {aside}"
                          + (f"; {warn_note}" if warn_note else "")}
    if warn_note:
        # Healthy row, named WARN(s): ok stays True — a WARN is the
        # stream telling the truth while healthy, not a fault (F2 law).
        return {"name": "daemon_streams", "ok": True,
                "detail": f"{head}; {warn_note}"}

    return {"name": "daemon_streams", "ok": True, "detail": head}


def check_stream_silence_visibility(state_dir=None, now=None):
    """Informational row: last completed model call per running session.

    t_291ced43 (incident 2026-11-05). This is deliberately NOT part of the
    daemon-streams pass/fail set: a silent stream is a WARN + operator notify,
    never a failed verify gate. ``○`` means the session had no completion
    signal (unknown), not that it is healthy or broken. Reads only the daemon's
    own ``stream_silence.json``; no live hermes/board/log access here.
    """
    from .stream_silence import stream_silence_row
    return stream_silence_row(state_dir=state_dir, now=now)


def check_proxy(url=None, timeout=None):
    """Check that the local proxy responds with a non-empty model list.

    GETs the URL; OK if HTTP 200 and body has a non-empty 'data' list.

    NON-failing during an intentional autodown: when the whole serving layer
    is in an intentional window — either torn down by operator config
    (``classify() == expected_down``) or waking (``classify() == "waking"``,
    models still loading) — the LiteLLM proxy is part of the (down / coming
    up) serving layer and truthfully lists no models yet; that is the expected
    state, not a fault. So, mirroring ``check_daemon_streams``
    (verify.py:198-252), the result is then a NON-failing report that names
    the window, rather than a RED "no models" that would train operators to
    ignore it during a normal power-save or wake.

    Genuine proxy failures are NOT blanket-suppressed: the gate key is the
    SINGLE intentional decision table ``autodown.classify()`` restricted to the
    intentional window (``expected_down``/``waking``, verify.py:126). With no
    intentional block — or while the layer should be up (``should_be_up``) —
    the proxy check behaves exactly as before and a
    broken/unreachable/proxy-with-no-models still fails. We cannot distinguish
    "no models because the fleet is intentionally down/waking" from "proxy is
    genuinely broken" inside that window (they are indistinguishable at the
    HTTP layer, and the proxy is SUPPOSED to be down), so the safe reading
    while in the intentional window is to not report a fault; any real proxy
    problem surfaces as soon as the wake completes.

    NON-failing during a deliberate `hscc cluster down` as well (t_374d7363),
    with the SAME two-key agreement this module's stream reader uses: this
    stream's own CURRENT ``intentional == "operator_down"`` stamp (written by the
    daemon's own proxy supervisor, which stands this process down while the
    record stands) AND post_boot's durable stay-down record. The counter-argument
    — "a proxy the operator started by hand should still be checked" — is already
    settled by that supervisor: ``health.check_proxy`` explicitly does not repair,
    reap or health-check a hand-started proxy while the record stands, so verify
    would be the lone surface contradicting a trade-off the fleet took on
    purpose. Either key missing or stale ⇒ the probe runs and the row fails
    exactly as before.
    """
    if url is None:
        url = "http://localhost:4000/v1/models"
    if timeout is None:
        timeout = 4

    window_verdict = _intentional_window_verdict()
    if window_verdict:
        window_label = _intentional_window_label(window_verdict)
        return {"name": "proxy", "ok": True,
                "detail": f"{window_label}: serving layer not serving "
                          f"models, none expected"}

    # STAY-DOWN (t_374d7363): the deliberate `cluster down` half of the excuse
    # the window above already grants, judged AFTER it so the autodown wording
    # stays first and byte-identical. A manual down stops the model containers
    # on the DGX nodes (`sparkrun stop --all`) and never touches this proxy,
    # which is a local process on the daemon host — so it SURVIVES the down,
    # its discovery sweep prunes the dead backends, and it answers 200 with
    # `{"data": []}`: the "no models in data list" failure below, for as long as
    # the record stands. Two keys, same shape as check_daemon_streams: the
    # stream that supervises THIS PROCESS (health.check_proxy's own stay-down
    # gate) currently stamped `operator_down`, AND the durable record.
    stay_down = _stay_down_probe_verdict(("proxy",))
    if stay_down:
        return {"name": "proxy", "ok": True,
                "detail": f"{stay_down}: serving layer not serving "
                          f"models, none expected"}

    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return {"name": "proxy", "ok": False, "detail": f"HTTP {resp.status}"}
            body = json.loads(resp.read().decode())
            data = body.get("data", [])
            if not data:
                return {"name": "proxy", "ok": False, "detail": "no models in data list"}
            return {"name": "proxy", "ok": True, "detail": f"{len(data)} models available"}
    except urllib.error.HTTPError as exc:
        return {"name": "proxy", "ok": False, "detail": f"HTTP {exc.code}: {exc.reason}"}
    except urllib.error.URLError as exc:
        return {"name": "proxy", "ok": False, "detail": f"connection error: {exc.reason}"}
    except json.JSONDecodeError:
        return {"name": "proxy", "ok": False, "detail": "response is not valid JSON"}
    except Exception as exc:
        return {"name": "proxy", "ok": False, "detail": str(exc)}


def check_proxy_router_settings(proxy_config=None, litellm_config=None):
    """WARN-level drift check: live litellm_config carries proxy.yaml's router intent.

    Pure-read comparison of ``~/.config/sparkrun/proxy.yaml`` (what the
    operator asked for: ``gateways.litellm.router_settings`` — falling back to
    the top-level duplicate only on the 0.3.10 rollback line — plus
    ``gateways.litellm.balancing: least-in-flight``) against the generated
    ``~/.cache/sparkrun/proxy/litellm_config.yaml`` (what the proxy actually
    runs). All logic lives in :mod:`hscc_daemon.proxy_router`, which mirrors
    sparkrun's own emission rules.

    This is the post-bump tripwire for the fork-branch failure (see
    :mod:`hscc_daemon.dep_bump_guard`): a sparkrun bump that checks out
    upstream main instead of rebasing ``feat/proxy-least-in-flight-041`` drops
    the ``router_settings`` passthrough and the least-in-flight balancer
    with NO error anywhere. The proxy keeps serving; routing silently
    reverts. This check is what makes that visible.

    Operator rule encoded here: WARN, never fail. Drift reports ``ok: True``
    with a ``WARN:``-prefixed detail (never trains operators to ignore a
    red proxy verdict over a soft policy mismatch); ``ok: None`` only when
    the inputs cannot be read at all. Never writes anything, never restarts.
    """
    from . import proxy_router
    res = proxy_router.router_drift(
        proxy_config=proxy_config, litellm_config=litellm_config)
    ok = None if res["status"] == "unverified" else True
    return {"name": "proxy_router_settings", "ok": ok, "detail": res["detail"]}


def check_config_wiring(config=None):
    """Check config.yaml has required HSCC wiring.

    Requires: multiplex_profiles truthy, kanban.max_in_progress is int,
    toolsets contains 'hscc-cluster'.
    """
    if config is None:
        config = os.path.expanduser("~/.hermes/config.yaml")
    else:
        config = os.path.expanduser(config)

    try:
        if yaml is None:
            return {"name": "config_wiring", "ok": True, "detail": "skipped: pyyaml not installed"}
        if not os.path.isfile(config):
            return {"name": "config_wiring", "ok": True, "detail": "skipped: config not found"}
        with open(config, "r") as f:
            cfg = yaml.safe_load(f)
    except (OSError, IOError):
        return {"name": "config_wiring", "ok": True, "detail": "skipped: cannot read config"}

    if cfg is None:
        return {"name": "config_wiring", "ok": True, "detail": "skipped: empty config"}

    missing = []

    # v0.23.0 may keep the flag top-level or move it under `gateway:` (the
    # migration pops the top-level key); accept either shape, matching
    # hermes_cli/gateway_multiplex_mode.py.
    if not (cfg.get("multiplex_profiles")
            or (cfg.get("gateway") or {}).get("multiplex_profiles")):
        missing.append("multiplex_profiles")

    kanban = cfg.get("kanban", {})
    if not isinstance(kanban, dict) or not isinstance(kanban.get("max_in_progress"), int):
        missing.append("kanban.max_in_progress")

    # toolsets can be a list or a JSON-encoded string
    toolsets = cfg.get("toolsets", [])
    if isinstance(toolsets, str):
        try:
            toolsets = json.loads(toolsets)
        except (json.JSONDecodeError, TypeError):
            toolsets = []
    if isinstance(toolsets, list) and "hscc-cluster" not in toolsets:
        missing.append("toolsets: hscc-cluster")

    if missing:
        return {"name": "config_wiring", "ok": False, "detail": f"missing: {', '.join(missing)}"}

    return {"name": "config_wiring", "ok": True, "detail": "all wiring checks passed"}


def _iter_keys(node, key="base_url", _path=""):
    """Yield ``(key_path, value)`` for every value stored under ``key``.

    Walks nested dicts and lists so a base_url is found whether it lives under
    ``model``, an ``auxiliary`` subsection (e.g. ``auxiliary.compression``),
    a ``compact``/``strong`` block, a fallback chain, or any other placement.
    ``key_path`` is a dotted path (e.g. ``model.base_url``) so a finding can
    name exactly which key in a profile is wrong.
    """
    if isinstance(node, dict):
        for k, v in node.items():
            kp = ("%s.%s" % (_path, k)) if _path else str(k)
            if k == key:
                yield kp, v
            else:
                yield from _iter_keys(v, key, kp)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_keys(item, key, _path)


def _origin(url):
    """``(scheme, host, port)`` for a url, or None if unparseable.

    Path is ignored, so a profile's trailing ``/v1`` never matters — the
    origin (scheme+host+port) is what must match a served endpoint. Port is
    defaulted to the scheme's well-known port when absent.
    """
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            return None
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme.lower() == "https" else 80
        return (parsed.scheme.lower(), parsed.hostname.lower(), port)
    except (ValueError, AttributeError, TypeError):
        return None


def _collect_profile_urls(profiles_dir):
    """Map ``{profile_name: [base_url, ...]}`` from every config.yaml.

    Returns None when the profiles dir is missing/unreadable (caller reports
    skipped). Profiles without a config.yaml or with no base_urls contribute
    nothing. Unreadable YAML is skipped rather than flagged — the point of the
    check is to catch a WRONG endpoint, not to police config syntax.
    """
    if yaml is None:
        return {}
    if not os.path.isdir(profiles_dir):
        return None
    try:
        entries = list(os.scandir(profiles_dir))
    except OSError:
        return None
    out = {}
    for entry in entries:
        if not entry.is_dir():
            continue
        cfg = os.path.join(entry.path, "config.yaml")
        if not os.path.isfile(cfg):
            continue
        try:
            data = yaml.safe_load(open(cfg))
        except Exception:
            continue
        items = [(kp, u.strip()) for kp, u in _iter_keys(data, "base_url")
                 if isinstance(u, str) and u.strip()]
        if items:
            out[entry.name] = items
    return out


def check_profile_endpoints(serving_path=None, profiles_dir=None,
                            proxy_base=None, loopback_hosts=None):
    """Check every profile base_url points at an endpoint the fleet actually serves.

    A profile's ``base_url`` must resolve to an origin (scheme+host+port) the
    cluster actually serves:
      * the **orchestrator endpoint**, derived from ``~/.hscc/serving.json``
        (nodes[0] of the first orchestrator unit + the serving port →
        ``http://<head>:<port>[/v1]``);
      * the **worker proxy** (the LiteLLM proxy, default
        ``http://localhost:4000``);
      * an explicitly allow-listed **loopback** host for local tooling
        (defaults ``localhost``, ``127.0.0.1``, ``::1`` — any port).

    Any other base_url is a red flag — most commonly a stale pointer to a host
    the cluster no longer serves (e.g. every orchestrator profile left pointing
    at a dead ``10.0.0.x`` placeholder after the orchestrator moved). This is
    the guard that would have caught that whole-class regression before it
    silently broke every orchestrator-routed profile.

    Each finding reports the profile name, the dotted key path, and the value
    (e.g. ``orch-01: model.base_url http://10.99.99.99:8000/v1 not in serving
    endpoints``). Comparison is by origin, so trailing ``/v1`` or any other
    path on a profile's base_url is ignored. Never raises. ``ok`` is None
    (unverified, not pass/fail) when the orchestrator endpoint cannot be
    derived because serving.json is missing/unparseable or has no orchestrator
    unit.
    """
    if _serving is None:
        return {"name": "profile_endpoints", "ok": None,
                "detail": "unverified: serving module unavailable"}

    if serving_path is None:
        serving_path = _serving.SERVING_JSON
    else:
        serving_path = os.path.expanduser(serving_path)

    if profiles_dir is None:
        profiles_dir = _serving.PROFILES_DIR
    else:
        profiles_dir = os.path.expanduser(profiles_dir)

    proxy_base = proxy_base or "http://localhost:4000"
    loopback_hosts = loopback_hosts or {"localhost", "127.0.0.1", "::1"}

    serving_data = _serving.load_serving(serving_path)
    if serving_data is None:
        return {"name": "profile_endpoints", "ok": None,
                "detail": "unverified: serving.json missing/unparseable — "
                          "cannot derive orchestrator endpoint"}

    orch_ep = _serving.orchestrator_endpoint(serving_data)
    # t_417610e6 pin: under a uniform_pool the node origin is a valid SERVING
    # address but never a valid HERMES ROUTE — every pool unit serves both
    # aliases behind the proxy, and the gateway host has no path to a node port.
    # So the orchestrator endpoint only joins the allowed set for a PINNED
    # fleet, where the role split is real and the node address is routable.
    # Leaving it in on a pool is what let a node-direct `auxiliary.*.base_url`
    # read as "served by the cluster" and pass this guard silently.
    pool = _serving.is_uniform_pool(serving_data)
    if not pool and not orch_ep:
        return {"name": "profile_endpoints", "ok": None,
                "detail": "unverified: no orchestrator unit in serving.json"}
    allowed = {_origin(proxy_base)}
    if not pool:
        allowed.add(_origin(orch_ep))

    by_profile = _collect_profile_urls(profiles_dir)
    if by_profile is None:
        return {"name": "profile_endpoints", "ok": True,
                "detail": "skipped: profiles dir not found"}

    issues = []
    checked = 0
    for prof, items in sorted(by_profile.items()):
        for key_path, url in items:
            checked += 1
            origin = _origin(url)
            if origin is None:
                issues.append(f"{prof}: {key_path} unparseable base_url {url!r}")
            elif origin in allowed or origin[1] in loopback_hosts:
                continue
            elif pool and origin == _origin(orch_ep):
                issues.append(
                    f"{prof}: {key_path} {url} is node-direct but the applied "
                    "fleet is a uniform_pool — hermes must route via the proxy; "
                    "a generator wrote this value (see enable_plugins "
                    "_node_direct_aux_url)")
            else:
                issues.append(
                    f"{prof}: {key_path} {url} not in serving endpoints")

    if issues:
        return {"name": "profile_endpoints", "ok": False,
                "detail": f"{len(issues)} offending url(s): " + "; ".join(issues)}

    return {"name": "profile_endpoints", "ok": True,
            "detail": f"all {checked} base_urls across {len(by_profile)} "
                      f"profiles served by cluster endpoints"}


# ── provider_routing: hermes talks ONLY to the proxy under uniform_pool ────

# The applied-template state path is resolved AT CALL TIME (not baked in at
# import) so the hscc_daemon/tests conftest ~/.hscc redirect — which patches
# os.path.expanduser for runtime-computed paths — keeps the check hermetic.
_APPLIED_TEMPLATE_STATE_REL = "~/.hscc/applied_template.json"

# Resolve the fleet's node address set through sparkrun's OWN host resolution
# (the sanctioned path — health.py runs the same `resolve_hosts(None, None,
# None, mgr, config.default_hosts)` under sparkrun's venv python). Pure host
# resolution: no ssh, no status collection, unlike _SPARKRUN_STATUS_SCRIPT.
# Returns [] when no default cluster resolves, so the caller reports
# "unverified", never a false pass. NEVER hand-parse template yaml or hardcode
# ranges — sparkrun owns the fleet.
_FLEET_HOSTS_SCRIPT = (
    "import json,sys\n"
    "from sparkrun.core.config import SparkrunConfig,get_config_root\n"
    "from sparkrun.core.cluster_manager import ClusterManager\n"
    "from sparkrun.core.hosts import resolve_hosts\n"
    "config=SparkrunConfig()\n"
    "mgr=ClusterManager(get_config_root())\n"
    "hosts=resolve_hosts(None,None,None,mgr,config.default_hosts)\n"
    "print(json.dumps(sorted(set(str(h) for h in (hosts or [])))))\n"
)

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", ""}


def _fleet_node_hosts(*, venv_python=None, run=None, timeout=25):
    """Fleet node hostnames from sparkrun's own host resolution.

    Returns ``(hosts, error)``: ``(set, None)`` on success (possibly an empty
    set when sparkrun reports no default cluster — the caller must treat that
    as UNVERIFIED, not "fleet is empty"); ``(None, reason)`` when the address
    set could not be obtained at all. The shell-out runs sparkrun's venv
    python (resolved PATH-independently via ``sparkrun_bin``, like health.py)
    with the pure ``_FLEET_HOSTS_SCRIPT`` — no ssh, no node contact.
    ``venv_python``/``run`` are injectable for tests.
    """
    if venv_python is None:
        venv_python = (_sparkrun_bin.sparkrun_venv_python()
                       if _sparkrun_bin is not None else None)
    if not venv_python:
        return None, "sparkrun venv python unavailable"

    def _default_runner(argv, timeout):
        import subprocess as _sp          # local import, like run_chat_roundtrip
        cp = _sp.run(argv, capture_output=True, text=True, timeout=timeout)
        return cp.returncode, cp.stdout

    if run is None and subprocess is None:
        return None, "subprocess unavailable"
    runner = run or _default_runner
    try:
        rc, out = runner([venv_python, "-c", _FLEET_HOSTS_SCRIPT], timeout)
    except Exception as exc:
        return None, f"sparkrun host resolution failed ({exc})"
    if rc != 0:
        return None, f"sparkrun host resolution exited {rc}"
    try:
        hosts = json.loads(out or "")
    except ValueError:
        return None, "sparkrun host resolution returned no JSON"
    if not isinstance(hosts, list):
        return None, "sparkrun host resolution returned a non-list"
    return {str(h) for h in hosts}, None


def _routing_candidate_urls(data):
    """Yield ``(key_path, url)`` base_urls the routing guard inspects.

    Covers every placement the card names — the top-level ``model`` block,
    ``providers[].base_url``, ``fallback_providers`` entries, and auxiliary
    model entries — by walking every ``base_url`` key wherever it is nested
    (the same walker check_profile_endpoints uses), then adding any string
    under a ``url``/``endpoint`` key inside a ``fallback_providers`` subtree
    (fallback chains store the address under either name across hermes
    versions). Key paths are dotted and de-duplicated per path.
    """
    seen = set()
    for kp, v in _iter_keys(data, "base_url"):
        if isinstance(v, str) and v.strip():
            seen.add((kp, v.strip()))
    for kp, fb in _iter_keys(data, "fallback_providers"):
        chains = fb if isinstance(fb, list) else [fb]
        for entry in chains:
            for sub, url in _iter_keys(entry, "url"):
                if isinstance(url, str) and url.strip():
                    seen.add((f"{kp}.{sub}" if sub else kp, url.strip()))
            for sub, url in _iter_keys(entry, "endpoint"):
                if isinstance(url, str) and url.strip():
                    seen.add((f"{kp}.{sub}" if sub else kp, url.strip()))
    return sorted(seen)


def check_provider_routing(config=None, profiles_dir=None,
                           applied_state_path=None, fleet_hosts=None,
                           venv_python=None, run=None, timeout=25):
    """Guard: under a uniform_pool template, NO hermes config may name a fleet
    node — hermes talks ONLY to the proxy (:4000); that is the whole point of
    hscc on a uniform pool.

    Fail path: while the APPLIED template is ``uniform_pool`` (read from
    ``~/.hscc/applied_template.json``, injectable via ``applied_state_path``),
    any base_url — in the root ``~/.hermes/config.yaml`` OR every
    ``~/.hermes/profiles/*/config.yaml`` — whose host is a FLEET NODE is a
    finding (covers model.base_url, providers[].base_url, fallback_providers
    and auxiliary model entries; see ``_routing_candidate_urls``). Loopback
    (localhost/127.0.0.1/::1) proxy URLs pass on any port.

    Skip/pass (documented): when the applied template is NOT uniform_pool
    (including an applied state predating the recorded flag) the direct-node
    form is legitimate and the check passes with ``skipped:`` in the detail.
    When the applied state or the fleet host set cannot be obtained the check
    is UNVERIFIED (ok=None) — "could not check" is not "broken" and, crucially,
    never a silent pass: this guard exists precisely because every apply used
    to re-infect a hand-fixed config.

    The fleet node address set comes from sparkrun's own host resolution
    (``_FLEET_HOSTS_SCRIPT`` under sparkrun's venv python — the sanctioned
    path, health.py's pattern), never from hand-parsed template yaml, hardcoded
    ranges, or ssh to nodes.

    PURE-READ: never writes or repairs any config, never restarts anything.
    Returns the standard {name, ok, detail} shape; never raises.
    """
    if yaml is None:
        return {"name": "provider_routing", "ok": None,
                "detail": "unverified: pyyaml not installed"}

    # ── 1. Is the uniform_pool invariant live? ────────────────────────────
    state_path = os.path.expanduser(
        applied_state_path or _APPLIED_TEMPLATE_STATE_REL)
    try:
        with open(state_path) as f:
            state = json.load(f)
    except FileNotFoundError:
        return {"name": "provider_routing", "ok": None,
                "detail": "unverified: no applied-template state "
                          f"({state_path}) — cannot tell if the pool invariant "
                          "applies"}
    except (json.JSONDecodeError, OSError) as exc:
        return {"name": "provider_routing", "ok": None,
                "detail": f"unverified: applied-template state unreadable ({exc})"}
    if not isinstance(state, dict) or not state.get("uniform_pool"):
        # Non-uniform (or pre-flag) template: direct node endpoints are
        # legitimate there — the role split is real and there may be no proxy.
        return {"name": "provider_routing", "ok": True,
                "detail": "skipped: applied template is not uniform_pool"
                          " — direct node endpoints are legitimate"}

    # ── 2. Fleet node addresses (sparkrun's own resolution) ───────────────
    if fleet_hosts is None:
        fleet_hosts, err = _fleet_node_hosts(venv_python=venv_python,
                                             run=run, timeout=timeout)
        if err:
            return {"name": "provider_routing", "ok": None,
                    "detail": f"unverified: {err}"}
    if not fleet_hosts:
        return {"name": "provider_routing", "ok": None,
                "detail": "unverified: sparkrun resolved no fleet hosts — "
                          "an empty node set is UNKNOWN, not empty (fail-closed)"}
    fleet_hosts = {str(h).strip().lower() for h in fleet_hosts}

    # ── 3. Scan root config + every profile config, pure-read ─────────────
    targets = []
    if config is None:
        targets.append(("root", os.path.expanduser("~/.hermes/config.yaml")))
    else:
        targets.append(("root", os.path.expanduser(config)))
    profiles_dir = profiles_dir if profiles_dir is not None else (
        _serving.PROFILES_DIR if _serving is not None
        else os.path.expanduser("~/.hermes/profiles"))
    profiles_dir = os.path.expanduser(profiles_dir)
    if os.path.isdir(profiles_dir):
        try:
            entries = sorted(os.scandir(profiles_dir), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            if entry.is_dir():
                targets.append((f"profile:{entry.name}",
                                os.path.join(entry.path, "config.yaml")))

    issues = []
    checked = 0
    unreadable = 0
    for source, path in targets:
        if not os.path.isfile(path):
            continue
        try:
            data = yaml.safe_load(open(path))
        except Exception:
            # A config we cannot parse is not evidence of bad routing;
            # config_wiring/other checks police readability itself.
            unreadable += 1
            continue
        for key_path, url in _routing_candidate_urls(data):
            checked += 1
            origin = _origin(url)
            if origin is None:
                continue  # unparseable url is config_wiring's problem, not ours
            host = origin[1]
            if host in _LOOPBACK_HOSTS:
                continue
            if host in fleet_hosts:
                issues.append(f"{source}: {key_path} {url} points at fleet "
                              f"node {host} while uniform_pool routes hermes "
                              "only through the proxy")

    if issues:
        return {"name": "provider_routing", "ok": False,
                "detail": f"{len(issues)} direct node endpoint(s) under "
                          "uniform_pool: " + "; ".join(issues)}
    note = (f"no fleet-node base_url across {checked} url(s) in "
            f"{len(targets)} hermes config(s)")
    if unreadable:
        note += f" ({unreadable} unreadable config(s) skipped)"
    return {"name": "provider_routing", "ok": True, "detail": note}


def _chat_roundtrip_pause_skip(pause_covering=None, serving_loader=None):
    """Skip detail when the orchestrator unit's OWN nodes are paused, else None.

    The round trip derives everything from the orchestrator unit in
    serving.json (nodes[0] + port), so a pause parked on that node IS the
    round trip's failure (t_075ed406 defect 4). Same two-key law as the
    stream branch: the probe failed AND the overlay records a pause
    covering the probe's own host(s). A pauseless dead node stays a
    failure; an unreadable serving.json or overlay is NO EVIDENCE.
    """
    try:
        if serving_loader is None:
            from . import serving
            serving_loader = serving.load_serving
        svc = serving_loader() or {}
        hosts = []
        for u in svc.get("units", []):
            if u.get("role") == "orchestrator":
                hosts = [str(n) for n in (u.get("nodes") or [])]
                break
        if not hosts:
            return None
        why = _pause_covered_reasons(hosts, pause_covering)
        return f"skipped — orchestrator node(s) paused ({why})" if why else None
    except Exception:
        return None


def run_chat_roundtrip(pause_covering=None, serving_loader=None):
    """Deep, OPT-IN check: prove a chat message reaches the model and returns.

    Delegates to ``scripts/verify_chat_roundtrip.py`` — the single operator-grade
    end-to-end proof (POST /v1/orchestrator/chat → poll to a terminal state →
    assert a real reply → assert the orchestrator unit's
    ``vllm:generation_tokens_total`` moved). That distinguishes "the API
    accepted the message" from "the model actually answered" — the gap that hid
    the outage where every orchestrator profile pointed at a dead host while the
    cluster looked idle.

    This is OPT-IN because it fires a real prompt at the live orchestrator and
    can take up to the chat timeout (~600 s) to complete — far too slow and too
    invasive for the default fast smoke test. It is invoked by ``hscc verify
    --chat``. Never raises. Returns the standard ``{name, ok, detail}`` shape,
    with ``ok`` True only when the full round trip (including the model-token
    movement) succeeds.
    """
    import subprocess
    import sys as _sys

    # The script lives in scripts/ in the repo, but INSTALLED the package sits
    # directly under ~/.hermes/plugins/, where "../scripts" does not exist —
    # the deploy step copies the script in beside this module instead. Check
    # both, or the check works from a checkout and fails everywhere real.
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(here, "verify_chat_roundtrip.py"),          # installed
        os.path.join(os.path.dirname(here), "scripts",
                     "verify_chat_roundtrip.py"),                # repo
    )
    script = next((c for c in candidates if os.path.exists(c)), candidates[-1])
    try:
        proc = subprocess.run(
            [_sys.executable, script, "--json"],
            capture_output=True, text=True, timeout=700)
    except subprocess.TimeoutExpired:
        skip = _chat_roundtrip_pause_skip(pause_covering, serving_loader)
        if skip:
            return {"name": "chat_roundtrip", "ok": None, "detail": skip}
        return {"name": "chat_roundtrip", "ok": False,
                "detail": "chat round trip exceeded 700s budget"}
    if proc.returncode != 0:
        try:
            detail = json.loads(proc.stdout).get("error", "round trip failed")
        except (json.JSONDecodeError, AttributeError):
            detail = (proc.stdout or proc.stderr).strip() or "round trip failed"
        skip = _chat_roundtrip_pause_skip(pause_covering, serving_loader)
        if skip:
            return {"name": "chat_roundtrip", "ok": None,
                    "detail": f"{skip} (probe said: {detail})"}
        return {"name": "chat_roundtrip", "ok": False, "detail": detail}
    try:
        data = json.loads(proc.stdout)
        return {
            "name": "chat_roundtrip", "ok": True,
            "detail": "job %s replied %r, orch generation_tokens %s->%s (+%s), %.1fs"
                      % (data.get("job_id"), data.get("reply"),
                         data.get("tokens_before"), data.get("tokens_after"),
                         data.get("delta"), data.get("elapsed")),
        }
    except (json.JSONDecodeError, TypeError):
        return {"name": "chat_roundtrip", "ok": True,
                "detail": "round trip succeeded (machine output unparseable)"}
def check_api_routes(script=None, python=None, timeout=None):
    """Prove the API is up and every route the app calls actually answers.

    Reuses ``scripts/api_route_sweep.py`` — the existing sweep that discovered
    the 2026-09-01 dead-chat regression — by shelling out to it. No route
    discovery is duplicated here; the sweep script owns the iOS-client route
    list and the read-only GET sweep. ``verify`` just runs it and interprets
    the exit code:

      * exit 0 → API up, every swept route answered with parseable JSON.
      * exit 1 → some route the app calls did not answer (API reachable but a
        screen would be dead).
      * exit 2 → the sweep could not run at all (no API host/token) — the API
        is not up, which is a real failure for "is the app going to work?".
      * exit 3 → the sweep COULD NOT RUN (no client source to derive routes
        from, no renderer) or COULD NOT FINISH (its own budget was spent before
        every route was called — the report still arrives and names what is
        missing). That is UNVERIFIED, never red: an unusable or truncated
        checker must not read as a dead API.

    ``ok`` is also None (unverified) when the sweep exits 1 but produced no
    route report at all — i.e. it died before sweeping (an import or interpreter
    error). That case used to surface as ``"route(s) the app calls did not
    answer: Traceback (most recent call last):"`` while the API was healthy,
    which is exactly the false alarm this row exists to prevent (t_ef36fe71).

    ``ok`` is None (unverified, not pass/fail) only when the sweep script
    itself is not found, i.e. verify is not running from a checked-out repo
    tree.
    """
    if script is None:
        # Same dual-layout resolution as the chat round-trip script: installed,
        # hscc_daemon sits directly under ~/.hermes/plugins, where a
        # repo-relative "scripts/" does not exist. Shipping the sweep inside the
        # package means one path is right in both layouts.
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = (
            os.path.join(here, "api_route_sweep.py"),                    # installed
            os.path.join(_repo_root(), "scripts", "api_route_sweep.py"), # repo
        )
        script = next((c for c in candidates if os.path.exists(c)), candidates[0])
    # The sweep derives the app's routes by PARSING HSCCClient.swift. That file
    # ships only in a repo checkout, so in an installed layout the check cannot
    # run at all. That is "unverified", not a failure: the API may be perfectly
    # healthy, and reporting red here would train the operator to ignore reds.
    client_src = os.path.join(_repo_root(), "ios-app", "Sources", "HSCC",
                              "HSCCClient.swift")
    if not os.path.isfile(client_src):
        return {"name": "api_routes", "ok": None,
                "detail": "unverified: HSCCClient.swift not present (installed "
                          "layout has no repo tree to derive routes from)",
                "next_step": "run hscc verify from a checked-out repo tree to "
                             "sweep the app's routes"}
    if not os.path.isfile(script):
        return {"name": "api_routes", "ok": None,
                "detail": "unverified: scripts/api_route_sweep.py not found "
                          f"({script})",
                "next_step": "run hscc verify from a checked-out repo tree"}

    py = python or os.environ.get("HSCC_TEST_PY") or sys.executable or "python3"
    # Was a bare ``"python3"`` — a PATH lookup for an interpreter we know
    # nothing about. On the 2.15.2 keg that resolved to a Homebrew python
    # without ``rich``, so the sweep's theme import died and the row went red on
    # a healthy API. ``sys.executable`` is the interpreter that is ALREADY
    # running verify successfully (and so can import this package), and
    # ``check_chat_roundtrip`` in this same file already uses it — same posture
    # for the same reason. HSCC_TEST_PY still wins so hermetic runs control it.
    # The sweep bounds its OWN total wall clock (api_route_sweep.SWEEP_BUDGET =
    # PARENT_BUDGET - STARTUP_RESERVE = 80 s of probes against the 120 s this
    # call allows) and exits 3 with a named report when it runs out. No explicit
    # timeout is passed here on purpose: the per-route caps sum to ~1110 s
    # (33 × 30 s + /v1/health's 120 s), so sizing this one from them would just
    # move the truncation, and a killed sweep throws the whole route report away.
    # The sweep stopping itself keeps the report — and names the routes it never
    # reached (t_f439c923).
    rc, out = _capture([py, script, "--json"], timeout=timeout)
    if rc == 0:
        return {"name": "api_routes", "ok": True,
                "detail": "API is up; every route the app calls answers"}
    if rc == 2:
        # api_route_sweep returns 2 when it has no API host or token — i.e. the
        # API is not actually up. This is a genuine "would the app work?" fail.
        return {"name": "api_routes", "ok": False,
                "detail": "API not reachable: " + _sweep_reason(out),
                "next_step": "start the API (hscc api start / the daemon) and "
                             "confirm `hscc api status` reports Listening"}
    if rc == 3:
        # The sweep says outright that it could not run (no client source, no
        # renderer). Nothing was observed, so nothing may be concluded about
        # the API — that is UNVERIFIED, not a failure.
        return {"name": "api_routes", "ok": None,
                "detail": "unverified: api route sweep could not run: "
                          + _sweep_reason(out),
                "next_step": "run the sweep by hand to see why: %s %s --json"
                             % (py, script)}

    # Anything else (1, or an unexpected exit such as 127/137) is only evidence
    # of a dead route if the sweep actually REPORTED one. The sweep's --json
    # output names the failing routes and their HTTP status; without that
    # report, no route was ever called.
    failed = _sweep_failures(out)
    if failed:
        return {"name": "api_routes", "ok": False,
                "detail": "route(s) the app calls did not answer: "
                          + "; ".join(failed),
                "next_step": "open the failing route(s) above; that screen would "
                             "be dead for the operator"}

    # Exit non-zero AND no route report ⇒ the sweep died before sweeping
    # (import error, missing interpreter, killed). Classify it as "could not
    # run", never as a dead route: this is the exact false alarm that shipped in
    # 2.15.2 as `route(s) the app calls did not answer: Traceback (most recent
    # call last):` while the API was listening and its log was clean.
    return {"name": "api_routes", "ok": None,
            "detail": "unverified: api route sweep did not produce a route "
                      "report (exit %s): %s" % (rc, _crash_line(out)),
            "next_step": "run the sweep by hand to see why: %s %s --json"
                         % (py, script)}


def _generation_is_advancing(node, port, window=20.0):
    """True if the unit's vLLM generation counter climbs across `window` secs.

    This is the difference between congestion and a wedge. Failure to read the
    metric returns False (no evidence of life), leaving the caller's original
    verdict intact.
    """
    import time as _time
    import urllib.request

    def _sample():
        try:
            url = "http://%s:%s/metrics" % (node, port)
            with urllib.request.urlopen(urllib.request.Request(url),
                                        timeout=8) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except Exception:
            return None
        for line in body.splitlines():
            if line.startswith("vllm:generation_tokens_total"):
                m = re.search(r"\}\s+([0-9.]+)", line)
                if m:
                    return float(m.group(1))
        return None

    first = _sample()
    if first is None:
        return False
    _time.sleep(window)
    second = _sample()
    return second is not None and second > first


def check_chat_roundtrip(serving_path=None, probe=None, timeout=None,
                         max_tokens=None):
    """Prove a real chat round-trip reaches a served model and returns text.

    This is NOT an HTTP-reachability handshake. It POSTs a tiny STREAMING
    chat-completions request ("Reply with the single word: ok.") to every
    serving.json unit and requires REAL generated text back within a short
    window — the same probe the daemon's engine-wedge monitor runs
    (``health._probe_unit_generation``), reused so there is one definition of
    "the model actually answered."

    Excused (non-failing, named) during an intentional autodown when the
    serving layer is down by design — mirrors ``check_proxy``. ``ok`` is None
    (unverified) only when serving.json is missing/unparseable or the probe
    module is unavailable.

    Excused the same way during a deliberate `hscc cluster down` (t_374d7363):
    this row probes EVERY unit in serving.json, and `sparkrun stop --all` stopped
    all of them, so a RED here reports the operator's own instruction as a faulty
    serving layer. Its two keys are the durable stay-down record AND a serving
    layer supervision stream (workers/dgx/gateway/proxy) freshly stamped
    ``intentional == "operator_down"`` — see :func:`_stay_down_probe_verdict`.
    Either key missing or stale ⇒ every unit is really probed and the row fails
    as before.
    """
    if probe is None:
        if _health is None or not hasattr(_health, "_probe_unit_generation"):
            return {"name": "chat_roundtrip", "ok": None,
                    "detail": "unverified: chat probe unavailable"}
        probe = _health._probe_unit_generation
    if timeout is None:
        timeout = getattr(_health, "ENGINE_WEDGE_TIMEOUT", 10) if _health else 10

    if serving_path is None:
        if _serving is None:
            return {"name": "chat_roundtrip", "ok": None,
                    "detail": "unverified: serving module unavailable"}
        serving_path = _serving.SERVING_JSON
    else:
        serving_path = os.path.expanduser(serving_path)

    # Intentional autodown ⇒ serving layer down by design; nothing to chat
    # with yet, and that is expected. Mirror check_proxy's excuse.
    window_verdict = _intentional_window_verdict()
    if window_verdict:
        return {"name": "chat_roundtrip", "ok": True,
                "detail": f"{_intentional_window_label(window_verdict)}: "
                          f"serving layer not serving, chat not expected"}

    # STAY-DOWN (t_374d7363): same excuse for the deliberate `cluster down`,
    # judged AFTER the window so that wording stays first, and BEFORE any
    # probing so nothing is touched (the rule every stay-down gate in the daemon
    # follows). `sparkrun stop --all` stopped every unit this row probes, so each
    # probe would answer "connection refused" and the row would call the serving
    # layer faulty for an instruction the operator gave on purpose. Witnesses are
    # the streams that supervise the serving layer, because THIS row's subject is
    # the whole serving layer, not one process (see
    # :func:`_stay_down_probe_verdict`); the durable record must still agree.
    stay_down = _stay_down_probe_verdict(("workers", "dgx", "gateway", "proxy"))
    if stay_down:
        return {"name": "chat_roundtrip", "ok": True,
                "detail": f"{stay_down}: serving layer not serving, "
                          f"chat not expected"}

    serving_data = None
    if _serving is not None:
        serving_data = _serving.load_serving(serving_path)
    if not serving_data:
        return {"name": "chat_roundtrip", "ok": None,
                "detail": "unverified: serving.json missing/unparseable — "
                          "cannot reach a model",
                "next_step": "install/write ~/.hscc/serving.json, then re-run"}

    units = [u for u in (serving_data.get("units") or [])
             if (u.get("nodes") or [])]
    if not units:
        return {"name": "chat_roundtrip", "ok": None,
                "detail": "unverified: no units in serving.json to probe"}

    failures = []
    checked = 0
    for u in units:
        node = u.get("nodes")[0]
        try:
            port = int(u.get("port"))
        except (TypeError, ValueError):
            port = None
        if not port:
            # Zero or absent unit port means nothing is affirmed to be serving
            # here; do not guess a port and do not hardcode one.
            failures.append(f"{node}: no serving port declared")
            continue
        checked += 1
        try:
            res = probe(node, port, timeout=timeout, max_tokens=max_tokens)
        except Exception as exc:
            res = {"ok": False, "error": str(exc), "status": None}
        if not res.get("ok"):
            why = res.get("error") or res.get("status") or "no text returned"
            # "wedged" means HTTP 200 with no tokens inside the probe window.
            # Under real load that is ALSO what a busy-but-healthy unit looks
            # like: the probe queues behind production traffic. "closed_early"
            # (t_e37a74c7) means the stream terminated inside the window with
            # zero tokens — often just a transport blip. Both are corroborated
            # against the generation counter before being called a failure:
            # a counter that is still climbing proves the engine is
            # generating, just not for us. Only a frozen counter is real.
            if why in ("wedged", "closed_early") and _generation_is_advancing(node, port):
                continue
            failures.append(f"model on {node}:{port} did not answer ({why})")

    if failures:
        return {"name": "chat_roundtrip", "ok": False,
                "detail": "; ".join(failures),
                "next_step": "that model is not generating — check the vLLM/"
                             "sparkrun serving unit and the worker proxy"}
    return {"name": "chat_roundtrip", "ok": True,
            "detail": f"real chat round-trip returned text from {checked} "
                      f"serving unit(s)"}


# Base-name payload files (non-test, non-cache) that constitute a deployed
# plugin's payload. Subdirectories are walked recursively for the same kinds of
# source/docs files, so nested payloads (roles/, templates/, hooks/, skills/)
# are compared too. Test and cache artifacts are NOT part of the deployed
# payload and are excluded.
_PAYLOAD_EXCLUDE = {
    "tests", "__pycache__", ".pytest_cache", "test_", "tests_",
}
_PAYLOAD_EXT = (".py", ".yaml", ".yml", ".json", ".md", ".sh", ".toml", ".txt")


def _is_payload_file(rel):
    """True for a file that is part of a deployed plugin payload.

    Excludes test dirs, python caches, hidden files, binary assets and files
    without a source/docs extension — the things installation does NOT ship.
    """
    parts = rel.split("/")
    if any(p in _PAYLOAD_EXCLUDE for p in parts):
        return False
    if any(p.startswith("test_") or p.startswith("tests_") for p in parts[:-1]):
        return False
    leaf = parts[-1]
    if leaf.startswith(".") or leaf.endswith((".pyc", ".pyo")):
        return False
    return leaf.endswith(_PAYLOAD_EXT)


def _payload_snapshot(root):
    """Map ``{relative_path: sha256}`` for a dir's payload files.

    Content-addressed, so two trees with identical file bytes compare equal
    regardless of mtime or inode — the honest test of "the installed payload
    is what the repo ships." Compares by relative path on both sides.
    ``root`` may be None → empty snapshot (caller reports skipped).
    """
    if not root or not os.path.isdir(root):
        return {}
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _PAYLOAD_EXCLUDE
                       and not d.startswith((".", "test_"))]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            if not _is_payload_file(rel):
                continue
            try:
                out[rel] = _sha256(full)
            except OSError:
                continue
    return out


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_plugin_payload(repo_root=None, plugins_dir=None, names=None,
                         snapshot=None):
    """Check installed plugin payloads match what the repo deploys.

    "Merging is not deploying": a plugin merged/committed in the repo is only
    a real fix once it is installed. This diffs each repo plugin directory
    against its installed counterpart under ``~/.hermes/plugins`` for the
    payload files installation actually ships (source/docs files recursively,
    excluding tests/caches). A repo plugin with no installed directory is
    flagged (merged but never deployed); a payload file whose CONTENT differs
    from the repo counterpart (sha256 keyed by relative path) is flagged for
    that plugin.

    Reuses no duplicated logic — ``_payload_snapshot`` walks the same single
    source tree the repo publishes, and the comparison is mechanical. ``names``
    defaults to the repo plugin dirs that also exist under ``plugins_dir``.
    ``snapshot`` (root -> {...}) is injectable for tests.
    """
    if repo_root is None:
        repo_root = _repo_root()
    if plugins_dir is None:
        plugins_dir = os.path.expanduser("~/.hermes/plugins")

    # Default scope: the deployable plugin set is the SINGLE source of truth in
    # hscc-bootstrap/install_payload.py::DEFAULT_PAYLOAD — the list bootstrap
    # actually installs. Loading it by file path (not re-globbing `hscc-*` here)
    # means verify can never drift from what deploy ships. It correctly excludes
    # non-plugin dirs like hscc-cli (the CLI source) while including hscc_daemon
    # (underscore). Only dirs present in THIS checked-out repo are diffable.
    if names is None:
        payload = []
        install_payload_py = os.path.join(
            repo_root, "hscc-bootstrap", "install_payload.py")
        if os.path.isfile(install_payload_py):
            try:
                import importlib.util
                spec = importlib.util.spec_from_file_location(
                    "hscc_install_payload", install_payload_py)
                if spec is not None and spec.loader is not None:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    payload = getattr(mod, "DEFAULT_PAYLOAD", []) or []
            except Exception:
                payload = []
        repo_dirs = sorted(
            name for name in payload
            if os.path.isdir(os.path.join(repo_root, name))
        )
    else:
        repo_dirs = list(names)

    if not repo_dirs:
        return {"name": "plugin_payload", "ok": None,
                "detail": "unverified: no deployable plugin dirs found "
                          "(install_payload.DEFAULT_PAYLOAD not loadable)",
                "next_step": "run hscc verify from a checked-out repo tree"}

    issues = []
    checked = 0
    for d in repo_dirs:
        repo_dir = os.path.join(repo_root, d)
        inst_dir = os.path.join(plugins_dir, d)
        # What THIS repo ships as deployable payload for the dir. Resource-only
        # payloads (e.g. assets/*.png, configs/*.template) contain no source/
        # docs files, so there is nothing to diff — skip rather than flag.
        repo = _payload_snapshot(repo_dir)
        if not repo:
            continue
        checked += len(repo)
        inst = snapshot(inst_dir) if snapshot else _payload_snapshot(inst_dir)
        if not inst:
            issues.append(
                f"{d}: installed at {inst_dir} missing or has no payload — "
                f"merged but not deployed")
            continue
        missing = sorted(set(repo) - set(inst))
        changed = sorted(r for r in repo if r in inst and repo[r] != inst[r])
        if missing:
            issues.append(f"{d}: repo files not installed: {', '.join(missing)}")
        if changed:
            issues.append(
                f"{d}: installed payload differs from repo: {', '.join(changed)}")

    if issues:
        return {"name": "plugin_payload", "ok": False,
                "detail": "; ".join(issues),
                "next_step": "run hscc-bootstrap/bootstrap.sh (or the plugin's "
                             "install step) to deploy the repo state to "
                             "~/.hermes/plugins, then re-run"}
    return {"name": "plugin_payload", "ok": True,
            "detail": f"installed payload matches the repo across {len(repo_dirs)} "
                      f"plugins ({checked} payload files)"}


# ---------------------------------------------------------------------------
# Deployed-vs-RELEASED drift detector (GAP-E-2, audit E t_f7d94a76)
# ---------------------------------------------------------------------------
#
# ``check_plugin_payload`` above diffs the deployed tree against ``_repo_root()``
# — two levels up from verify.py itself. When verify runs from the DEPLOYED
# tree (or the keg) that side IS the deployed tree, so the check compares the
# tree against ITSELF and can never see deployed drift: 288 lines of live
# deployed-vs-released drift coexisted with green gates (audit E). This check
# closes that hole honestly: it diffs the deployed plugins tree against the
# RELEASED payload — the installed brew keg's install payload
# (``<Cellar>/hscc/<ver>/libexec/hscc``), which is the source of truth for what
# the release SAYS should be deployed. It deliberately does NOT diff against
# origin/main: that would false-alarm on every pre-release deploy (main is
# allowed to be ahead of the deployed tree between releases).
#
# Read-only: never modifies the deployed tree. The intentional-preserve case
# — files the GAP-E-1 guard (install_payload.py) captured into
# ``plugins-backups/<plugin>.drifted.bak-<stamp>/``, plus any explicit pins in
# ``plugins-backups/preserved.json`` — is reported as KNOWN-PRESERVED and does
# NOT fail the check.

_RELEASED_KEG_GLOBS = (
    "/opt/homebrew/Cellar/hscc",   # Apple Silicon brew
    "/usr/local/Cellar/hscc",      # Intel brew
)


def _released_payload_root(keg_root=None):
    """Absolute path to the RELEASED payload root, or None.

    The released payload is the tree the installed release ships for deployment
    — ``<Cellar>/hscc/<version>/libexec/hscc`` (where ``install_payload.py``
    lives, so its ``DEFAULT_PAYLOAD`` is the release's own deploy manifest).

      * ``keg_root`` given → authoritative: returned iff it is a directory
        (never silently falls back — tests and operator overrides must be
        able to force the "no released payload" answer),
      * else ``$HSCC_RELEASED_PAYLOAD`` (authoritative the same way),
      * else a ``Cellar/hscc/<ver>`` ancestor of this very file — when verify
         runs FROM the keg, the keg payload IS the released payload,
      * else ``brew --prefix`` and the known Homebrew Cellar roots, newest
        version first.
    """
    if keg_root is not None:
        return keg_root if os.path.isdir(keg_root) else None
    env = os.environ.get("HSCC_RELEASED_PAYLOAD")
    if env:
        return env if os.path.isdir(env) else None

    def _pick(cellar_base):
        """Newest ``<cellar_base>/<ver>/libexec/hscc`` that exists, or None."""
        if not cellar_base or not os.path.isdir(cellar_base):
            return None
        try:
            vers = sorted(os.listdir(cellar_base), reverse=True)
        except OSError:
            return None
        for v in vers:
            cand = os.path.join(cellar_base, v, "libexec", "hscc")
            if os.path.isdir(cand):
                return cand
        return None

    found = None
    try:
        # verify.py itself may live inside a keg (that is the case that
        # today self-approves): <Cellar>/hscc/<ver>/libexec/hscc/hscc_daemon/verify.py
        here = os.path.abspath(__file__)
        marker = os.sep + "Cellar" + os.sep + "hscc" + os.sep
        idx = here.find(marker)
        if idx != -1:
            cellar_ver = here[:idx + len(marker)].rstrip(os.sep)
            cand = os.path.join(cellar_ver, "libexec", "hscc")
            if os.path.isdir(cand):
                found = cand
        if found is None and subprocess is not None:
            rc, out = _capture(["brew", "--prefix"], timeout=15)
            if rc == 0 and out.strip():
                found = _pick(os.path.join(out.strip(), "Cellar", "hscc"))
        if found is None:
            for base in _RELEASED_KEG_GLOBS:
                found = _pick(base)
                if found:
                    break
    except OSError:
        found = None
    return found


def _released_payload_version(released_root):
    """Version string of the released payload (its VERSION file), or '?'."""
    try:
        with open(os.path.join(released_root, "VERSION")) as f:
            return f.read().strip() or "?"
    except OSError:
        return "?"


def _load_default_payload(root):
    """``DEFAULT_PAYLOAD`` from ``<root>/hscc-bootstrap/install_payload.py``.

    Loaded by file path (never imported as a module of the running tree) so
    the deployed side's own deploy manifest can be read from ANY tree — repo,
    deployed, or keg — exactly like ``check_plugin_payload`` does for the repo
    side. Empty list when absent/unreadable (caller reports unverified).
    """
    py = os.path.join(root, "hscc-bootstrap", "install_payload.py")
    if not os.path.isfile(py):
        return []
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("hscc_released_payload", py)
        if spec is None or spec.loader is None:
            return []
        mod = importlib.util.module_from_spec(spec)
        # install_payload.py inserts its own dir on sys.path at import time
        # (its backup_util fallback import). Restore afterwards — verify must
        # not leave a foreign tree's bootstrap dir shadowing later imports in
        # the running process.
        saved_path = list(sys.path)
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path[:] = saved_path
        return list(getattr(mod, "DEFAULT_PAYLOAD", []) or [])
    except Exception:
        return []


def _preserved_backup_shas(plugins_dir):
    """GAP-E-1's real preservation artifact: ``{("<plugin>", rel): {sha,...}}``.

    The GAP-E-1 guard (install_payload.py, t_9fbc8abd) copies every drifted
    deployed file into ``plugins-backups/<label>.drifted.bak-<stamp>/`` where
    ``label`` is the payload entry name (``/`` → ``__``) and the tree mirrors
    the deployed layout one-for-one. A deployed file whose bytes match one of
    those preserved copies is a KNOWN-PRESERVED file: the operator edit that
    the guard already captured and named — the exact intentional-preserve case
    this check must report without failing. Merge every drifted collection per
    plugin (drift can recur across installs).
    """
    backups = os.path.join(os.path.dirname(os.path.abspath(plugins_dir)),
                           "plugins-backups")
    out = {}
    if not os.path.isdir(backups):
        return out
    try:
        names = os.listdir(backups)
    except OSError:
        return out
    for name in sorted(names):
        if ".drifted.bak-" not in name:
            continue
        label = name.split(".drifted.bak-", 1)[0]
        plugin = label.replace("__", "/")
        for rel, sha in _payload_snapshot(os.path.join(backups, name)).items():
            out.setdefault((plugin, rel), set()).add(sha)
    return out


def _preserve_manifest_keys(preserve_manifest, plugins_dir):
    """Operator pins from an explicit manifest (secondary to the backup scan).

    Default location: ``<plugins_dir>/../plugins-backups/preserved.json``
    (the same sibling backup dir install_payload writes to);
    ``$HSCC_PRESERVE_MANIFEST`` or the ``preserve_manifest`` arg override.
    Accepted shapes (all optional, missing → empty → no pins):

      * ``{"preserved": [ {"plugin": "hscc_daemon", "path": "kanban_cli.py",
                            "sha256": "...", "reason": "..."}, ... ]}``
      * a bare top-level list of those dicts
      * bare ``"plugin/relpath"`` strings (pin without a content hash)
      * a top-level dict keyed by ``"plugin/relpath"`` → metadata (or null)

    A pin matches on (plugin, relpath); a pinned entry whose ``sha256`` is
    present and differs from the deployed file's hash is still treated as
    pinned (the operator's intent is the pin itself) but annotated.
    """
    path = preserve_manifest
    if path is None:
        path = os.environ.get("HSCC_PRESERVE_MANIFEST")
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(plugins_dir)),
                            "plugins-backups", "preserved.json")
    keys = {}  # (plugin, rel) -> sha256-or-None
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return keys
    entries = []
    if isinstance(data, dict):
        if "preserved" in data:
            entries = data.get("preserved") or []
        else:
            # dict-keyed form: {"hscc_daemon/kanban_cli.py": {...}|null}
            for k, meta in data.items():
                if "/" not in k:
                    continue
                plugin, rel = k.split("/", 1)
                sha = meta.get("sha256") if isinstance(meta, dict) else None
                keys[(plugin, rel)] = sha
            return keys
    elif isinstance(data, list):
        entries = data
    for e in entries:
        if isinstance(e, str) and "/" in e:
            plugin, rel = e.split("/", 1)
            keys[(plugin, rel)] = None
        elif isinstance(e, dict) and e.get("plugin") and e.get("path"):
            keys[(e["plugin"], e["path"])] = e.get("sha256")
    return keys


def check_deployed_vs_released(deployed_dir=None, released_root=None,
                               preserve_manifest=None):
    """Check the DEPLOYED plugin tree matches the RELEASED payload (GAP-E-2).

    ``check_plugin_payload`` can only diff against the tree verify.py itself
    lives in — from the deployed/keg tree that is a self-diff, so real drift
    (live hscc.py == the 2.14.0 keg while other files sit on newer code) never
    fails a gate. This check compares each deployed payload file's sha256
    against the installed release's payload (``<Cellar>/hscc/<ver>/libexec/hscc``)
    and names every drifted, missing, or extra file.

    Classification (path scope = the deployed tree's own
    ``install_payload.DEFAULT_PAYLOAD``, falling back to the released tree's):

      * ``changed`` — same path, different sha256
      * ``missing`` — released payload ships it, deployed tree does not
      * ``extra``   — deployed tree ships it, released payload does not
      * ``known-preserved`` — a changed/extra file pinned by GAP-E-1's
        preserve manifest: reported, NOT a failure

    Any non-preserved drifted/missing/extra file ⇒ ok=False with the file list.
    No release payload installed (no keg — e.g. dev checkout only) ⇒ ok=None
    (UNVERIFIED, per verify's contract: not-evaluable is not-a-failure).
    Read-only: this check never writes anything, anywhere.
    """
    if deployed_dir is None:
        deployed_dir = os.path.expanduser("~/.hermes/plugins")
    deployed_dir = os.path.abspath(os.path.expanduser(deployed_dir))
    released_root = _released_payload_root(released_root)
    if released_root is None:
        return {"name": "deployed_vs_released", "ok": None,
                "detail": "unverified: no released payload found (no brew keg "
                          "for hscc and $HSCC_RELEASED_PAYLOAD unset) — "
                          "deployed-vs-released drift cannot be evaluated",
                "next_step": "install the release (brew install hscc) or point "
                             "$HSCC_RELEASED_PAYLOAD at the released payload root"}

    # Deploy scope: prefer the DEPLOYED tree's own manifest (this is the tree
    # whose drift we measure, and the only one guaranteed to exist when verify
    # runs from a deployed install); fall back to the released tree's.
    payload = _load_default_payload(deployed_dir) or \
        _load_default_payload(released_root)
    if not payload:
        return {"name": "deployed_vs_released", "ok": None,
                "detail": "unverified: DEFAULT_PAYLOAD not loadable from the "
                          "deployed or released tree",
                "next_step": "ensure hscc-bootstrap/install_payload.py exists "
                             "in the deployed plugin tree"}

    pins = _preserve_manifest_keys(preserve_manifest, deployed_dir)
    # GAP-E-1's real artifact: drifted copies already preserved into
    # plugins-backups/<plugin>.drifted.bak-<stamp>/ (bytes-identical to what
    # the operator deployed at preserve time).
    known = _preserved_backup_shas(deployed_dir)
    version = _released_payload_version(released_root)

    def _known(plugin, rel, full, pinned_sha=None):
        """(is_preserved_case, annotation) for one deployed drifted file.

        Preserved means either (a) an operator pin in the manifest names it,
        or (b) GAP-E-1 already captured this exact content in a
        ``.drifted.bak-*`` collection — the file's deployed bytes hash-match a
        preserved copy.
        """
        if (plugin, rel) in pins or (plugin is None and _pinned(pins, rel)):
            want = pins.get((plugin, rel))
            note = ""
            if want:
                try:
                    if _sha256(full) != want:
                        note = " [deployed changed since pin]"
                except OSError:
                    note = " [unreadable]"
            return True, note
        shas = known.get((plugin, rel)) if plugin is not None else None
        if shas:
            try:
                if _sha256(full) in shas:
                    return True, ""
            except OSError:
                pass
            return False, ""
        # Single-file payload entry (VERSION, README.md, ...): GAP-E-1
        # preserves it under <name>.drifted.bak-<ts>/<name>.
        if plugin is None:
            shas = known.get((rel, os.path.basename(rel)))
            if shas:
                try:
                    if _sha256(full) in shas:
                        return True, ""
                except OSError:
                    pass
        return False, ""

    changed, missing, extra, preserved = [], [], [], []
    checked = 0
    for name in payload:
        dep_path = os.path.join(deployed_dir, name)
        rel_path = os.path.join(released_root, name)
        if os.path.isfile(rel_path) or os.path.isfile(dep_path):
            # Single-file payload entry (VERSION, README.md, ...).
            dep_is_file = os.path.isfile(dep_path)
            rel_is_file = os.path.isfile(rel_path)
            if rel_is_file and not dep_is_file:
                missing.append(name)
            elif dep_is_file and not rel_is_file:
                ok_k, note = _known(None, name, dep_path)
                (preserved if ok_k else extra).append(name + note)
            elif dep_is_file and rel_is_file:
                try:
                    if _sha256(dep_path) != _sha256(rel_path):
                        ok_k, note = _known(None, name, dep_path)
                        (preserved if ok_k else changed).append(name + note)
                except OSError:
                    continue
            checked += 1
            continue
        rel = _payload_snapshot(rel_path)
        dep = _payload_snapshot(dep_path)
        if not rel:
            # Resource-only payload on the released side (no diffable source
            # files — same skip rule check_plugin_payload uses). But if the
            # DEPLOYED side has source files there, that IS extra drift.
            for relf in sorted(dep):
                ok_k, note = _known(name, relf, os.path.join(dep_path, relf))
                (preserved if ok_k else extra).append(f"{name}/{relf}{note}")
            continue
        checked += len(rel)
        for relf in sorted(set(rel) - set(dep)):
            missing.append(f"{name}/{relf}")
        for relf in sorted(set(dep) - set(rel)):
            ok_k, note = _known(name, relf, os.path.join(dep_path, relf))
            (preserved if ok_k else extra).append(f"{name}/{relf}{note}")
        for relf in sorted(r for r in rel if r in dep and rel[r] != dep[r]):
            ok_k, note = _known(name, relf, os.path.join(dep_path, relf))
            (preserved if ok_k else changed).append(f"{name}/{relf}{note}")

    def _fmt(items, label):
        if not items:
            return None
        shown = ", ".join(items[:12])
        more = f" (+{len(items) - 12} more)" if len(items) > 12 else ""
        return f"{label} {len(items)}: {shown}{more}"

    parts = [p for p in (_fmt(missing, "missing from deployed"),
                         _fmt(changed, "deployed differs from released payload"),
                         _fmt(extra, "extra vs released payload")) if p]
    if preserved:
        parts.append(f"known-preserved {len(preserved)} (operator-pinned via "
                     f"GAP-E-1 preserve manifest): " + ", ".join(preserved[:12])
                     + (f" (+{len(preserved) - 12} more)"
                        if len(preserved) > 12 else ""))
    summary = (f"deployed vs released hscc {version} across "
               f"{len(payload)} payload entries ({checked} files): ")

    if parts:
        fail = [p for p in parts if not p.startswith("known-preserved")]
        if fail:
            return {"name": "deployed_vs_released", "ok": False,
                    "detail": summary + "; ".join(parts),
                    "next_step": "deployed tree differs from the INSTALLED "
                                 f"release (hscc {version}). Re-deploy the "
                                 "release with hscc-bootstrap/bootstrap.sh, or "
                                 "pin intentional operator edits in "
                                 "plugins-backups/preserved.json so they "
                                 "report as known-preserved"}
        # Only operator-pinned drift remains: report it, do NOT fail (the
        # pin IS the operator's decision — GAP-E-1's preserve manifest).
        return {"name": "deployed_vs_released", "ok": True,
                "detail": summary + "; ".join(parts)}
    return {"name": "deployed_vs_released", "ok": True,
            "detail": summary + f"all {checked} deployed payload files match "
                                f"the released payload (hscc {version})"}


def _pinned(pins, name):
    """True if single-file payload entry ``name`` carries any pin."""
    return any(p == name or p.endswith("/" + name) for (p, _r) in pins)


def _load_orchestrators():
    """Import ``hscc-roles/orchestrators.py`` (the registry resolver), or None.

    Same sibling-plugin loader shape as ``main_cli.load_orch_subscribe``: the
    module may already be importable in-process, otherwise hscc-roles sits
    beside hscc_daemon in the repo AND the deployed layout. Returns None only
    when the plugin is genuinely absent/unimportable; the caller reports
    UNVERIFIED rather than resolving a fallback path (a check that silently
    resolves a DIFFERENT registry is the W1-3 defect this loader exists to
    prevent — never trade it for an import-fragility guess).
    """
    try:
        import orchestrators  # noqa: F401  (already importable)
        return orchestrators
    except ImportError:
        pass
    roles_dir = os.path.join(_repo_root(), "hscc-roles")
    if not os.path.isdir(roles_dir):
        return None
    if roles_dir not in sys.path:
        sys.path.insert(0, roles_dir)
    try:
        import orchestrators  # noqa: F401
    except ImportError:
        return None
    return orchestrators


def _default_registry_path():
    """Registry to verify when the caller passes none — via the PRODUCT resolver.

    Returns the expanded default path (``HSCC_REGISTRY`` env >
    ``~/.flightdeck/registry.yaml``) straight from
    ``orchestrators.default_registry_path`` — the exact chain the bootstrap
    orchestrators stage resolves, read at CALL time. Returns None when the
    resolver cannot be loaded; callers must surface UNVERIFIED, never fall
    back to a home-only path (that home-only default was the W1-3 defect: a
    home provisioned from an env-pointed registry was verified against a
    different registry, or nothing).
    """
    orch = _load_orchestrators()
    if orch is None:
        return None
    return orch.default_registry_path()


def check_project_chat_ready(registry_path=None, profiles_dir=None):
    """Check every registered project is still chattable.

    The invariant we enforce forever: for EVERY project in the flightdeck
    registry, both must hold —

      1. a profile named ``<name>-orch`` exists under ``profiles_dir``
      2. a Hermes session titled ``<name>`` exists in that profile's
         ``state.db`` (``select count(*) from sessions where title = ?``)

    If either is missing, the operator's iOS chat for that project is dead.
    This is the continuous guard behind the creation-path fixes: regardless of
    how a project got into the registry, it must never again exist in a state
    where it cannot be chatted with.

    Injectable ``registry_path`` (default resolved through the product's own
    resolver — ``HSCC_REGISTRY`` env > ``~/.flightdeck/registry.yaml``, see
    :func:`_default_registry_path`) and ``profiles_dir`` (default
    ``~/.hermes/profiles``) let tests drive the whole check against temp dirs
    — exactly like ``check_plugin_payload`` takes
    injectable repo_root/plugins_dir so tests never touch the live runtime.
    The check is read-only: it opens each ``state.db`` with ``mode=ro`` and
    never writes a profile or session.

    Returns ``ok=None`` (not False) when the invariant cannot be determined —
    no registry, no profiles dir, a registry that cannot be parsed, or a
    default that cannot be resolved (resolver plugin absent) — so a
    check that could not run never turns the overall verdict red. When it CAN
    run, it reports EVERY failing project and names which half is missing
    (profile vs session) so the fix is obvious.
    """
    import sqlite3 as _sqlite3

    if registry_path is None:
        registry_path = _default_registry_path()
        if registry_path is None:
            return {"name": "project_chat_ready", "ok": None,
                    "detail": "unverified: cannot resolve the registry default "
                              "(hscc-roles resolver unavailable) and no "
                              "registry_path was passed",
                    "next_step": "run from a tree with hscc-roles beside "
                                 "hscc_daemon, or set HSCC_REGISTRY"}
    if profiles_dir is None:
        profiles_dir = os.path.expanduser("~/.hermes/profiles")

    if not os.path.isfile(registry_path):
        return {"name": "project_chat_ready", "ok": None,
                "detail": f"unverified: no registry at {registry_path}",
                "next_step": "create the flightdeck registry first"}
    if not os.path.isdir(profiles_dir):
        return {"name": "project_chat_ready", "ok": None,
                "detail": f"unverified: no profiles dir at {profiles_dir}",
                "next_step": "install Hermes profiles first"}

    # Load project names from the registry. Reuse the SAME parsing the
    # flightdeck registry module ships (load_registry -> _name_for) so we never
    # drift from how names are actually derived (explicit ``name`` else the
    # repo basename). Loaded by file path, mirroring how check_plugin_payload
    # loads install_payload.py, so hscc_daemon stays decoupled from the
    # flightdeck package layout on sys.path.
    try:
        projects = _load_registry_projects(registry_path)
    except Exception as exc:
        return {"name": "project_chat_ready", "ok": None,
                "detail": f"unverified: could not read registry {registry_path}: {exc}",
                "next_step": "fix the registry file"}
    if projects is None:
        return {"name": "project_chat_ready", "ok": None,
                "detail": f"unverified: could not load registry {registry_path}",
                "next_step": "run from an environment with the flightdeck registry "
                            "available"}

    if not projects:
        return {"name": "project_chat_ready", "ok": True,
                "detail": "no projects in the registry — nothing to verify"}

    issues = []
    checked = 0
    for proj in projects:
        profile_dir = os.path.join(profiles_dir, proj["profile"])
        half = None
        if not os.path.isdir(profile_dir):
            half = "profile"
        else:
            db_path = os.path.join(profile_dir, "state.db")
            if not _state_db_has_session(db_path, proj["name"], _sqlite3):
                half = "session"
        checked += 1
        if half is not None:
            issues.append(
                f"{proj['name']}: missing {half} "
                f"(expected profile {proj['profile']} at {profile_dir}"
                + (" with a session titled " + proj["name"] if half == "session" else "")
                + ")")

    if issues:
        return {"name": "project_chat_ready", "ok": False,
                "detail": "; ".join(issues),
                "next_step": "ensure the <name>-orch profile exists and has a "
                             "Hermes session titled <name> (re-run the project "
                             "create/repair lifecycle)"}
    return {"name": "project_chat_ready", "ok": True,
            "detail": f"all {checked} registered projects are chattable "
                      f"(profile <name>-orch + session titled <name> present)"}


def _load_registry_projects(registry_path):
    """Load the flightdeck registry and return [{name, profile}] for each project.

    Returns ``None`` when the flightdeck registry module cannot be located or
    loaded (so the caller reports ``ok=None``, not a false failure). Project
    names come from the real ``load_registry`` so the ``name``-else-repo-default
    rule is applied exactly as flightdeck does it.
    """
    repo_root = _repo_root()
    registry_py = os.path.join(
        repo_root, "hscc-project", "flightdeck", "core", "registry.py")
    if not os.path.isfile(registry_py):
        return None
    try:
        import importlib.util
        import sys as _sys
        spec = importlib.util.spec_from_file_location(
            "hscc_flightdeck_registry", registry_py)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        # register in sys.modules BEFORE exec: registry.py uses @dataclass,
        # whose metaclass looks up the module by name in sys.modules.
        _sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        projects = mod.load_registry(registry_path)
    except Exception:
        return None
    return [
        {"name": p.name, "profile": f"{p.name}-orch"}
        for p in projects
    ]


def _state_db_has_session(db_path, title, sqlite3_mod):
    """True if ``<profile>/state.db`` has a session row titled ``title``.

    Opens the DB read-only (``mode=ro``) — a busy profile's state.db is never
    contended and the check never writes. Any failure (missing file, locked
    DB, bad query) returns False so a project with an unreadable state.db is
    surfaced as missing rather than silently passed.
    """
    if not os.path.isfile(db_path):
        return False
    try:
        conn = sqlite3_mod.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            cur = conn.execute(
                "select count(*) from sessions where title = ?", (title,))
            row = cur.fetchone()
            return bool(row and row[0] > 0)
        finally:
            conn.close()
    except Exception:
        return False


def _first_line(text):
    """First non-empty line of a multi-line string, trimmed; else a fallback."""
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return "no output"


def _sweep_failures(out):
    """Extract ``["route (HTTP status)", ...]`` from the sweep's --json output.

    Returns [] when the output is not the sweep's JSON (e.g. a sweep run from
    a version that predates --json, or an interpreter-level error), so the
    caller can tell "these routes failed" apart from "the sweep never reported
    anything at all" — the two must not share a verdict (t_ef36fe71).
    """
    try:
        parsed = json.loads(out)
        rows = parsed.get("routes") or []
    except (ValueError, AttributeError, TypeError):
        return []
    return [f"{r.get('route')} ({r.get('status')})"
            for r in rows if not r.get("ok")]


def _crash_line(text):
    """The most informative line of a crashed helper's output.

    A traceback's FIRST line is always the useless ``Traceback (most recent
    call last):`` — the exception itself is on the LAST. Verify used to print
    the first line into the row, so every sweep crash read identically as a
    dead route. Prefer the last non-empty line (the actual
    ``ModuleNotFoundError: ...``); fall back to ``_first_line``.
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else "no output"


def _sweep_reason(out):
    """The sweep's own stated reason for a non-route failure (exit 2 / 3).

    The sweep prints ``{"error": ..., "could_not_run": ...}`` on those exits
    when called with --json, so pull the sentence out of it — ``_first_line``
    of indented JSON is just ``{``, which tells the operator nothing.
    """
    try:
        parsed = json.loads(out)
        reason = parsed.get("error")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    except (ValueError, AttributeError, TypeError):
        pass
    return _first_line(out)


def check_declaration_agreement(applied_state_path=None, config=None,
                                profiles_dir=None, proxy_config=None,
                                litellm_config=None, balancer_module=None,
                                _http_get=None):
    """Declaration<->live agreement for the v4 template declarations (spec §6).

    PURE-READ (never repairs, never restarts): the applied template's
    ``declarations`` record (``~/.hscc/applied_template.json``, spec §7 —
    written by C2 / t_70814001) is compared, across the four spec §6 legs
    plus the t_be4b94ca per-unit alias-coverage leg, against live state:

      1. hermes_endpoints  — each declared endpoint consumer carries the
         declared target's URL/alias in the root config and each matched
         profile (the §6.1 fleet-node scan stays in check_provider_routing,
         unchanged — this is its positive half);
      2. proxy_declaration — ``~/.config/sparkrun/proxy.yaml`` agrees with the
         applied ``proxy:`` block, reading ``router_settings`` NESTED FIRST
         per the 2026-10-19 addendum (the ONE implementation,
         :func:`hscc_daemon.proxy_router.router_settings_source`);
      3. balancer_pair     — proxy.yaml asking for ``balancing`` requires the
         generated config's ``litellm_settings.callbacks`` AND the
         ``sparkrun_balancer.py`` module next to it; drift is WARN, never
         fail, never repaired (cross-ref t_39d7c915 — ONE implementation
         referenced, not duplicated);
      4. live_model_info   — each routed target's ``/v1/model/info`` model set
         covers the ids the applied ``endpoints:`` routes hermes to.

    Fail-closed doctrine (t_ac795424): any leg that cannot be read (no
    applied state, no proxy.yaml, unreachable proxy) is UNVERIFIED (ok=None),
    never a silent pass. Remediation text names ``hscc cluster monitor
    --live`` as the load-instrument (spec §3.2). All logic lives in
    :mod:`hscc_daemon.declaration_agreement`; every external surface is
    injectable so tests use fakes only.
    """
    from . import declaration_agreement as _da
    res = _da.run_declaration_agreement(
        applied_state_path=applied_state_path, config=config,
        profiles_dir=profiles_dir, proxy_config=proxy_config,
        litellm_config=litellm_config, balancer_module=balancer_module,
        _http_get=_http_get)
    out = {"name": res["name"], "ok": res["ok"], "detail": res["detail"]}
    if res.get("next_step"):
        out["next_step"] = res["next_step"]
    return out


def check_autodown_interlock(interlock_state_file=None, now=None):
    """GAP-F-6: surface the autodown idle interlocks — clear, holding, UNEVALUABLE.

    The kanban and PR/CI interlocks are fail-safe toward "never tear down":
    when the source cannot be evaluated (gh auth expired, one board
    unreadable), the interlock stays ACTIVE (autodown.py keeps the cluster
    scaled up). That is the safe direction, but it is also a silent cost-drift
    mode — the cluster never scales down and nothing in ``hscc verify`` /
    ``hscc doctor`` ever said so. Before this check the sentinel was visible
    only inside ``hscc autodown status``, and only because that command
    re-evaluates the screens in its own process; the daemon's verdict lived in
    daemon-process memory no other reader could see.

    The daemon's autodown tick persists that verdict
    (``autodown.write_interlock_snapshot``); this check reads it
    (``read_interlock_snapshot``) and never evaluates any interlock itself —
    no board read, no ``gh`` call, no mutation.

    Three states, never blended (ok=None is verify's established third state,
    rendered ○ / UNVERIFIED, and lands in run_all's ``unverified`` list):

      * UNEVALUABLE  — a source could not be resolved (kanban lib/board
        unreadable, PR/CI screen failed) ⇒ ok=None naming WHICH interlock and
        WHY, plus the cost warning: fail-safe keeps the cluster UP.
      * holding / clear — every signal resolved ⇒ ok=True naming what holds
        (or "all clear"). A positively-known blocking board is not a fault:
        it is the interlock working.
      * cannot tell  — no snapshot ever written, or older than
        ``autodown.INTERLOCK_SNAPSHOT_MAX_AGE_S`` ⇒ ok=None. "The daemon has
        never reported" and "the daemon says unevaluable" are different facts.

    ``interlock_state_file`` / ``now`` are test seams (the real path resolves
    at call time, so the suite's ~/.hscc redirect already isolates it).
    """
    from . import autodown

    snap = autodown.read_interlock_snapshot(state_file=interlock_state_file)
    if snap is None:
        return {"name": "autodown_interlock", "ok": None,
                "detail": "UNVERIFIED: no interlock snapshot at "
                          + (interlock_state_file
                             or autodown._interlock_state_path())
                          + " — the daemon's autodown tick has never "
                            "persisted one (not yet running, or predates "
                            "this check)",
                "next_step": "start/restart the hscc daemon and re-run; the "
                             "row fills in after the next autodown tick"}

    age = None
    if now is not None:
        at = snap.get("at")
        if isinstance(at, (int, float)):
            age = now - at
    elif isinstance(snap.get("at"), (int, float)):
        import time as _time
        age = _time.time() - snap["at"]
    max_age = getattr(autodown, "INTERLOCK_SNAPSHOT_MAX_AGE_S", 600)
    if age is not None and age > max_age:
        return {"name": "autodown_interlock", "ok": None,
                "detail": f"UNVERIFIED: interlock snapshot is stale "
                          f"({age:.0f}s old > {max_age}s) — the autodown "
                          f"tick (30s cadence) has not written recently; the "
                          f"verdict below is NOT current",
                "next_step": "check the daemon's autodown thread "
                             "(~/.hscc/daemon.log)"}

    if not snap.get("enabled"):
        return {"name": "autodown_interlock", "ok": True,
                "detail": "skipped: autodown is disabled — no interlocks "
                          "are being evaluated"}

    unevaluable = []
    if snap.get("kanban_ok") is False:
        unevaluable.append(f"kanban: {snap.get('kanban_reason') or 'unreadable'}")
    if snap.get("prci_ok") is False:
        unevaluable.append(
            "PR/CI: " + (snap.get("prci_reason") or "source unreachable")
            + f" (sentinel {snap.get('prci_unreachable_sentinel') or autodown._PRCI_UNREACHABLE})")
    if unevaluable:
        return {
            "name": "autodown_interlock", "ok": None,
            "detail": "UNEVALUABLE interlock(s) — " + "; ".join(unevaluable)
                      + " — the fail-safe keeps the interlock ACTIVE, so "
                        "idle teardown can NEVER fire (cluster stays scaled "
                        "up until this clears)",
            "next_step": "fix the named source (gh auth / the unreadable "
                         "board); until then autodown is permanently "
                         "fail-safe-to-up",
        }

    holders = []
    kb = snap.get("kanban_blocking")
    if kb:
        holders.append(f"kanban work on board '{kb}'")
    pb = snap.get("prci_blocking")
    if pb:
        holders.append("open PR / active CI run"
                       if pb == "PR/CI" else f"PR/CI ({pb})")
    if holders:
        return {"name": "autodown_interlock", "ok": True,
                "detail": "holding (interlocks working): " + ", ".join(holders)
                          + " — idle teardown correctly suppressed"}
    return {"name": "autodown_interlock", "ok": True,
            "detail": "all clear — every interlock resolved and none holds; "
                      "idle teardown may fire when the window elapses"}


def check_dispatcher_self_heal(recover_state_file=None, now=None):
    """GAP-F-7: make the dispatcher wedge self-heal LATCH observable.

    ``dispatcher_wedge.recover_dispatcher_wedge()`` keeps its guard state in
    ``~/.hscc/dispatcher_recover.json`` — cooldown window, attempt count,
    gave-up cap, per-incident restart latch — persisted so it survives daemon
    restart, and read by nobody else. The 2026-10-15 incident (four gateway
    SIGTERMs in two hours) and the gave-up cap both live entirely in that
    file; when it says ``gave_up`` the self-heal has STOPPED acting while
    wedges continue, and no doctor/verify row said so.

    This check READS the latch (no mutation, no restart, no board read) and
    reports its state — the card's armed / fired / cooling, plus the two
    states the incident history proved matter:

      * armed      — no restart recorded yet; self-heal will act on a
        confirmed wedge. ok=True.
      * fired/cooling — a restart happened within the cooldown window;
        ok=True, detail names the age, the attempt count and the remaining
        cooldown (this is the feature working; visibility, not alarm).
      * latched    — an incident signature already got its restart and was
        NOT dispatcher-fixable: further restarts for it are refused. ok=True
        with the signature named (a deliberate suppression, per the
        per-incident latch semantics).
      * gave-up    — the attempt cap is reached: self-heal is NOT acting.
        ok=None (○ UNVERIFIED — the wedge itself is red elsewhere via the
        dispatcher stream; this row must not double-page, but it must never
        vanish).
      * absent/corrupt — no latch file is normal (never fired); a corrupt one
        is ok=None naming the path, never treated as "armed".

    ``recover_state_file`` / ``now`` are test seams; the real path resolves at
    call time through the module's expanduser, so the suite's ~/.hscc redirect
    already isolates it.
    """
    from . import dispatcher_wedge as _dw

    path = recover_state_file or _dw._recover_state_path()
    try:
        with open(path) as f:
            state = json.load(f)
    except FileNotFoundError:
        return {"name": "dispatcher_self_heal", "ok": True,
                "detail": "armed — no restart recorded yet "
                          "(self-heal will act on a confirmed wedge)"}
    except (OSError, ValueError) as exc:
        return {"name": "dispatcher_self_heal", "ok": None,
                "detail": f"UNVERIFIED: latch at {path} unreadable: {exc}",
                "next_step": "restore or remove ~/.hscc/dispatcher_recover.json"}
    if not isinstance(state, dict):
        return {"name": "dispatcher_self_heal", "ok": None,
                "detail": f"UNVERIFIED: latch at {path} is not a JSON object",
                "next_step": "remove ~/.hscc/dispatcher_recover.json so the "
                             "wedge recovery can re-arm"}

    parts = []
    attempts = state.get("attempts")
    if isinstance(attempts, int) and attempts:
        parts.append(f"{attempts} restart(s) attempted")

    if state.get("gave_up"):
        cap_detail = ", ".join(parts) if parts else "attempt cap reached"
        return {"name": "dispatcher_self_heal", "ok": None,
                "detail": f"GAVE UP — {cap_detail}; self-heal is NOT acting, "
                          "only alerting. A green dispatcher stream tick "
                          "renews the budget",
                "next_step": "fix the underlying wedge; the cap clears "
                             "itself on the first green tick"}

    last = state.get("last_recovery_at")
    cooldown = getattr(_dw, "DISPATCHER_RECOVER_COOLDOWN_SECONDS", 1800)
    if isinstance(last, (int, float)):
        if now is not None:
            age = now - last
        else:
            import time as _time
            age = _time.time() - last
        parts.insert(0, f"last restart {age:.0f}s ago")
        if 0 <= age < cooldown:
            parts.append(f"cooling ({cooldown - age:.0f}s cooldown left)")
        else:
            parts.append("cooldown expired — armed for the next wedge")

    last_incident = state.get("last_incident")
    if isinstance(last_incident, dict) and last_incident and \
            last_incident.get("dispatchable") is False:
        parts.append(f"incident latch SET for non-dispatchable stall "
                     f"'{last_incident.get('signature')}' (no further "
                     f"restarts for it)")

    if not last and not parts:
        detail = "armed — no restart recorded yet (self-heal will act on a " \
                 "confirmed wedge)"
    else:
        detail = "; ".join(parts)
    return {"name": "dispatcher_self_heal", "ok": True, "detail": detail}


# ---------------------------------------------------------------------------
# W4 — the four blind spots of 2026-12-15 (t_8da156b4)
# ---------------------------------------------------------------------------
# Measured on 2026-12-15: ``hscc verify`` printed ALL GREEN while (a) an
# orch-waker board pointed at a profile with NO pane and failed ~2,200 wakes
# on an endless 30 s retry, (b) the proxy watchdog's replay streak sat at its
# cap with :4000 refusing connections, and (c) drift-heal recreated one
# still-loading unit (.247) every 10 minutes — 6 recreates/hour, forever.
# None of those three conditions had a row. "verify green" was NOT proof of
# correct wiring, and the fix for a silent failure is never a louder log —
# it is a check that fails when the condition is present. Each row below
# keeps the established three-state vocabulary (True / False / None =
# UNVERIFIED, never green), never raises, and takes its ambient reads as
# injectable seams so tests drive fakes, never the operator's tmux,
# ~/.hscc or git history.
# ---------------------------------------------------------------------------


def _waker_board_activity(db_path, now, recent_window_s):
    """``{"open": int, "recent": int}`` for one board DB, or raises.

    ``open`` is the EXACT non-terminal predicate autodown._probe_active uses
    (the set "that blocks autodown" — one active-card definition, never a
    second one that drifts). ``recent`` counts task_events inside the window:
    a card that just moved to ``done``/``archived`` still owes the
    orchestrator a wake, so a board whose only activity is fresh events is
    NOT exempt from having a live pane.
    """
    import sqlite3 as _sqlite3
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    conn = _sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        open_row = conn.execute(
            "SELECT COUNT(*) FROM tasks "
            "WHERE status IS NULL "
            "   OR status NOT IN ('done', 'archived', 'blocked')").fetchone()
        try:
            recent_row = conn.execute(
                "SELECT COUNT(*) FROM task_events WHERE created_at >= ?",
                (now - recent_window_s,)).fetchone()
        except _sqlite3.Error:
            recent_row = (0,)   # board predates the events table
    finally:
        conn.close()
    return {"open": int(open_row[0] if open_row else 0),
            "recent": int(recent_row[0] if recent_row else 0)}


def check_waker_panes(boards_fn=None, activity_fn=None, resolve_fn=None,
                      pane_fn=None, config_fn=None, paused_fn=None,
                      exempt_fn=None, now=None, recent_window_s=None):
    """Fail-closed: every board with open or recently-moved cards must have a
    LIVE pane for its resolved waker target — and a missing pane NAMES the board.

    The 2026-12-15 miss: board ``orchpad`` resolved to ``orchpad-orch``, which
    had no pane; the waker failed ~2,200 deliveries on an endless 30 s retry
    and NO verify row noticed. The waker's own paneless-skip is deliberately
    fail-OPEN (a transient tmux hiccup must not silence a board) — that is
    correct for the waker and wrong for a health check: this row is the
    fail-CLOSED observer beside it.

    Verdict per board that is not paused/skip_boards and has ``open`` cards or
    ``recent`` events:
      * target unresolvable (no orch_map entry, no existing ``<board>-orch``
        profile)              -> FAIL, names the board (nothing can ever
        reach it: this is the waker being structurally inert);
      * 0 live panes for the target, and the target is neither a RETIRED
        profile nor the legacy cluster identity (the waker's own two skip
        exemptions — a lane with no REPL *expected* is not a fault)
                              -> FAIL, names the board AND the target;
      * >= 1 live pane        -> pass.

    Blindness is UNVERIFIED (``ok=None``), never a silent pass and never a
    false red: enumeration unreachable, a board DB unreadable, or pane
    discovery raising (the ambiguous two-servers refusal included) each name
    what could not be asserted. A host where NO board needs a wake is green —
    a fresh install has no orchestrator traffic yet.

    Seams (all default to the waker's OWN wiring — board enumeration,
    resolve_orch with the operator's ``orch_map``, one
    ``repl_inject.hermes_panes()`` sweep, the paneless exemption — so this
    check can never drift from the waker it observes):
    ``boards_fn``, ``activity_fn``, ``resolve_fn``, ``pane_fn``,
    ``config_fn``, ``paused_fn``, ``exempt_fn``, ``now``, ``recent_window_s``.
    """
    import time as _time
    from . import orch_waker

    if now is None:
        now = _time.time()
    if recent_window_s is None:
        recent_window_s = float(os.environ.get("HSCC_WAKE_RECENT_S", "86400"))

    if boards_fn is None:
        # Quiet view of the SAME single enumeration the waker uses
        # (autodown.board_db_paths — hermes owns board discovery). quiet=True
        # because this row is a pure observer: a failed LOOK must not append
        # to ~/.hscc/daemon.log (t_cc7b6023's pin: `hscc verify --json`
        # writes nothing into the home). The state memo is still recorded,
        # so the UNVERIFIED detail can name the real reason. The waker's
        # own board_enumeration keeps the WARN — a daemon whose boards went
        # unenumerable IS a tick-worthy event; a CLI observer asking "is it?"
        # is not.
        from . import autodown
        paths = autodown.board_db_paths(quiet=True)
        state = autodown.kanban_check_state()
        if not paths and (state is None or state.get("ok") is False):
            return {"name": "waker_panes", "ok": None,
                    "detail": "unverified: board enumeration unreachable — "
                              "cannot assert pane coverage for any board"
                              + (f" ({state.get('reason')})" if state else "")}
        boards = {str(slug): db for slug, db in paths.items()
                  if db and os.path.exists(os.path.expanduser(db))}
    else:
        boards = boards_fn()

    cfg = (config_fn or orch_waker.load_config)()
    skip = set(cfg.get("skip_boards") or ()) | set(
        (paused_fn or orch_waker.read_paused)())
    orch_map = cfg.get("orch_map") or {}

    def _default_resolve(board):
        return (resolve_fn or orch_waker.resolve_orch)(
            board, orch_map=orch_map)

    # One pane sweep for the whole table (same budget discipline as
    # make_paneless_checker: discovery is per-pass, never per-board).
    panes, blind = None, None
    def _panes():
        nonlocal panes, blind
        if panes is not None or blind is not None:
            return panes, blind
        try:
            plist = (pane_fn or _waker_hermes_panes)() or []
        except Exception as exc:  # noqa: BLE001 — unknown, never "zero panes"
            blind = f"pane discovery failed: {type(exc).__name__}: {exc}"
            return None, blind
        counts = {}
        for p in plist:
            prof = str((p or {}).get("profile") or "")
            counts[prof] = counts.get(prof, 0) + 1
        panes = counts
        return panes, None

    issues, unverified, skipped, checked, excused = [], [], 0, 0, 0
    for board in sorted(boards):
        if board in skip:
            skipped += 1
            continue
        try:
            act = (activity_fn or _waker_board_activity)(
                boards[board], now, recent_window_s)
        except Exception as exc:  # noqa: BLE001 — blindness, not a verdict
            unverified.append(f"{board}: board DB unreadable ({exc})")
            continue
        if not act.get("open") and not act.get("recent"):
            continue
        checked += 1
        target = _default_resolve(board)
        if not target:
            issues.append(f"{board}: {act['open']} open / {act['recent']} "
                          "recent card event(s) but NO resolvable orch "
                          "target (no orch_map entry, no existing "
                          f"'{board}-orch' profile) — the waker can never "
                          "reach this board")
            continue
        counts, blind_now = _panes()
        if blind_now:
            return {"name": "waker_panes", "ok": None,
                    "detail": f"unverified: {blind_now} — cannot prove or "
                              "disprove a live pane for any board"}
        if counts.get(str(target), 0):
            continue
        if exempt_fn is None:
            exempt = orch_waker.paneless_reason(
                0,
                retired=orch_waker.profile_is_retired(target),
                legacy_identity=orch_waker.legacy_cluster_identity(
                    target, board))
        else:
            exempt = exempt_fn(board, target)
        if exempt:
            excused += 1
            continue
        issues.append(f"{board}: {act['open']} open / {act['recent']} recent "
                      f"card event(s) but target '{target}' has 0 live panes")

    if issues:
        return {"name": "waker_panes", "ok": False,
                "detail": f"{len(issues)} board(s) need a waker pane with no "
                          "live target pane: " + "; ".join(issues),
                "next_step": "open the orchestrator pane for each named "
                             "target (tmux layout) or map/skip the board: "
                             "hscc orch waker config"}
    if unverified:
        return {"name": "waker_panes", "ok": None,
                "detail": "unverified: " + "; ".join(unverified)}
    note = f"{checked} board(s) needing a wake all have a live pane"
    if excused:
        note += f" ({excused} exempt: retired/legacy identity)"
    if skipped:
        note += f" ({skipped} paused/skipped)"
    return {"name": "waker_panes", "ok": True, "detail": note}


def _waker_hermes_panes():
    """Live pane list via the waker's OWN repl loader (None module raises —
    "discovery unavailable" is blindness, not "zero panes", and the caller
    renders it UNVERIFIED)."""
    from . import orch_waker
    module = orch_waker.load_repl_inject()
    if module is None:
        raise RuntimeError("repl_inject not importable")
    return module.hermes_panes()


def check_proxy_watchdog(state_read_fn=None, bind_probe=None, cap=None):
    """The proxy watchdog's OWN health: replay streak not at cap, :4000 bound.

    ``check_proxy`` asks the serving question ("does /v1/models answer?").
    This row asks the supervision question: is the REPAIR machinery still
    trying, and is the port even listening? The 2026-12-15 miss: the replay
    verified the port inside a 20 s window while a cold proxy needs ~60 s to
    bind, every replay "failed", the durable streak climbed to
    ``PROXY_RELAUNCH_MAX_CONSECUTIVE`` (96) and the watchdog STOPPED
    replaying — a dead :4000 with a supervisor that had given up, and no row
    named it.

    Two facts, either one red:
      * ``relaunch_streak >= PROXY_RELAUNCH_MAX_CONSECUTIVE`` — the watchdog
        is at its give-up cap (reading the daemon's own proxy stream row,
        the same key ``_proxy_relaunch_streak`` writes — one definition);
      * nothing is listening on :4000 — a plain TCP connect to the port
        (injectable; a bound-but-not-yet-serving proxy passes THIS row and
        still fails ``check_proxy`` honestly).

    During an intentional autodown window or a confirmed deliberate
    ``cluster down`` the proxy is down BY DESIGN and both facts are expected
    — the row reports the excuse by name, exactly like ``check_proxy``
    (same two helpers, judged in the same order, so wording cannot drift).
    A missing proxy stream row is UNVERIFIED: a daemon that has never run
    has no streak to report, and "never supervised" is not "supervised and
    healthy".
    """
    window_verdict = _intentional_window_verdict()
    if window_verdict:
        return {"name": "proxy_watchdog", "ok": True,
                "detail": f"{_intentional_window_label(window_verdict)}: "
                          "watchdog replaying nothing is expected"}
    stay_down = _stay_down_probe_verdict(("proxy",))
    if stay_down:
        return {"name": "proxy_watchdog", "ok": True,
                "detail": f"{stay_down}: watchdog replaying nothing is "
                          "expected"}

    if cap is None:
        cap = (_health.PROXY_RELAUNCH_MAX_CONSECUTIVE
               if _health is not None else 96)

    reader = state_read_fn
    if reader is None:
        from . import state as _state
        reader = _state.read_state
    try:
        data = reader("proxy")
    except Exception as exc:  # noqa: BLE001 — cannot read is not "healthy"
        return {"name": "proxy_watchdog", "ok": None,
                "detail": f"unverified: proxy stream row unreadable ({exc})"}
    if not isinstance(data, dict) or "relaunch_streak" not in data:
        return {"name": "proxy_watchdog", "ok": None,
                "detail": "unverified: no proxy stream row with a "
                          "relaunch_streak — the daemon's proxy supervisor "
                          "has never reported here"}

    try:
        streak = int(data.get("relaunch_streak") or 0)
    except (TypeError, ValueError):
        streak = cap          # garbage streak reads as AT the cap, never 0
    issues = []
    if streak >= cap:
        err = str(data.get("last_error") or "").strip()
        issues.append(f"replay streak {streak} at cap {cap} — the watchdog "
                      "has STOPPED replaying"
                      + (f" (last error: {err[:120]})" if err else ""))

    if bind_probe is None:
        port = (_health.PROXY_PORT if _health is not None else 4000)
        def bind_probe():
            import socket
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2):
                    return True
            except OSError:
                return False
    try:
        bound = bool(bind_probe())
    except Exception as exc:  # noqa: BLE001
        return {"name": "proxy_watchdog", "ok": None,
                "detail": f"unverified: :4000 bind probe failed ({exc})"}
    if not bound:
        issues.append("nothing listening on :4000")

    if issues:
        return {"name": "proxy_watchdog", "ok": False,
                "detail": "; ".join(issues),
                # F4 (AUDIT-proxy-watchdog): the replay log's WRITER is
                # health._proxy_spawn_detached — os.path.join(STATE_DIR,
                # PROXY_REPLAY_LOG_NAME), i.e. ~/.hscc/state/proxy-replay.log.
                # This next_step used to name ~/.hscc/logs/... — a path where
                # the file is NOT (measured: the state path exists, the logs
                # path does not), sending an operator mid-outage to a
                # nonexistent file.
                "next_step": "check the replay log "
                             "(~/.hscc/state/proxy-replay.log) and the proxy "
                             "stream row ~/.hscc/state/proxy.json"}
    return {"name": "proxy_watchdog", "ok": True,
            "detail": f"watchdog healthy: replay streak {streak}/{cap}, "
                      ":4000 bound"}


def check_proxy_tcc(state_read_fn=None):
    """The macOS Local Network (TCC) blackout has NOT been recorded against
    the proxy — and when it has, the row NAMES the condition.

    The W4 doctrine applied to the 4-sighting class (the morning outage,
    11-10, 11-18, post-2.21.0 bootstrap): a fault that survives three
    outages unnamed gets rebooted away each time and re-learnt at the next
    one. ``check_proxy`` now classifies the shape itself — a fresh
    Errno-65/'No route to host' signature in the live litellm.log, or a
    failed through-proxy completion while every backend /health answered
    200 — and stamps ``tcc_blackout`` on its own stream row. This row
    reads that ONE definition (never re-derives a second classifier) and
    fails loud, naming it, while the condition stands.

    Three states, never a silent pass:
      * row absent / unreadable                     -> UNVERIFIED (a
        daemon that never reported has no evidence either way);
      * ``tcc_blackout`` true on the last row       -> FAIL, condition
        named verbatim as ``health.PROXY_TCC_ALARM``;
      * anything else                               -> green.
    """
    name = "proxy_tcc"
    reader = state_read_fn
    if reader is None:
        from . import state as _state
        reader = _state.read_state
    try:
        data = reader("proxy")
    except Exception as exc:  # noqa: BLE001 — cannot read is not "no blackout"
        return {"name": name, "ok": None,
                "detail": f"unverified: proxy stream row unreadable ({exc})"}
    if not isinstance(data, dict):
        return {"name": name, "ok": None,
                "detail": "unverified: no proxy stream row — the daemon's "
                          "proxy check has never reported, so no TCC "
                          "verdict can be asserted"}
    # The TCC classifier has NEVER run: no tcc_blackout key AND no
    # completion key of its own. The completion probe is the PRIMARY
    # detector (the log signature only corroborates an already-red tick),
    # so a row predating it carries no evidence either way —
    # UNVERIFIED. A row that DID run the probe and recorded no blackout
    # IS the evidence of none: green.
    if not data.get("tcc_blackout") and "completion" not in data:
        return {"name": name, "ok": None,
                "detail": "unverified: the proxy row carries neither "
                          "tcc_blackout nor a completion verdict — the TCC "
                          "classifier has never run against it"}
    if data.get("tcc_blackout"):
        alarm = (_health.PROXY_TCC_ALARM if _health is not None
                 else "proxy lost Local Network permission (TCC)")
        detail = str(data.get("tcc_detail") or alarm)
        return {"name": name, "ok": False,
                "detail": f"{alarm} — {detail} (last proxy row "
                          f"{data.get('last_check')})",
                "next_step": "System Settings > Privacy & Security > Local "
                             "Network: re-grant access to the proxy's owning "
                             "app, then let the daemon relaunch it from its "
                             "own LaunchAgent context — a relaunch from a "
                             "foreign Terminal/replay context re-loses the "
                             "grant (the TCC-blind orphan class)"}
    return {"name": name, "ok": True,
            "detail": "no TCC blackout recorded on the proxy stream "
                      f"(last proxy check {data.get('last_check')})"}


#: Recreate actions per node per hour above which "self-healing" is really a
#: loop. Measured bound for the 2026-12-15 .247 loop: 6/hour (one unit
#: recreated every 10 min while still loading, for hours). The per-path
#: cooldowns floor legitimate pacing at 6/hour per PATH (10 min default) —
#: a 10-min cooldown knob was itself on the incident list, which is exactly
#: the "sane bound" judgement this row owns. 3/hour sits above a
#: one-time-repair-plus-retry pattern and far below a loop; it is an
#: operator-editable knob, not a hidden constant.
try:
    from . import guard_env as _guard_env
except Exception:  # pragma: no cover - import-time safety, as _serving above
    _guard_env = None


def _drift_heal_hourly_bound():
    """Finding 8 (card t_ed79b832): a bad value keeps the default.

    verify.py must survive being path-loaded without a package (the
    ``_serving``/``_health`` guards above are the precedent); with no
    package, no validated reader exists, and the old bare ``int()`` here
    would crash the module at import on a typo — the default stands
    instead. With the package present, a bad value WARNs and defaults.
    """
    if _guard_env is None:
        return 3
    return _guard_env.read_int("HSCC_DRIFT_HEAL_HOURLY_BOUND", 3)


DRIFT_HEAL_HOURLY_BOUND = _drift_heal_hourly_bound()


def check_drift_heal_loop(snapshot_fn=None, now=None, bound=None):
    """Drift-heal is not looping: heal actions per node per hour <= bound.

    The F5 breaker counts strikes in a 15-minute window — tuned for the
    2026-10-14 incident's ~60 s storm, where a node was attacked dozens of
    times in 35 minutes. A unit recreated every 10 minutes is 1.5 strikes per
    breaker window: invisible to the breaker by design, yet 6/hour around the
    clock — the 2026-12-15 .247 loop, where a still-loading unit was stopped
    and recreated every cooldown tick for 8 hours. Slow loops are the class
    the 15-minute breaker structurally cannot see, and "verify" printed
    green through all of it.

    Reads the SAME durable strike ledger the breaker uses
    (``heal_breaker.snapshot`` — one ledger, never a second bookkeeping
    file), at a 1-hour window. Any node above ``bound`` actions/hour fails,
    by name. The ledger is per-node and counts EVERY heal action (worker
    auto-heal and proxy-drift repair alike) — that superset is deliberate:
    whichever path is looping, the node is being attacked, and a check that
    only watched drift-repair would re-open the hole for the other path.

    ``bound`` defaults to :data:`DRIFT_HEAL_HOURLY_BOUND`; a missing ledger
    is "no heal actions recorded" (green — the loop would have to strike to
    be counted); an unreadable snapshot is UNVERIFIED, never green.
    """
    from . import heal_breaker

    if bound is None:
        bound = DRIFT_HEAL_HOURLY_BOUND
    window_s = 3600.0
    try:
        snap = (snapshot_fn or heal_breaker.snapshot)(
            now=now, window=window_s)
    except Exception as exc:  # noqa: BLE001
        return {"name": "drift_heal_loop", "ok": None,
                "detail": f"unverified: heal ledger unreadable ({exc})"}
    nodes = (snap or {}).get("nodes") or []
    offenders = [n for n in nodes
                 if isinstance(n.get("strikes"), int) and n["strikes"] > bound]
    if offenders:
        named = ", ".join(f"{n['node']}: {n['strikes']}/h" for n in offenders)
        return {"name": "drift_heal_loop", "ok": False,
                "detail": f"heal loop: {named} — above the bound of "
                          f"{bound}/h. A repair path is re-striking on a "
                          f"cadence, not repairing.",
                "next_step": "hscc heal-status; find the repeating actor in "
                             "~/.hscc/daemon.log for the named node"}
    total = sum(int(n.get("strikes") or 0) for n in nodes)
    if total:
        detail = (f"no node above {bound} heal actions/hour "
                  f"({total} in the last hour across {len(nodes)} "
                  "node(s) recorded)")
    else:
        detail = (f"no heal actions recorded in the last hour — no loop "
                  f"(bound {bound}/h)")
    return {"name": "drift_heal_loop", "ok": True, "detail": detail}


def _git_rev_list_count(repo, rev_range, run=None, timeout=20):
    """``(count, error)`` for ``git rev-list --count <rev_range>`` in ``repo``."""
    runner = run or (lambda argv, timeout: _capture(argv, timeout=timeout))
    rc, out = runner(["git", "-C", repo, "rev-list", "--count", rev_range],
                     timeout)
    if rc != 0:
        return None, _first_line(out)
    try:
        return int(out.strip().splitlines()[0]), None
    except (ValueError, IndexError):
        return None, f"unparseable rev-list output: {out[:80]!r}"


def check_unreleased_commits(repo_root=None, installed_version=None,
                             git_run=None):
    """WARN (never fail): how many merged-but-UNRELEASED commits origin/main
    carries beyond the installed release.

    2026-12-15 measured 16: fixes merged to main (queue_landed wakes #994,
    inject busy-marks #996, the bootstrap guards #998/#999) while the
    installed release was 2.20.0 and the whole fleet — orchestrators
    included — ran without them. Nothing in verify said so; the drift rows
    compare deployed-vs-RELEASED and repo-vs-deployed, never
    installed-vs-trunk, so a correct-by-both-comparisons install could still
    be silently missing the fixes the team had already merged.

    WARN by design: trunk being ahead of a release is NORMAL, not a fault —
    a FAIL here would train the operator to ignore the table. The row just
    makes the number visible, with the range named so it is checkable.

    Two reads, both injectable and both pure-local: the installed version is
    the RELEASED payload's own VERSION file (:func:`_released_payload_root`
    — the same source ``deployed_vs_released`` trusts), and the count is
    ``git rev-list --count v<installed>..origin/main`` in the repo tree. It
    NEVER fetches: the count is against the last-fetched ``origin/main``,
    and a missing tag / missing ref / non-repo install reports UNVERIFIED
    naming what was missing, never a fabricated zero.
    """
    if repo_root is None:
        repo_root = _repo_root()
    if installed_version is None:
        released = _released_payload_root()
        if released is None:
            return {"name": "unreleased_commits", "ok": None,
                    "detail": "unverified: no released payload found — the "
                              "installed version is unknown",
                    "next_step": "install the release, or set "
                                 "$HSCC_RELEASED_PAYLOAD"}
        installed_version = _released_payload_version(released)
        if installed_version == "?":
            return {"name": "unreleased_commits", "ok": None,
                    "detail": "unverified: released payload has no VERSION "
                              "file — the installed version is unknown"}

    tag = f"v{installed_version}"
    if not os.path.isdir(os.path.join(repo_root, ".git")):
        return {"name": "unreleased_commits", "ok": None,
                "detail": f"unverified: {repo_root} is not a git checkout — "
                          "cannot compare against origin/main"}
    count, err = _git_rev_list_count(repo_root, f"{tag}..origin/main",
                                     run=git_run)
    if err:
        return {"name": "unreleased_commits", "ok": None,
                "detail": f"unverified: git {tag}..origin/main failed: {err} "
                          "(is the release tag fetched? is origin/main "
                          "stale?)"}
    if count == 0:
        return {"name": "unreleased_commits", "ok": True,
                "detail": f"installed {installed_version} == origin/main "
                          "(no merged-but-unreleased commits)"}
    return {"name": "unreleased_commits", "ok": True,
            "detail": f"WARN: {count} merged-but-unreleased commit(s) on "
                      f"origin/main beyond installed {installed_version} "
                      f"({tag}..origin/main) — fixes are merged but not "
                      "running until the next release/deploy"}


def run_all(**overrides):
    """Run all checks, returning aggregated results.

    Accepts keyword overrides that match the parameter names of each check
    function. Returns {\"checks\": [...], \"ok\": bool}.
    """
    checks = [
        check_plugins,
        check_multiplex,
        check_daemon_streams,
        # t_291ced43: informational last-completed-call ages (○ = unknown).
        # Detection + visibility only — this row is never red by itself.
        check_stream_silence_visibility,
        check_proxy,
        check_proxy_router_settings,
        check_config_wiring,
        check_profile_endpoints,
        check_provider_routing,
        check_declaration_agreement,
        check_api_routes,
        check_chat_roundtrip,
        check_plugin_payload,
        # GAP-E-2: deployed-vs-released drift (the check_plugin_payload
        # self-diff hole) — a different check, not check_plugin_payload with
        # a different argument: its reference tree is the RELEASED keg
        # payload, never this file's own tree.
        check_deployed_vs_released,
        check_project_chat_ready,
        # GAP-F-6 (audit F): the autodown idle interlocks — clear / holding /
        # UNEVALUABLE (the #135 fail-safe-to-up that silently keeps the
        # cluster scaled up) — read from the daemon's persisted snapshot.
        check_autodown_interlock,
        # GAP-F-7 (audit F): the dispatcher wedge self-heal latch
        # (armed / fired / cooling / gave-up) — read-only off
        # ~/.hscc/dispatcher_recover.json.
        check_dispatcher_self_heal,
        # W4 (t_8da156b4, 2026-12-15 blind spots): the four rows that were
        # GREEN-less while the proxy watchdog sat at its replay cap, .247
        # looped recreates every 10 min, an orch board had no pane, and the
        # installed release lagged 16 merged commits.
        check_waker_panes,
        check_proxy_watchdog,
        # t_15be1560: the named TCC blackout — the daemon's own classifier's
        # verdict, failed loud and named while the condition stands.
        check_proxy_tcc,
        check_drift_heal_loop,
        check_unreleased_commits,
    ]

    results = []
    for check_fn in checks:
        import inspect
        sig = inspect.signature(check_fn)
        params = set(sig.parameters.keys())
        kwargs = {k: v for k, v in overrides.items() if k in params}
        results.append(check_fn(**kwargs))

    # ok is None ⇒ UNVERIFIED, not failed. A check that could not run (no repo
    # tree to parse, serving.json absent) must not turn the overall verdict
    # red: "I could not check this" is not "this is broken", and conflating
    # them teaches the operator to ignore a red verdict.
    return {
        "checks": results,
        "ok": all(r["ok"] is not False for r in results),
        "unverified": [r["name"] for r in results if r.get("ok") is None],
    }
