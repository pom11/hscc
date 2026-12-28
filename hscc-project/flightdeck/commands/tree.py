"""tree.py — ``hscc project tree`` / ``tree link`` / ``tree unlink``.

Build task 2 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), presented over
:mod:`flightdeck.core.tree` (the tree file's single owner from task 1).
All load/validate/save law lives in core — this module is argparse, the
endpoint checks the CLI adds, and the rendering.

Surface note (reviewer decision recorded on card t_91195bc9): the design's
line ``hscc project link CHILD PARENT`` names a verb that is ALREADY
released — ``hscc project link <project> <session-id>`` binds a session to
a project, with the same two-positional shape. The design's own upgrade law
says a stand-alone install behaves the same as today, so the tree surface
is a subform of the ``tree`` command — exactly the name core/tree.py's
``MissingTreeError`` prints ("run the tree link command"). The released
session ``link``/``unlink`` are untouched, pinned by
tests/test_tree_commands.py::test_session_link_surface_untouched.

Commands:
    tree                    print the tree (read-only, --json supported)
    tree add NAME --kind K  create a node — the command that creates the
        [--parent P]          FIRST tree file, so a fresh install no longer
        [--uses a,b]          needs a hand-written tree.yaml
        [--brief PATH]
    tree link CHILD PARENT  CHILD is a registry entry (parents map) or an
                            existing node (parent field); PARENT must be an
                            existing node — an umbrella for the node case
    tree unlink CHILD [PARENT]   the inverse; naming PARENT must match the
                            current link
    tree remove NAME        drop a node; refused while children, parents
                            rows or anything else still point at it,
                            naming what points

Law inherited from core/tree.py and honoured here:
* both endpoints are validated BEFORE anything is written — an unknown
  name is refused and the file keeps its bytes (design, Model);
* a mutation is re-validated as a whole document (``parse_tree``) before
  it is saved, so a new cycle is refused at the command, not on next
  read (cycles never survive a save);
* a broken or newer tree file is reported and never rewritten;
* ``save_tree`` is the only writer — backup + atomic replace;
* the registry file is only ever read (release law: byte-identical), and
  this command never opens it through any other path.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..core import registry, tree

#: The one-writer lock has no adapter until the dispatch-gate task wires one
#: (core/tree.py: ``claim_resource_lock`` refuses with ``backend=None``).
#: Design, Upgrading: this command SAYS that, it never implies it.
LOCK_REASON = (
    "patched Hermes not running — run `hscc bootstrap --yes` and restart "
    "the gateway once it is green"
)


def _fail(msg: str) -> int:
    print(f"project tree: {msg}", file=sys.stderr)
    return 1


# --------------------------------------------------------------------------- #
# Shared loads
# --------------------------------------------------------------------------- #

def _tree_file(args: argparse.Namespace):
    """tree.yaml sits next to the registry the CLI was handed."""
    return tree.resolve_tree_path(args.registry)


def _registry_names(args: argparse.Namespace) -> list[str]:
    return [p.name for p in registry.load_registry(args.registry)]


def _load(args: argparse.Namespace, *, allow_missing: bool):
    """Load tree + registry names. Returns (tree|None, names) — or raises
    :class:`_LoadError` carrying the message the command must print."""
    names = _registry_names(args)
    try:
        t = tree.load_tree(str(_tree_file(args)), registry_names=names)
    except tree.TreeError as exc:
        raise _LoadError(str(exc)) from exc
    if t is None and not allow_missing:
        raise _LoadError(
            f"no tree file at {_tree_file(args)} — nothing to change "
            "(run the tree link command to create one)"
        )
    return t, names


class _LoadError(Exception):
    """A read-side refusal: report verbatim, exit 1, write nothing."""


# --------------------------------------------------------------------------- #
# tree — render
# --------------------------------------------------------------------------- #

def _render_node(node, depth: int) -> list[str]:
    pad = "  " * (depth + 1)
    lines = [f"{pad}{node.name} [{node.kind}]"]
    if node.resources:
        rendered = ", ".join(f"{r.name} ({r.mode})" for r in node.resources)
        lines.append(f"{pad}  resources: {rendered}")
    if node.uses:
        lines.append(f"{pad}  uses: {', '.join(node.uses)}")
    if node.brief:
        lines.append(f"{pad}  brief: {node.brief}")
    return lines


def _render_tree(t: tree.Tree, path) -> str:
    lines = [f"tree: {path}", "nodes:"]
    children = {n.name: [] for n in t.nodes}
    roots = []
    for n in t.nodes:
        if n.parent and n.parent in children:
            children[n.parent].append(n)
        else:
            roots.append(n)

    def walk(node, depth):
        lines.extend(_render_node(node, depth))
        for kid in children[node.name]:
            walk(kid, depth + 1)

    for r in roots:
        walk(r, 0)
    lines.append("parents:")
    if t.parents:
        for entry in sorted(t.parents):
            lines.append(f"  {entry} -> {t.parents[entry]}")
    else:
        lines.append("  (none)")
    lines.append(f"one-writer lock: NOT active — {LOCK_REASON}")
    return "\n".join(lines)


def cmd_tree(args: argparse.Namespace) -> int:
    try:
        t, names = _load(args, allow_missing=True)
    except _LoadError as exc:
        return _fail(str(exc))
    path = _tree_file(args)
    if getattr(args, "json", False):
        doc = {
            "version": t.version if t is not None else tree.SUPPORTED_VERSION,
            "path": str(path),
            "exists": t is not None,
            "nodes": t.to_doc()["nodes"] if t is not None else [],
            "parents": dict(t.parents) if t is not None else {},
            "lock": {"active": False, "reason": LOCK_REASON},
        }
        print(_json.dumps(doc, indent=2))
        return 0
    if t is None:
        print(f"no tree file at {path}")
        print("nothing is grouped; standalone projects are unaffected. "
              "Add the first link with: hscc project tree link CHILD PARENT")
        return 0
    print(_render_tree(t, path))
    return 0


# --------------------------------------------------------------------------- #
# tree link — both endpoints validated, cycles refused
# --------------------------------------------------------------------------- #

def _refuse_unknown_endpoints(t: tree.Tree, names, child: str, parent: str):
    """Return an error string unless CHILD (entry or node) and PARENT (node)
    both exist. Node names never equal registry names — the file-level law
    refuses such a collision — so the two cases cannot be ambiguous."""
    child_node = t.node(child)
    if child_node is None and child not in names:
        return f"link {child!r} {parent!r}: {child!r} — no such registry entry or node"
    if t.node(parent) is None:
        return f"link {child!r} {parent!r}: {parent!r} — no such node"
    return None


def _validate_and_save(t: tree.Tree, names, args) -> int:
    """Re-validate the WHOLE pending document before writing: a new cycle or
    any other law breach is refused here and the file keeps its bytes.
    Then save through core's single writer (backup + atomic replace)."""
    try:
        tree.parse_tree(t.to_doc(), names, source="pending change")
    except tree.TreeError as exc:
        return _fail(str(exc))
    try:
        tree.save_tree(t, str(_tree_file(args)))
    except tree.TreeError as exc:  # e.g. a broken/newer file appeared
        return _fail(str(exc))
    return 0


def cmd_tree_link(args: argparse.Namespace) -> int:
    try:
        t, names = _load(args, allow_missing=True)
    except _LoadError as exc:
        return _fail(str(exc))
    if t is None:
        t = tree.Tree()  # a link is the operator opting in — but the
                         # endpoint checks below still refuse to invent nodes
    child, parent = args.child, args.parent

    if child == parent:
        return _fail(f"link {child!r} {parent!r}: a name cannot link to itself")
    err = _refuse_unknown_endpoints(t, names, child, parent)
    if err:
        return _fail(err)

    child_node = t.node(child)
    if child_node is not None:
        parent_node = t.node(parent)
        if parent_node.kind != "umbrella":
            return _fail(
                f"link {child!r} {parent!r}: node {parent!r} is kind "
                f"{parent_node.kind!r}, not 'umbrella'"
            )
        child_node.parent = parent
    else:
        current = t.parents.get(child)
        if current == parent:
            print(f"{child} is already linked to {parent} — nothing written.")
            return 0
        t.parents[child] = parent

    rc = _validate_and_save(t, names, args)
    if rc != 0:
        return rc
    print(f"linked {child} -> {parent}")
    return 0


# --------------------------------------------------------------------------- #
# tree unlink — the inverse, equally validated
# --------------------------------------------------------------------------- #

def cmd_tree_unlink(args: argparse.Namespace) -> int:
    try:
        t, names = _load(args, allow_missing=False)
    except _LoadError as exc:
        return _fail(str(exc))
    child, want_parent = args.child, args.parent

    child_node = t.node(child)
    if child_node is None and child not in names:
        return _fail(
            f"unlink {child!r}: no such registry entry or node"
        )

    if child_node is not None:
        current = child_node.parent
        if current is None:
            print(f"{child} has no parent — nothing to unlink.")
            return 0
        if want_parent is not None and want_parent != current:
            return _fail(
                f"unlink {child!r}: node is a child of {current!r}, "
                f"not {want_parent!r} — nothing removed"
            )
        child_node.parent = None
        rc = _validate_and_save(t, names, args)
        if rc != 0:
            return rc
        print(f"unlinked {child} (was: parent {current})")
        return 0

    current = t.parents.get(child)
    if current is None:
        print(f"{child} is not linked — nothing to unlink.")
        return 0
    if want_parent is not None and want_parent != current:
        return _fail(
            f"unlink {child!r}: {child} is linked to {current!r}, "
            f"not {want_parent!r} — nothing removed"
        )
    del t.parents[child]
    rc = _validate_and_save(t, names, args)
    if rc != 0:
        return rc
    print(f"unlinked {child} (was: {child} -> {current})")
    return 0


# --------------------------------------------------------------------------- #
# tree add — the node creator (NESTED 02b)
# --------------------------------------------------------------------------- #

def cmd_tree_add(args: argparse.Namespace) -> int:
    """Create a node. Same law as link: the WHOLE pending document
    re-passes ``parse_tree`` before ``save_tree`` is touched, so a fresh
    install gets its first tree file only from a VALID first node, and a
    broken/newer existing file keeps its bytes."""
    try:
        t, names = _load(args, allow_missing=True)
    except _LoadError as exc:
        return _fail(str(exc))
    if t is None:
        t = tree.Tree()  # `add` is the command that creates the file
    name, kind = args.name, args.kind

    uses = None
    if args.uses is not None:
        uses = [u.strip() for u in args.uses.split(",") if u.strip()]
        if kind != "effort":
            return _fail(f"add {name!r}: --uses is only valid for an effort")
        if not uses:
            return _fail(f"add {name!r}: --uses names nothing — "
                         "pass a comma-separated list of registry entries")
    if kind == "effort" and uses is None:
        return _fail(f"add {name!r}: an effort needs --uses "
                     "(comma-separated registry entries)")

    if t.node(name) is not None:
        return _fail(f"add {name!r}: a node {name!r} already exists")
    if name in names:
        return _fail(f"add {name!r}: {name!r} is already used by a "
                     "registry entry — node names must be new")
    if args.parent is not None and args.parent == name:
        return _fail(f"add {name!r}: a name cannot be its own parent")

    t.nodes.append(tree.Node(name=name, kind=kind, parent=args.parent,
                             uses=uses, brief=args.brief))
    rc = _validate_and_save(t, names, args)
    if rc != 0:
        return rc
    print(f"added node {name} [{kind}]")
    return 0


# --------------------------------------------------------------------------- #
# tree remove — refuses while anything points at the node (NESTED 02b)
# --------------------------------------------------------------------------- #

def cmd_tree_remove(args: argparse.Namespace) -> int:
    """Remove a node, refusing while other parts of the document still
    point at it and NAMING every pointer. A registry entry is not a node —
    that is `tree unlink`'s job (and `project remove`'s own tree guard)."""
    try:
        t, names = _load(args, allow_missing=False)
    except _LoadError as exc:
        return _fail(str(exc))
    name = args.name

    if t.node(name) is None:
        if name in names:
            return _fail(
                f"remove {name!r}: {name!r} is a registry entry, not a node "
                "— drop its link with `hscc project tree unlink`, and "
                "`hscc project remove` retires the entry itself"
            )
        return _fail(f"remove {name!r}: no such node")

    kids = [n.name for n in t.nodes if n.parent == name]
    linked = sorted(k for k, v in t.parents.items() if v == name)
    if kids or linked:
        parts = []
        if kids:
            parts.append("nodes with it as parent: " + ", ".join(kids))
        if linked:
            parts.append("registry entries linked to it: " + ", ".join(linked))
        return _fail(
            f"remove {name!r}: refused — " + "; ".join(parts)
            + " — nothing removed"
        )

    t.nodes = [n for n in t.nodes if n.name != name]
    rc = _validate_and_save(t, names, args)
    if rc != 0:
        return rc
    print(f"removed node {name}")
    return 0


# --------------------------------------------------------------------------- #
# argparse
# --------------------------------------------------------------------------- #

def build_subparser(sub: argparse._SubParsersAction) -> None:
    sp = sub.add_parser(
        "tree",
        help="show the nested-project tree; tree add/link/unlink/remove edit it",
        epilog=(
            "examples:\n"
            "  hscc project tree\n"
            "  hscc project tree add shop --kind umbrella\n"
            "  hscc project tree add checkout --kind effort --parent shop "
            "--uses shop-api,shop-app --brief ~/briefs/checkout.md\n"
            "  hscc project tree link shop-api shop\n"
            "  hscc project tree link checkout shop\n"
            "  hscc project tree unlink shop-api shop\n"
            "  hscc project tree remove checkout\n"
            "Note: `hscc project link <project> <session-id>` is the "
            "RELEASED session binder and is unchanged by this command."
        ),
    )
    sp.set_defaults(func=cmd_tree)
    tsub = sp.add_subparsers(dest="tree_action", metavar="ACTION")

    ap = tsub.add_parser(
        "add",
        help="create a node — the command that writes the first tree.yaml",
        epilog=(
            "examples:\n"
            "  hscc project tree add shop --kind umbrella\n"
            "  hscc project tree add checkout --kind effort --parent shop "
            "--uses shop-api,shop-app --brief ~/briefs/checkout.md\n"
            "Law: the whole document is re-validated before anything is "
            "saved; a name the registry already uses is refused."
        ),
    )
    ap.add_argument("name", help="node name (must not collide with a registry entry)")
    ap.add_argument("--kind", required=True, choices=list(tree.KINDS),
                    help="umbrella | effort | repo")
    ap.add_argument("--parent", default=None,
                    help="existing umbrella to nest the node under")
    ap.add_argument("--uses", default=None,
                    help="comma-separated registry entries (effort only)")
    ap.add_argument("--brief", default=None,
                    help="path to the effort's brief file")
    ap.set_defaults(func=cmd_tree_add, tree_action="add")

    lp = tsub.add_parser(
        "link",
        help="link CHILD (registry entry or node) under PARENT (a node)",
        epilog=(
            "examples:\n"
            "  hscc project tree link shop-api shop   (registry entry -> node)\n"
            "  hscc project tree link checkout shop   (node -> umbrella)"
        ),
    )
    lp.add_argument("child", help="registry entry or tree node to link")
    lp.add_argument("parent", help="existing node it is linked under")
    lp.set_defaults(func=cmd_tree_link, tree_action="link")

    up = tsub.add_parser(
        "unlink",
        help="remove a link (PARENT, if given, must match the current one)",
        epilog="example: hscc project tree unlink shop-api shop",
    )
    up.add_argument("child", help="registry entry or tree node to unlink")
    up.add_argument("parent", nargs="?", default=None,
                    help="the parent it is currently linked under")
    up.set_defaults(func=cmd_tree_unlink, tree_action="unlink")

    rp = tsub.add_parser(
        "remove",
        help="remove a node (refused while anything still points at it)",
        epilog=(
            "example: hscc project tree remove checkout\n"
            "A node with children or linked registry entries is refused by "
            "name — unlink them first."
        ),
    )
    rp.add_argument("name", help="existing node to remove")
    rp.set_defaults(func=cmd_tree_remove, tree_action="remove")


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py. The tree file lives next to the registry handed
    in; nothing here resolves any other home."""
    args.registry = registry_path
    func = getattr(args, "func", None)
    if func is None:
        return _fail("no action — try `hscc project tree --help`")
    return func(args)
