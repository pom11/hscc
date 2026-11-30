"""Read-only cross-pad orchestrator overview, delegated to the orchpad CLI.

t_e4e700fd (re-scoped by the operator 2026-11-25): orchpad is a standalone
tool and OWNS the cross-pad view — ``orchpad show --all-under <dir> --json``
(orchpad O4, shipped in orchpad 0.2.0) is the overview. This module therefore
carries NO pad-parsing, status-counting or staleness logic of its own; it
locates the ``orchpad`` binary, runs exactly that one command, and hands the
parsed JSON through unchanged. One command means the tool, the API route and
the operator's own terminal can never disagree about the pads.

Surfaces that consume this module (they share it deliberately; a copy of the
subprocess call in either would be a second surface to drift):

* ``hscc-cluster/orchpad_tools.py`` — the ``orchpad_overview`` agent tool,
  which registers only on the main-orchestrator home (the ``register()``
  gate in ``hscc-cluster/__init__.py`` already enforces that).
* ``hscc-api/routes_orchpad.py`` — ``GET /v1/orchpad/overview``.

Read-only by construction: the only command ever spawned is ``show``, which
reads pad files and writes nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Optional

ORCHPAD_BIN = "orchpad"
SHOW_ARGS = ["show", "--all-under"]  # the one read-only cross-pad command
DEFAULT_TIMEOUT_S = 20.0


def default_profiles_dir() -> str:
    """The ``<root>/profiles`` dir for this host, per ``HERMES_HOME``.

    Mirrors ``hscc-bootstrap/doctor_orchpad.py::_hermes_root``: a
    ``HERMES_HOME`` of ``<root>/profiles/<name>`` (a profile session) unwinds
    to ``<root>``; anything else is taken as the root itself. Resolved at CALL
    time on purpose — the API server and an orch profile session share this
    module with different homes, and an import-time constant would freeze
    whichever process imported first.
    """
    home = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    parent = os.path.dirname(home)
    root = os.path.dirname(parent) if os.path.basename(parent) == "profiles" \
        else home
    return os.path.join(root, "profiles")


def resolve_orchpad_bin() -> Optional[str]:
    """A runnable ``orchpad``, or None.

    PATH first (a standalone pipx/uv-tool install is the supported shape),
    then the directory next to ``sys.executable`` — hscc installs orchpad into
    the Hermes venv, and a profile session's interpreter lives beside that
    console script even when the venv's bin is not on PATH.
    """
    found = shutil.which(ORCHPAD_BIN)
    if found:
        return found
    sibling = os.path.join(os.path.dirname(sys.executable), ORCHPAD_BIN)
    return sibling if os.path.isfile(sibling) and os.access(sibling, os.X_OK) \
        else None


def _fail(profiles_dir: str, bin_path: Optional[str], error: str) -> dict:
    return {"ok": False, "profiles_dir": profiles_dir, "orchpad_bin": bin_path,
            "pads": [], "stats": {}, "error": error,
            "speak": "Orchpad overview unavailable."}


def run_overview(profiles_dir: Optional[str] = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run ``orchpad show --all-under <profiles_dir> --json`` and pass it through.

    Never raises: every failure mode (binary missing, non-zero exit, timeout,
    unparsable stdout) returns ``{"ok": False, ..., "error": ...}`` with the
    real reason, empty pads, and 200-shaped data — a missing standalone tool
    must not fail the tool call or the route.
    """
    profiles_dir = os.path.expanduser(
        str(profiles_dir or default_profiles_dir()))
    bin_path = resolve_orchpad_bin()
    if not bin_path:
        return _fail(profiles_dir, None,
                     "orchpad is not installed (hscc doctor shows the "
                     "orchpad row; install via hscc-bootstrap)")
    argv = [bin_path, *SHOW_ARGS, profiles_dir, "--json", "--color", "never"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return _fail(profiles_dir, bin_path,
                     f"orchpad timed out after {timeout_s:g}s")
    except OSError as exc:
        return _fail(profiles_dir, bin_path, f"orchpad failed to start: {exc}")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return _fail(profiles_dir, bin_path,
                     f"orchpad exited {proc.returncode}"
                     + (f": {tail[-1]}" if tail else ""))
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError) as exc:
        return _fail(profiles_dir, bin_path, f"orchpad JSON unparsable: {exc}")
    if not isinstance(data, dict):
        return _fail(profiles_dir, bin_path,
                     "orchpad JSON is not an object at the top level")
    return {
        "ok": True,
        "profiles_dir": profiles_dir,
        "orchpad_bin": bin_path,
        "pads": data.get("pads") or [],
        "stats": data.get("stats") or {},
        "error": None,
        "speak": _speak(data.get("pads") or []),
    }


def _speak(pads: list) -> str:
    """One honest line over orchpad's own per-pad stats — no recomputation."""
    if not pads:
        return "No orchestrator pads found."
    total = sum(int(p.get("stats", {}).get("total", 0) or 0) for p in pads)
    return (f"{len(pads)} orchpad pad{'s' if len(pads) != 1 else ''} found, "
            f"{total} item{'s' if total != 1 else ''} total.")
