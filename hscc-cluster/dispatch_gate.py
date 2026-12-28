"""dispatch_gate.py — wire the one-writer gate onto the 0021 hook surface.

NESTED 05 (t_950d9f54). ``flightdeck.core.gate`` owns every law; this module
only assembles the production adapters, because the plugin interpreter has no
guaranteed ``sys.path`` (1.0.2 directory-plugin loader — see daemon_path.py
for the measured story): ``flightdeck`` lives at ``<root>/hscc-project`` in a
checkout and at ``<plugins>/hscc-project`` when deployed, both reachable
through one ``sibling_root()`` injection, never through the parent dir alone.

Keep this module stdlib-thin: it runs at plugin-load time on every hermes
home that loads hscc-cluster (dispatcher included). A raised exception here
would surface as a plugin-load failure, so ``register`` guards the import
with ImportError = the designed no-op on an unpatched hermes.
"""

from __future__ import annotations

import importlib
import os
import sys

try:
    from . import daemon_path as _dp                       # checkout/plugin-pkg
except ImportError:                                        # flat plugin root
    import daemon_path as _dp                              # type: ignore


def _flightdeck_core(name: str):
    """Import ``flightdeck.core.<name>``, injecting ``<sibling>/hscc-project``
    for exactly one attempt and removing it again (non-pollution contract)."""
    try:
        return importlib.import_module(f"flightdeck.core.{name}")
    except ModuleNotFoundError as exc:
        if exc.name not in (None, "flightdeck", "flightdeck.core",
                            f"flightdeck.core.{name}"):
            raise
    pkg_root = os.path.join(_dp.sibling_root(), "hscc-project")
    inserted = os.path.isdir(pkg_root) and pkg_root not in sys.path
    if inserted:
        sys.path.insert(0, pkg_root)
    try:
        return importlib.import_module(f"flightdeck.core.{name}")
    finally:
        if inserted:
            try:
                sys.path.remove(pkg_root)
            except ValueError:  # pragma: no cover - raced removal
                pass


class BoardWriterScan:
    """Backstop adapter: RUNNING cards across ALL boards that declare a
    resource for write, read through hermes' own kanban library (lazy — the
    dispatcher interpreter has it; gate.py's law suite injects fakes).

    Rows are ``(resource, board, task, line, mode)`` per the gate contract.
    Cheap-and-honest discipline: one ``list_tasks(status="running")`` per
    board, parsed with the NESTED 03 grammar; a board that cannot be read
    RAISES — the gate turns that into a hold reason for declaring cards
    (fail-closed), never a silent zero-writer answer.
    """

    def running_writers(self, resource):
        kb = _flightdeck_core("kanban")                    # board seam owner
        card_lines = _flightdeck_core("card_lines")
        rows = []
        for board in kb.list_boards():
            kdb = kb._load_kanban_db()
            with kdb.connect(kdb.kanban_db_path(board)) as conn:
                tasks = kdb.list_tasks(conn, status="running")
            for task in tasks:
                body = getattr(task, "body", None) or ""
                try:
                    parsed = card_lines.parse_card_lines(body)
                except card_lines.MalformedCardLineError:
                    continue   # broken rows are LINT's hold reason, not ours
                for u in parsed.uses:
                    if u.resource == resource:
                        rows.append((resource, board, task.id, u.line, u.mode))
        return rows


def build_default_gate():
    """The production gate: tree from the resolved default path, real boards,
    hermes' worker-liveness law, the cross-board backstop scan, and the 0021
    module wired as the status() truth source."""
    gate = _flightdeck_core("gate")
    tree_mod = _flightdeck_core("tree")
    g = gate.Gate(tree_path=None, boards=gate.BoardsAdapter(),
                  worker_alive=gate.default_worker_alive)
    g.set_writer_scan(BoardWriterScan())
    try:
        import hermes_cli.kanban_dispatch_gate as _gate_mod  # noqa: PLC0415
        g.set_gate_module(_gate_mod)
    except ImportError:                                      # pragma: no cover
        pass                              # unpatched: status() stays not_running
    return g
