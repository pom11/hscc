"""Registration laws for the 0021 dispatch-gate wiring (NESTED 05).

Two directions are owned HERE (the gate's 42 laws live in
hscc-project/tests/test_gate.py): an UNPATCHED hermes leaves dispatch
completely untouched, and a PATCHED hermes gets exactly one gate hook.
The flightdeck modules are injected stubs — this leg tests the WIRING,
never the gate law itself.
"""

import importlib
import sys
import types

import pytest

import dispatch_gate


class FakeGate:
    def __init__(self):
        self.writer_scan = None
        self.gate_module = None
        self.hooked = lambda task, board: None

    def set_writer_scan(self, scan):
        self.writer_scan = scan

    def set_gate_module(self, mod):
        self.gate_module = mod

    def hook(self):
        return self.hooked


@pytest.fixture
def stub_flightdeck(monkeypatch):
    gate_mod = types.ModuleType("flightdeck.core.gate")
    gate = FakeGate()
    gate_mod.Gate = lambda **kw: gate
    gate_mod.BoardsAdapter = lambda: "boards"
    gate_mod.default_worker_alive = lambda pid, fp: True
    tree_mod = types.ModuleType("flightdeck.core.tree")
    monkeypatch.setitem(sys.modules, "flightdeck.core.gate", gate_mod)
    monkeypatch.setitem(sys.modules, "flightdeck.core.tree", tree_mod)
    return gate


def _install_carrier(monkeypatch, registered_flag=None):
    pkg = types.ModuleType("hermes_cli")
    pkg.__path__ = []
    carrier = types.ModuleType("hermes_cli.kanban_dispatch_gate")
    reg = {"fn": None}

    def register_dispatch_gate(fn):
        reg["fn"] = fn
    carrier.register_dispatch_gate = register_dispatch_gate
    carrier.dispatch_gate_registered = lambda: reg["fn"] is not None
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_dispatch_gate", carrier)
    return reg, carrier


def test_carrier_absent_is_a_clean_noop(monkeypatch):
    """Unpatched hermes: importing the 0021 surface raises ImportError —
    the DESIGNED no-op. The registration block is executed here exactly as
    __init__.py ships it, and it must not raise and must not register.

    Fully hermetic (an empty stub package stands in for hermes_cli, so no
    real-hermes gate is needed): the dynamic import_module form is the
    carrier import itself. None in sys.modules makes that import raise: an
    empty __path__ is not enough in the Hermes venv, whose editable-install
    finder finds the real, patched module by name.
    """
    pkg = types.ModuleType("hermes_cli")
    pkg.__path__ = []                                   # importable, empty
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_dispatch_gate", None)
    registered = []
    try:
        importlib.import_module("hermes_cli" + ".kanban_dispatch_gate"
                                ).register_dispatch_gate(  # noqa: F401
            lambda *a: registered.append(a))
    except ImportError:
        pass                                            # the shipped block
    else:
        pytest.fail("carrier surface imported on an unpatched stub — "
                    "the test fixture is wrong")
    assert registered == []


def test_patched_carrier_gets_one_gate_hook(monkeypatch, stub_flightdeck):
    reg, carrier = _install_carrier(monkeypatch)
    g = dispatch_gate.build_default_gate()
    # the wiring the plugin does at load time:
    carrier.register_dispatch_gate(g.hook())
    assert callable(reg["fn"])
    assert carrier.dispatch_gate_registered() is True
    assert carrier.dispatch_gate_registered() is True   # idempotent read


def test_build_wires_scan_and_status_truth(monkeypatch, stub_flightdeck):
    _reg, carrier = _install_carrier(monkeypatch)
    g = dispatch_gate.build_default_gate()
    assert g.writer_scan is not None          # cross-board backstop wired
    assert g.gate_module is carrier           # status() truth source wired
    assert stub_flightdeck is g               # one gate per build call


def test_build_without_carrier_leaves_status_unwired(monkeypatch,
                                                     stub_flightdeck):
    pkg = types.ModuleType("hermes_cli")
    pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_dispatch_gate", None)
    g = dispatch_gate.build_default_gate()
    assert g.gate_module is None              # says NOT running: truthful
