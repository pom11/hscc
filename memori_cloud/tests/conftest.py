"""Fixtures for the memori_cloud suite.

Same convention as every other plugin dir's conftest under
``scripts/run_tests.sh`` (one pytest process per dir): put the dir this suite
belongs to on ``sys.path`` so modules can be imported the way they are at
runtime — the deployed ``sys.path`` entry is ``~/.hermes/plugins``.

The **repo root is deliberately NOT added** here either; the suite imports the
provider by package name (``import memori_cloud``), which the runner's
``python -m pytest`` from the repo root already resolves via cwd — the same
shape the ``memori_byodb`` leg runs with. Keeping the root out of the conftest
keeps every import in this dir independent of repo layout.

Nothing here touches the network, ``~/.hermes`` or ``~/.hscc``: the provider
under test is built with an injected client stub, never via ``initialize``.
"""

from __future__ import annotations

import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)
