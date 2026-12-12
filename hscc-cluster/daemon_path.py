"""Resolve the peer ``hscc_daemon`` package from the plugin-tool import surface.

WHY (card t_7e02a484, measured post-1.0.2-cutover)
--------------------------------------------------
The 1.0.2 directory-plugin loader binds a plugin via
``spec_from_file_location("hermes_plugins.<slug>", <dir>/__init__.py,
submodule_search_locations=[<dir>])`` — the plugin's own directory becomes a
package, but NEITHER that directory's parent (the plugins root, home of the
peer ``hscc_daemon`` copy) NOR the hscc checkout root ever enters ``sys.path``.
So a tool handler doing a bare ``from hscc_daemon import <verb>`` at call time
raises ``ModuleNotFoundError: No module named 'hscc_daemon'`` — verified in a
throwaway temp-HOME run that loads this plugin under exactly those loader
semantics (2026-12-12, t_7e02a484 repro). Pre-cutover the REPL interpreter
carried the checkout root on ``sys.path`` (cwd/editable entry); that entry is
gone, and with it every tool whose handler resolves its CLI-verb door through
a bare import. ``cluster_status`` never broke because it never imports
``hscc_daemon`` at all.

THE MECHANISM (one, proven in this tree)
----------------------------------------
Self-anchoring path injection, the pattern ``fleet._daemon_mod`` already ships
and the standalone ``hscc.py`` loaders (``_load_daemon_serving`` /
``_load_daemon_orch_waker``) already use for the same peer: resolve the parent
of this plugin's own directory from ``__file__`` — the repo root in a checkout,
the plugins root when installed (it carries the deployed ``hscc_daemon``
package copy) — insert it, import, and remove it again (the try/finally
non-pollution contract pinned by ``test_fleet.py``). Success caches the
package in ``sys.modules``, so the entry is only ever needed for the first
top-level lookup. Interpreter-agnostic: it never relies on an editable install
or a cwd, which is exactly what the tool context cannot guarantee.

CONTRACT for this module
------------------------
Stdlib imports ONLY. Every tool module pulls it in through the
``try: from . import daemon_path / except ImportError: import daemon_path``
fallback (the ``ops.py`` idiom); if this file ever grew a third-party import,
an ImportError raised INSIDE it would be swallowed by that fallback and the
flat retry would mis-bind a different module — the failure mode the
plugin-loader notes in this repo warn about.
"""

import importlib
import os
import sys


def sibling_root() -> str:
    """The directory that contains BOTH this plugin and ``hscc_daemon``.

    Repo root in a checkout, plugins root when installed — one expression,
    both shapes, because both place the two packages as siblings.
    """
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def daemon_module(name: str):
    """Import and return ``hscc_daemon.<name>``, resolving the peer package
    from wherever this plugin is deployed.

    Fast path: a plain import (the checkout/daemon-CLI context, or any call
    after the first success has cached the package). On a top-level miss
    (``exc.name`` is ``hscc_daemon`` itself, or unset), retry once through the
    :func:`sibling_root` injection and undo it. Any other missing name — a
    genuine dependency the daemon module needs but the interpreter lacks —
    re-raises untouched; it would not be fixed by injection and must not be
    hidden.
    """
    full = f"hscc_daemon.{name}"
    try:
        return importlib.import_module(full)
    except ModuleNotFoundError as exc:
        if exc.name not in (None, "hscc_daemon", full):
            raise
    root = sibling_root()
    inserted = root not in sys.path
    if inserted:
        sys.path.insert(0, root)
    try:
        return importlib.import_module(full)
    finally:
        if inserted:
            try:
                sys.path.remove(root)
            except ValueError:  # pragma: no cover - raced removal
                pass
