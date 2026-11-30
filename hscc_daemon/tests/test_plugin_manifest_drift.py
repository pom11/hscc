"""GAP-A-7: plugin.yaml `provides_tools` must not drift from the registry.

Audit A GAP-A-7: ``hscc-cluster/plugin.yaml`` declared 13 tools while
``__init__.py`` registered 23 (orch_message, apply_template, list_templates,
fleet_stats, … all missing). Under-declaration is not cosmetic: Hermes reads
``provides_tools`` to advertise a plugin's tools (``hermes tools``,
plugin_catalog, deferred-platform tool registration), so the manifest is a
contract — and a manifest that lies is exactly the class of gap audits kept
rediscovering (docs/audits GAP-A-7; the deployed-payload twin is GAP-F-8,
covered by test_verify_cluster_tools.py).

The rule asserted here, per plugin dir that carries BOTH a plugin.yaml and an
__init__.py:

    set(provides_tools) == set(names registered by register(ctx))

in both directions — under-declaration (the audit finding) and
over-declaration (which would make ``verify.check_plugins`` demand tools the
registry cannot deploy). The registry is the source of truth: a table that
exists but is NOT summed into the register() loop is not a registration, so
the parse resolves names through the tables the loop actually concatenates.

Parses only — never imports the plugin (hyphenated dirs aren't importable)
and never touches ~/.hscc, the fleet, or the network. The name/manifest
parsers are imported from ``hscc_daemon.verify`` itself: one implementation,
so the drift test cannot pass on a private parser while the shipped check
uses a diverging one (the single-implementation rule the address guard and
guard_posture tests enforce elsewhere).

Skipped (not silently vacuous) when the tree is not the repo layout: the
deployed layout's plugins dir also carries third-party plugins this repo
makes no promises about.
"""

import re
from pathlib import Path

import pytest

from hscc_daemon.verify import _manifest_tools, _registered_tool_names

REPO = Path(__file__).resolve().parents[2]

# The repo layout is the only layout this contract is written for: the
# deployed tree under ~/.hermes/plugins is a mix of this repo's payloads and
# third-party plugins, and its drift story is check_plugins' deployed-payload
# leg (test_verify_cluster_tools.py), not this file.
if not (REPO / "scripts" / "run_tests.sh").is_file():
    pytest.skip("not the repo layout — manifest-vs-registry is a repo promise",
                allow_module_level=True)


def _plugin_dirs():
    """Repo dirs carrying a plugin.yaml (the manifest side of the contract)."""
    return sorted(d for d in REPO.iterdir()
                  if d.is_dir() and not d.name.startswith((".", "_"))
                  and (d / "plugin.yaml").is_file())


def _registered_names(init_text):
    """Every tool name register(ctx) registers: the `_*_TOOLS` tables it
    concatenates (via verify's own parser) plus any direct
    ``ctx.register_tool(name="…")`` call (the sparkrun-hermes shape — a single
    tool registered without a table).

    A table defined but never summed into the register() loop is NOT a
    registration and is reported by a separate assertion below, so "what the
    tables say" and "what the loop registers" cannot quietly diverge here."""
    names = set(_registered_tool_names(init_text))
    names.update(re.findall(
        r"""register_tool\(\s*\n?\s*name\s*=\s*["']([\w.\-]+)["']""", init_text))
    return names


def _registered_hook_names(init_text):
    """Hook names register(ctx) subscribes to: every ``register_hook("name", …)``
    call in the file.

    Lives here rather than in ``hscc_daemon.verify`` because verify has no
    hook leg (its deployed-payload check asserts tools + module files only),
    so the single-implementation rule that forces the tool parsers to be
    imported from verify has no hook counterpart yet. If verify ever gains a
    hook leg, this parser moves there for the same reason the tool ones are
    imported.
    """
    return set(re.findall(
        r"""register_hook\(\s*\n?\s*["']([\w.\-]+)["']""", init_text))


def _manifest_hooks(plugin_dir):
    """`provides_hooks` names from a plugin.yaml (line scan — same no-PyYAML
    shape as verify's `_manifest_tools`; this suite parses only, never imports).

    Returns (declared_names, declared_explicitly):

    - ``provides_hooks:`` present → its names, ``explicit=True``. The full
      both-direction contract applies.
    - only the legacy ``hooks:`` alias present (Hermes accepts it as the same
      field: ``data.get("provides_hooks", data.get("hooks"))``) → its names,
      ``explicit=False``. Under-declaration is still checked — a hook that
      registers must be listed either way — but NOT over-declaration: the
      legacy spelling predates the doctor WARN and carries looser intent (the
      memori/memory-provider manifests use it for a provider method, not a
      plugin-hook subscription), so tightening it is a separate call, not
      something to decide silently from a test.
    - neither → ``(None, False)`` — no hooks expected to register.
    """
    text = (Path(plugin_dir) / "plugin.yaml").read_text()
    names, inside, explicit = set(), False, False
    for line in text.splitlines():
        if line.startswith("provides_hooks:"):
            inside, explicit = True, True
            continue
        if line.startswith("hooks:"):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s+-\s*([\w.\-]+)\s*$", line)
            if m:
                names.add(m.group(1))
            elif line.strip() and not line.startswith((" ", "\t")):
                inside = False
    return (names or None), explicit


def _tables_reached_by_register_loop(init_text):
    """Names of every `_*_TOOLS = [` table defined in the file, and which of
    them appear in the register() loop's concatenated expression."""
    defined = set(re.findall(r"^(\w*_TOOLS)\s*=\s*\[", init_text, re.MULTILINE))
    m = re.search(r"def register\(ctx.*?(?=\ndef |\Z)", init_text, re.DOTALL)
    body = m.group(0) if m else ""
    # Only the concatenation counts as registration; a table named in a
    # comment in the body would false-satisfy, so match `+ TABLE` /
    # `(TABLE` shapes in the loop's expression, not prose.
    reached = {t for t in defined if re.search(
        r"[+(]\s*" + t + r"\b", body) or re.search(r"\b" + t + r"\s*\+", body)}
    return defined, reached


ALL_PLUGIN_DIRS = _plugin_dirs()
MANIFESTED = [d for d in ALL_PLUGIN_DIRS if (d / "plugin.yaml").is_file()
              and (d / "__init__.py").is_file()]


def test_repo_census_nonempty():
    """Guard the guard: this file's contract only means something if the
    census actually found the plugin dirs (a bad path anchor would 'pass' by
    checking nothing)."""
    assert {d.name for d in MANIFESTED} >= {"hscc-cluster", "sparkrun-hermes"}, \
        f"expected the two tool-registering plugins, found: {[d.name for d in MANIFESTED]}"


@pytest.mark.parametrize("plugin_dir", MANIFESTED,
                         ids=lambda d: d.name)
def test_manifest_matches_registered_tools(plugin_dir):
    """`provides_tools` == the tools register(ctx) registers — both ways."""
    init_text = (plugin_dir / "__init__.py").read_text()
    registered = _registered_names(init_text)
    declared = _manifest_tools(str(plugin_dir))

    missing = sorted(registered - declared)   # GAP-A-7: manifest lies low
    extra = sorted(declared - registered)     # manifest promises the impossible
    assert not missing, (
        f"{plugin_dir.name}/plugin.yaml under-declares {len(missing)} registered "
        f"tool(s): {missing}. The __init__.py registry is the source of truth; "
        "add them to provides_tools (hermes advertises tools from this list)."
    )
    assert not extra, (
        f"{plugin_dir.name}/plugin.yaml over-declares {len(extra)} tool(s) no "
        f"register() call produces: {extra}. Either register them or drop them "
        "from provides_tools — verify.check_plugins demands every declared tool "
        "in the deployed payload."
    )


@pytest.mark.parametrize("plugin_dir", MANIFESTED,
                         ids=lambda d: d.name)
def test_every_tools_table_reaches_the_register_loop(plugin_dir):
    """The table-vs-loop gap that would make the manifest test above lie:
    a `_*_TOOLS` table defined but not concatenated into register() registers
    nothing, so the manifest must NOT list its tools. Pin every defined table
    into the loop — that is the invariant the manifest mirrors."""
    defined, reached = _tables_reached_by_register_loop(
        (plugin_dir / "__init__.py").read_text())
    unreachable = sorted(defined - reached)
    assert not unreachable, (
        f"{plugin_dir.name}/__init__.py defines tool tables the register() "
        f"loop never concatenates: {unreachable}. They register nothing, so "
        "either wire them into the loop or delete them (the manifest is "
        "asserted against what actually registers)."
    )


def test_cluster_manifest_is_exactly_the_30_registered_tools():
    """The concrete GAP-A-7 receipt: the manifest and the registry are the same
    set, at the count that set currently has. If this count changes
    intentionally, the per-table tests above are the generic contract — update
    the number here knowingly, never by drift.

    Amended 23 -> 26 by t_c28f4f14: `node_pause` / `node_resume` (in `_OPS_TOOLS`)
    and `node_paused` (in `_READ_TOOLS`), the agent half of `hscc node ...`.
    All three are in a table the register() loop concatenates and are declared
    in plugin.yaml, so both directions of the contract above hold.

    Amended 26 -> 27 by t_c036808c: `autodown_status` (in `_READ_TOOLS`), the
    read-only agent half of `hscc autodown`. The four MUTATING verbs
    (enable/disable/wake/cancel) are deliberately NOT in the count — the audit
    (docs/audits/2026-11-23-agent-surface.md §2.4) closed that door.

    Amended 27 -> 28 by t_96134d32: `merge_queue_status` (in `_READ_TOOLS`), the
    read-only agent half of `hscc merge-queue`. The six MUTATING verbs
    (add/remove/pause/resume/enable/disable) are deliberately NOT in the count —
    the queue force-pushes and squash-merges, so an agent-writable merge door is
    a self-merge path (docs/audits/2026-11-23-agent-surface.md D8).

    Amended 28 -> 29 by t_7f570861: `doctor` (in `_READ_TOOLS`), the read-only
    findings of the preflight doctor. The one MUTATING mode of that door is
    deliberately NOT in the count: `--fix` calls `run_doctor_fix` →
    `enable_plugins.enable` and rewrites the operator's `config.yaml`, so repair
    stays CLI-only. Note §12.2's ruling on D11 — the *HTTP route* was refused
    ("it reads this host's trees"); "the read-only agent *tool* is a different
    surface and stands", which is what this row now counts.

    Amended 29 -> 30 by t_14b86753: `heal_status` (in `_READ_TOOLS`), the
    read-only agent half of `hscc heal-status`. `heal-clear` is deliberately
    NOT in the count — clearing a breaker re-arms the daemon's repair paths, so
    it stays an operator CLI verb (docs/audits/2026-11-23-agent-surface.md D4).

    Amended 30 -> 31 by t_c920b0ca: `main_status` (in `_READ_TOOLS`), the
    read-only agent half of `hscc main status` + `hscc orch waker status`. The
    lifecycle verbs (`start`, `wakeups`, and any rename) are deliberately NOT in
    the count — an agent that can spawn, re-attach or re-schedule the operator's
    main orchestrator is the door this tool exists to withhold.

    Amended 31 -> 32 by t_e4e700fd: `orchpad_overview` (in `_ORCH_TOOLS`), a
    read-only passthrough of orchpad's own `show --all-under --json` (the
    operator re-scope keeps the cross-pad logic in orchpad; this tool only
    surfaces its JSON for the main orchestrator).
    """
    declared = _manifest_tools(str(REPO / "hscc-cluster"))
    assert len(declared) == len(_registered_names(
        (REPO / "hscc-cluster" / "__init__.py").read_text())) == 32
    for previously_missing in ("orch_message", "apply_template", "list_templates",
                               "preview_template", "fleet_stats", "cluster_verify",
                               "cluster_throughput", "autoscale_advice",
                               "discovery_status", "nas_status"):
        assert previously_missing in declared, \
            f"GAP-A-7 regression: {previously_missing} dropped from the manifest"
    # The node-pause trio is part of the manifest now, not just the registry.
    for node_pause_tool in ("node_pause", "node_resume", "node_paused"):
        assert node_pause_tool in declared, \
            f"t_c28f4f14 regression: {node_pause_tool} missing from the manifest"
    # The autodown read is part of the manifest too, and the mutating half of
    # the verb group must stay out of it (the audit's verdict, asserted here so
    # a future "just add enable" edit has to edit this line to pass).
    assert "autodown_status" in declared, \
        "t_c036808c regression: autodown_status missing from the manifest"
    for mutating in ("autodown_enable", "autodown_disable", "autodown_wake",
                     "autodown_cancel"):
        assert mutating not in declared, (
            f"{mutating} is a fleet-power mutation — CLI + confirm-gated route "
            "only, per docs/audits/2026-11-23-agent-surface.md §2.4")
    # The merge-queue read is part of the manifest, and its six mutating verbs
    # must stay out (audit D8: the queue force-pushes and squash-merges, so an
    # agent-writable merge door is a self-merge path).
    assert "merge_queue_status" in declared, \
        "t_96134d32 regression: merge_queue_status missing from the manifest"
    for mutating in ("merge_queue_add", "merge_queue_remove", "merge_queue_pause",
                     "merge_queue_resume", "merge_queue_enable",
                     "merge_queue_disable"):
        assert mutating not in declared, (
            f"{mutating} is a merge-queue mutation (force-push + squash-merge) — "
            "CLI only, per docs/audits/2026-11-23-agent-surface.md D8")
    # The doctor read is part of the manifest, and its one mutating mode must
    # stay out (t_7f570861): `--fix` is `run_doctor_fix` → `enable_plugins.enable`
    # → a rewrite of the operator's config.yaml, which is operator scope.
    assert "doctor" in declared, \
        "t_7f570861 regression: doctor missing from the manifest"
    for mutating in ("doctor_fix", "doctor_apply", "doctor_repair",
                     "doctor_enable", "doctor_write"):
        assert mutating not in declared, (
            f"{mutating} would be the doctor's repair side (config.yaml rewrite "
            "via enable_plugins.enable) — CLI + `--fix` only, per "
            "docs/audits/2026-11-23-agent-surface.md §12.2 D11")
    # The heal-breaker read is part of the manifest, and its clear half must
    # stay out (audit D4: clearing re-arms the daemon's repair paths, so it is
    # an operator decision, not a per-turn agent call).
    assert "heal_status" in declared, \
        "t_14b86753 regression: heal_status missing from the manifest"
    assert "heal_clear" not in declared, (
        "heal_clear is an operator mutation — CLI only, per "
        "docs/audits/2026-11-23-agent-surface.md D4")
    # The main-orchestrator read is part of the manifest, and the lifecycle
    # verbs stay out: spawning/re-attaching the operator's pane or rewriting its
    # wake schedule is operator scope, not a per-turn agent action.
    assert "main_status" in declared, \
        "t_c920b0ca regression: main_status missing from the manifest"
    for lifecycle in ("main_start", "main_wakeups", "main_rename"):
        assert lifecycle not in declared, (
            f"{lifecycle} is a main-orchestrator lifecycle mutation — CLI only, "
            "per t_c920b0ca")


@pytest.mark.parametrize("plugin_dir", MANIFESTED,
                         ids=lambda d: d.name)
def test_manifest_matches_registered_hooks(plugin_dir):
    """`provides_hooks` == the hooks register(ctx) subscribes to — both ways.

    The hook twin of the tools contract above (t_720a674f): the deployed
    hscc-cluster manifest declared `provides_tools` but no `provides_hooks`,
    so `hermes plugins doctor` WARNed all 6 registered hooks as "not listed in
    provides_hooks". Registration succeeded — the WARN is declaration hygiene
    (Hermes advertises/audits capabilities from the manifest) — but a manifest
    that omits what it registers is the same lie in the other direction.
    """
    init_text = (plugin_dir / "__init__.py").read_text()
    registered = _registered_hook_names(init_text)
    declared, explicit = _manifest_hooks(plugin_dir)
    declared = declared or set()

    missing = sorted(registered - declared)   # doctor's WARN: registered, undeclared
    assert not missing, (
        f"{plugin_dir.name}/plugin.yaml under-declares {len(missing)} registered "
        f"hook(s): {missing}. The __init__.py register_hook() calls are the source "
        "of truth; add them to provides_hooks — `hermes plugins doctor` WARNs each "
        "one until you do."
    )
    if not explicit:
        return  # legacy `hooks:` spelling: see _manifest_hooks for why over-declaration is not asserted there
    extra = sorted(declared - registered)     # manifest promises a hook that never fires
    assert not extra, (
        f"{plugin_dir.name}/plugin.yaml over-declares {len(extra)} hook(s) no "
        f"register_hook() call produces: {extra}. Either register them or drop "
        "them from provides_hooks — a declared hook that never fires is a "
        "capability the manifest advertises but the plugin does not have."
    )


def test_cluster_manifest_is_exactly_the_6_registered_hooks():
    """The concrete t_720a674f receipt: the 6 hooks __init__.py subscribes to
    (4 kanban/pre_tool_call from workflow.py, 2 budget-watch from
    budget_watch.py) are exactly the manifest's provides_hooks. The generic
    test above is the contract; this names the set so a silent drop (e.g. a
    budget_watch revert that forgets the manifest) fails loudly."""
    declared, _ = _manifest_hooks(str(REPO / "hscc-cluster"))
    registered = _registered_hook_names(
        (REPO / "hscc-cluster" / "__init__.py").read_text())
    assert declared == registered == {
        "kanban_task_claimed", "kanban_task_blocked", "kanban_task_completed",
        "pre_tool_call", "post_api_request", "transform_tool_result",
    }
