"""Law pins for scripts/plugin_load_smoke.py (t_36a13d5f, run-3 triage).

Two false-FAIL classes the rig shipped with, each pinned as its own law:

1. THE SYNC POSTURE IS THE RUNTIME'S. A bare ``uv sync --frozen`` venv is not
   the runtime: PM builds every payload venv as ``uv sync --frozen
   --all-packages --all-extras`` minus the clone's own
   ``[tool.hermes] opt-in-extras`` (scripts/bundles/native.py ->
   pm/operations.build_environment -> pm/environment.sync). Measured
   2026-12-25 on a pristine v1.1.0: the bare sync carried no ``botocore``,
   ``import memori`` died on it, and the smoke blamed the plugin for a
   dependency production actually ships. The opt-in set is READ from the
   clone, never hardcoded — it belongs to the ref under proof.

2. A TRIPWIRE THAT REPLACES A CLASS IS NOT A TRIPWIRE, IT IS A BOMB.
   ``ssl.py`` does ``class SSLSocket(socket)`` at import time (asyncio drags
   it in on every plugin load), so patching ``socket.socket`` with a plain
   function died inside ``from hermes_cli.plugins_loader import ...`` —
   ``TypeError: function() argument 'code' must be code, not str`` — and
   looked like all three plugins failed to load. A class-target tripwire
   stays a class: a subclass whose ``__init__`` records (STRICT slugs raise).

The tripwire test drives the REAL embedded PROBE_SOURCE against a stub
``hermes_cli`` whose import chain touches asyncio + constructs a socket —
the exact shape of the 2026-12-25 failure. No hermes install, no network.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

import plugin_load_smoke as smoke

REPO = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# 1. The sync posture
# ---------------------------------------------------------------------------

def test_sync_argv_carries_the_runtime_posture():
    argv = smoke._sync_argv("uv", ["kittentts"])
    assert argv[:4] == ["uv", "sync", "--frozen", "--all-packages"], argv
    assert "--all-extras" in argv, argv
    assert argv[argv.index("--no-extra") + 1] == "kittentts", argv
    # uv law (pm/environment.py): --no-install-project alone does NOT exclude
    # the root of an --all-packages sync; the root must be named too.
    assert "--no-install-project" in argv, argv
    assert argv[argv.index("--no-install-package") + 1] == "hermes-agent", argv
    # The posture's whole point: a bare sync's absence.
    assert "--no-dev" not in argv, argv


def test_sync_argv_scales_with_the_clone_opt_in_list():
    argv = smoke._sync_argv("uv", ["kittentts", "another"])
    no_extras = [argv[i + 1] for i, a in enumerate(argv) if a == "--no-extra"]
    assert sorted(no_extras) == ["another", "kittentts"], argv


def test_opt_in_extras_are_read_from_the_clone_manifest(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[tool.hermes]\nopt-in-extras = ["zextra", "aextra"]\n',
        encoding="utf-8",
    )
    assert smoke._opt_in_extras(tmp_path) == ["aextra", "zextra"]
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert smoke._opt_in_extras(bare) == []


def test_shipped_default_ref_declares_its_own_opt_in_set():
    """The clone-law applies to the ref THIS rig defaults to: v1.1.0's own
    pyproject is the source of the omission list, so this pins the shape
    (key present, a real extra named) without freezing the membership."""
    src = (REPO / "scripts" / "plugin_load_smoke.py").read_text(encoding="utf-8")
    assert "opt-in-extras" in src
    assert "kittentts" not in src.split("_sync_argv")[0], (
        "the opt-in set must never be hardcoded ahead of the read-from-clone path")


# ---------------------------------------------------------------------------
# 2. Class-target tripwires stay classes
# ---------------------------------------------------------------------------

STUB_PLUGINS_LOADER = '''\
"""Stub of the hermes loader with the two failure shapes, in order:
its import chain drags asyncio (hence ssl -> ``class SSLSocket(socket)``)
which kills a function-replaced class at IMPORT, and a plugin load then
constructs + USES a socket — the urllib3 IPv6-probe law
(``util/connection.py: sock = socket.socket(AF_INET6)`` then ``close()``) —
which kills a neutralized ``__init__`` at USE."""
import asyncio  # noqa: F401  — ssl -> class SSLSocket(socket): the first killer
import socket


def load_package(plugin_dir, module_name):
    sock = socket.socket()
    sock.close()  # a non-STRICT recorded construction must still be USABLE
    raise LookupError("STUB-REACHED")
'''


def _run_probe(tmp_path: Path, slug: str) -> dict:
    stub = tmp_path / "stubroot" / "hermes_cli"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text("", encoding="utf-8")
    (stub / "plugins_loader.py").write_text(STUB_PLUGINS_LOADER, encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(smoke.PROBE_SOURCE, encoding="utf-8")
    out = tmp_path / "verdict.json"
    import os
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path / "stubroot")
    res = subprocess.run([sys.executable, str(probe), str(out), slug, str(stub.parent)],
                         capture_output=True, text=True, timeout=120,
                         cwd=str(tmp_path), env=env)
    assert out.is_file(), f"probe wrote nothing; rc={res.returncode}; stderr: {res.stderr[-400:]}"
    return json.loads(out.read_text(encoding="utf-8"))


def test_class_tripwires_survive_a_class_inheriting_import(tmp_path):
    """THE 2026-12-25 pin: importing asyncio under the armed tripwires must
    not raise — the load reaches the stub instead of dying at
    'function() argument code must be code, not str'."""
    verdict = _run_probe(tmp_path, "memori_byodb")  # non-STRICT: socket recorded, passes through
    assert "TypeError" not in verdict.get("error", ""), verdict
    assert verdict["error"] == "LookupError: STUB-REACHED", verdict
    # THE run-4 PIN (urllib3): the construction is RECORDED and the object
    # stays USABLE — a non-STRICT class tripwire calls base.__init__.
    assert any(v.startswith("socket.socket") for v in verdict["violations"]), verdict


def test_class_tripwires_still_trip_under_strict_slug(tmp_path):
    """The trip must not have been 'fixed' into silence: a STRICT slug that
    constructs a socket blocks, by name."""
    verdict = _run_probe(tmp_path, "hscc_daemon")  # STRICT
    error = verdict.get("error", "")
    assert error.startswith("RuntimeError: plugin load side effect blocked"), verdict
    assert "socket.socket" in error, verdict
