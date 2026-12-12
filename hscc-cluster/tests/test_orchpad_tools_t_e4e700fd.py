"""t_e4e700fd — the orchpad_overview tool is a delegation, not a second surface.

The cluster-leg half of the parity contract: the tool must call the ONE
backend (``hscc_daemon.orchpad_overview``) that the HTTP route also calls,
and it must reach the registry the same way every other cluster tool does
(table entry + manifest declaration + the register() loop).
"""

import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)

sys.path.insert(0, PLUGIN_DIR)

import orchpad_tools  # noqa: E402 (plugin dir is not an importable package name)


def _orch_table_names():
    """Names in _ORCH_TOOLS, parsed from __init__.py (hyphenated dir — the
    same reason test_plugin_manifest_drift.py parses instead of imports)."""
    with open(os.path.join(PLUGIN_DIR, "__init__.py")) as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "_ORCH_TOOLS"):
            return [ast.literal_eval(entry.elts[0]) for entry in node.value.elts]
    raise AssertionError("_ORCH_TOOLS not found in __init__.py")


def test_tool_is_registered_in_the_orch_table():
    assert "orchpad_overview" in _orch_table_names()


def test_handler_delegates_and_owns_no_transport():
    """Parity by delegation (skill: implement parity by delegating, not by
    copying). The tool must not learn its own subprocess/PATH handling."""
    src = open(os.path.join(PLUGIN_DIR, "orchpad_tools.py")).read()
    for forbidden in ("subprocess", "shutil", "PATH", "popen"):
        assert forbidden not in src, f"orchpad_tools.py must not own {forbidden}"
    # The door is the peer resolver, not a hand-rolled path (t_7e02a484);
    # the delegation pin is the call itself.
    assert 'dp.daemon_module("orchpad_overview")' in src


def test_handler_returns_the_backend_payload_verbatim(monkeypatch):
    import types
    sentinel = {"ok": True, "pads": [{"name": "alpha"}], "speak": "1 pad"}
    seen = {}

    def fake_run(profiles_dir=None):
        seen["profiles_dir"] = profiles_dir
        return sentinel

    stub = types.ModuleType("hscc_daemon.orchpad_overview")
    stub.run_overview = fake_run
    pkg = types.ModuleType("hscc_daemon")
    pkg.orchpad_overview = stub
    monkeypatch.setitem(sys.modules, "hscc_daemon", pkg)
    monkeypatch.setitem(sys.modules, "hscc_daemon.orchpad_overview", stub)
    assert orchpad_tools.orchpad_overview() is sentinel
    assert seen["profiles_dir"] is None  # default resolution lives in the backend
