"""orch_start.py — the decisions pull one orchestrator gets at session start.

Build task 11 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), part 5:

    "Attached orchestrators get the list at session start ... Explicit and
    ordered, not left to semantic recall."

The chain this answers, in one read-only hop::

    session id -> registry row carrying it -> tree efforts that use that
    project -> each effort's dated decisions, bounded to a recent tail.

Law enforced here:

* **a no-op is an answer that names its reason** — unknown session, a
  project no effort uses, and a missing tree (nothing is grouped, so no
  effort can exist) each answer ``noop`` with a sentence saying which;
* **a fault is never a no-op** — an unreadable registry or a broken tree
  RAISES (RegistryError / TreeError / OSError). "No effort here" may only
  be answered by someone that looked;
* **bounded** — at most ``limit`` (default :data:`DEFAULT_LIMIT`) of the
  most recent decisions per effort; the count hidden by the bound travels
  as ``hidden_earlier``, never silently dropped;
* **dated and ordered** — entries keep the store's own line shape
  (``<iso-stamp> — <text>``) and the store's append order. No re-sorting:
  the store is the order (NESTED 09's law);
* **read-only** — registry, tree and decisions files keep their bytes;
  this module only ever opens them to read.

:func:`pull` never raises for a session it simply cannot place; it raises
only when a file it needed refused to answer.
"""

from __future__ import annotations

from . import decisions as _decisions
from . import registry as _registry
from . import tree as _tree

#: How many of an effort's most recent decisions one session start shows.
#: "Bounded" is the card's law, not a preference: an unbounded block makes
#: the pull a page-length dump nobody reads at a session boundary.
DEFAULT_LIMIT = 20


def pull(session_id: str, *, registry_path: str | None = None,
         limit: int = DEFAULT_LIMIT) -> dict:
    """The decisions block for the orchestrator of ``session_id``.

    Two shapes answer, always both with ``noop`` so a caller branches on
    one key:

    * ``{"noop": True, "session": sid, "reason": str}``
    * ``{"noop": False, "session": sid, "project": name,
       "efforts": [{"effort", "path", "decisions": [line, ...],
                    "hidden_earlier": int}, ...]}``

    Efforts appear in tree order; decisions in append order, tail-bounded.
    """
    projects = _registry.load_registry(registry_path)

    sid = (session_id or "").strip()
    if not sid:
        return {"noop": True, "session": "",
                "reason": "no session id — a pull is asked for a session, "
                          "not a guess at one"}

    project = None
    for p in projects:
        if p.session == sid:
            project = p
            break
    if project is None:
        return {"noop": True, "session": sid,
                "reason": f"session {sid!r} is not any registry project's "
                          "session — no orchestrator to brief"}

    tree_path = _tree.resolve_tree_path(registry_path)
    t = _tree.load_tree(str(tree_path),
                        registry_names=[p.name for p in projects])
    if t is None:
        return {"noop": True, "session": sid,
                "reason": f"no tree file at {tree_path} — nothing is "
                          f"grouped, so {project.name!r} belongs to no "
                          "effort"}

    efforts = [n for n in t.nodes
               if n.kind == "effort" and project.name in (n.uses or [])]
    if not efforts:
        return {"noop": True, "session": sid,
                "reason": f"no effort uses {project.name!r} — session "
                          f"{sid!r} has no effort to pull decisions for"}

    rows = []
    for n in efforts:
        entries = _decisions.read_decisions(n.name,
                                            registry_path=registry_path)
        hidden = max(0, len(entries) - limit)
        rows.append({"effort": n.name,
                     "path": str(_decisions.path_for(n.name, registry_path)),
                     "decisions": entries[hidden:],
                     "hidden_earlier": hidden})
    return {"noop": False, "session": sid, "project": project.name,
            "efforts": rows}
