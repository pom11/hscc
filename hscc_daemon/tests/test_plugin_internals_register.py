"""Pin the register of Hermes-internal imports in our shipped plugins.

docs/hermes-plugins-v1.3.0-readiness.md is the human-facing table; this test
is its executable twin. It walks the plugin trees, collects every
``import``/``from`` of a Hermes-internal top-level package (production files
only — tests are free to mock), and demands the exact set matches REGISTER.

Why exact and bidirectional: a plugin GAINING an internal import re-opens the
v1.3.0 exposure this register exists to bound, and a plugin LOSING one means
the doc table (and its proposed cards) is stale. Either way the diff belongs
in review, not in a silent drift.
"""
from __future__ import annotations

import ast
import pathlib

REPO = pathlib.Path(__file__).resolve().parents[2]

# Hermes top-level packages that are INTERNAL (import paths scheduled to stop
# resolving at Hermes v1.3.0). hermes_sdk is the public surface and is NOT
# listed here on purpose — importing it is the goal, not the finding.
INTERNAL_TOPS = frozenset({"agent", "hermes_cli", "hermes_state", "gateway"})

# Trees (dirs) and files that ship as plugins, relative to the repo root.
PLUGIN_DIRS = (
    "hscc-cluster",
    "hscc-commands",
    "sparkrun-hermes",
    "memori_byodb",
    "install/hscc-plugins",
)
PLUGIN_FILES = ("kanban_seal.py", "spawn_guard.py")

# file -> sorted Hermes-internal import targets (module paths, deduped).
# Measured against origin/main and re-verified against the Hermes v1.1.1 tag;
# semantics of every row are in the doc table.
REGISTER: dict[str, tuple[str, ...]] = {
    "hscc-cluster/__init__.py": (
        # 0021 carrier (NESTED 05): registers the dispatch gate hook at
        # plugin load; the module is our patch, the import is Hermes-internal.
        "hermes_cli.kanban_dispatch_gate.register_dispatch_gate",
    ),
    "hscc-cluster/dispatch_gate.py": (
        "hermes_cli.kanban_dispatch_gate",
    ),
    "hscc-cluster/orch_message.py": ("hermes_cli.profiles.current_profile_name",),
    "hscc-cluster/workflow.py": (
        "hermes_cli.kanban_db",  # `from hermes_cli import kanban_db` x2
        "hermes_cli.kanban_db_connect",  # x2 — the post-shim home of `connect`
        "hermes_cli.profiles.get_active_profile_name",
    ),
    "install/hscc-plugins/video_gen/openai_compat/__init__.py": (
        "agent.process_bootstrap.build_keepalive_http_client",
        "agent.secret_scope.get_secret_str",
        "agent.video_gen_provider.COMMON_ASPECT_RATIOS",
        "agent.video_gen_provider.VideoGenProvider",
        "agent.video_gen_provider.error_response",
        "agent.video_gen_provider.save_bytes_video",
        "agent.video_gen_provider.save_url_video",
        "agent.video_gen_provider.success_response",
        "hermes_cli.config.load_config_readonly",  # x2, deduped
    ),
}


def _targets(node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        for alias in node.names:
            out.append(f"{base}.{alias.name}" if base else alias.name)
    elif isinstance(node, ast.Import):
        out.extend(alias.name for alias in node.names)
    return out


def _is_internal(target: str) -> bool:
    return target.split(".", 1)[0] in INTERNAL_TOPS


def _scan() -> dict[str, tuple[str, ...]]:
    found: dict[str, list[str]] = {}
    paths: list[pathlib.Path] = [REPO / f for f in PLUGIN_FILES]
    for d in PLUGIN_DIRS:
        paths.extend(sorted((REPO / d).rglob("*.py")))
    for path in paths:
        rel = path.relative_to(REPO).as_posix()
        if "/tests/" in f"/{rel}" or rel.endswith("_test.py") or rel.startswith("test_"):
            continue
        if path.name == pathlib.Path(__file__).name:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits = sorted(
            {t for node in ast.walk(tree) for t in _targets(node) if _is_internal(t)}
        )
        if hits:
            found[rel] = hits
    return {k: tuple(v) for k, v in found.items()}


def test_plugin_internal_imports_match_register():
    assert _scan() == REGISTER, (
        "Hermes-internal imports in shipped plugins drifted from the register. "
        "Update docs/hermes-plugins-v1.3.0-readiness.md (table + proposed cards) "
        "in the SAME change, then this REGISTER. "
        f"actual={_scan()!r}"
    )


def test_register_is_audited_against_the_pinned_hermes_tag():
    """This register's importability proof was executed against Hermes v1.1.1.

    When the runtime pin moves, the audit — the probe AND this REGISTER —
    must be re-run against the new tag before the pin merges; red here is
    that tripwire (docs/hermes-plugins-v1.3.0-readiness.md, Method).
    """
    import json

    pin = json.loads(
        (REPO / "hscc-bootstrap" / "runtime-versions.json").read_text(encoding="utf-8")
    )
    tag = pin["dependencies"]["hermes-agent"]["tag"]
    assert tag == "v1.1.1", (
        f"hermes pin moved to {tag} — re-run the v1.1.1 probe from "
        "docs/hermes-plugins-v1.3.0-readiness.md against the new tag, "
        "update the doc and REGISTER, then bump this assertion."
    )
