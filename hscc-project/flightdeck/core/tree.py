"""Nested-project tree: ``tree.yaml`` load, validation, atomic save with backup.

Design: ``docs/design/2026-12-24-nested-projects.md`` (part 1 of the build).

hscc owns the tree in this NEW file next to the registry; the registry file
itself never changes here. Released versions refuse an entry without ``repo``
and drop fields they do not know when they save, so anything new in the
registry would break a rollback — the whole nested model therefore lives in
``tree.yaml``, which an older version simply never opens.

Document shape (``SUPPORTED_VERSION = 1``)::

    version: 1
    nodes:
      - name: shop               # umbrella / effort / repo — unique, and NOT
        kind: umbrella           #   a name the registry already uses
        resources:               # inherited by descendants, nearest wins
          - {name: staging, mode: one-writer}
          - {name: production, mode: operator-only}
      - name: checkout
        kind: effort             # an effort is work with an end that spans repos
        parent: shop             # exactly one parent; must be an umbrella
        uses: [shop-api, shop-app]   # registry entries this effort draws on
        brief: ~/briefs/checkout.md
    parents:                     # registry entry -> node
      shop-api: shop

Rules enforced here (design, Model): unknown names, a parent that is not an
umbrella, a name already used by the registry, and cycles are refused. A
missing file means "no tree" and costs nothing. A broken or newer-versioned
file is reported and NEVER rewritten.

Release law (design, Upgrading) — pinned by tests/test_tree.py:

* the registry file stays byte-identical through upgrade/use/rollback: no
  function in this module reads-or-writes it; ``registry_names`` is passed in;
* nothing is created until the operator opts in: a missing tree file returns
  ``None`` and writes nothing;
* rollback is safe: the saved file is plain mapping yaml under three
  documented keys, and the registry is untouched for the old version to read;
* the resource lock has exactly ONE claim point, :func:`claim_resource_lock`
  (built on in the one-writer gate task). It requires a backend — the adapter
  onto the patched Hermes' host-wide lock — and REFUSES while that backend
  reports it is not running. Fail-closed: no backend wired means no lock.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Protocol

import yaml

from . import registry as _registry

#: This version of hscc reads/writes tree files with ``version:`` this value.
#: A higher on-disk version is a newer hscc's file: report, never rewrite.
SUPPORTED_VERSION = 1

DEFAULT_TREE = "~/.flightdeck/tree.yaml"

#: Next to the registry: same home, different filename.
DEFAULT_TREE_BASENAME = "tree.yaml"

KINDS = ("repo", "umbrella", "effort")
RESOURCE_MODES = ("one-writer", "operator-only")

_DOC_KEYS = ("version", "nodes", "parents")
_NODE_KEYS = ("name", "kind", "parent", "uses", "brief", "resources")
_RESOURCE_KEYS = ("name", "mode")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class TreeError(Exception):
    """Base class for tree errors. A broken tree is ALWAYS reported."""


class MissingTreeError(TreeError):
    """A tree file was explicitly required but is not there."""


class MalformedTreeError(TreeError):
    """The document does not match the version-1 schema, or is not parseable."""


class NewerTreeVersionError(TreeError):
    """The file was written by a newer hscc. Report, never rewrite."""


class ResourceLockError(TreeError):
    """The resource lock cannot be claimed (or such a resource does not exist)."""


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Resource:
    """A named resource with a claim mode, defined on an umbrella."""

    name: str
    mode: str  # one-writer | operator-only


@dataclass
class Node:
    """One node of the tree."""

    name: str
    kind: str
    parent: str | None = None
    uses: list[str] | None = None
    brief: str | None = None
    resources: list[Resource] = field(default_factory=list)


@dataclass
class Tree:
    """The parsed, validated tree."""

    nodes: list[Node] = field(default_factory=list)
    parents: dict[str, str] = field(default_factory=dict)
    version: int = SUPPORTED_VERSION

    def node(self, name: str) -> Node | None:
        for n in self.nodes:
            if n.name == name:
                return n
        return None

    def ancestors(self, name: str) -> list[Node]:
        """Nearest ancestor first. The single-parent law plus validation make
        this walk terminating; it is capped anyway as a belt-and-braces stop
        against a tree assembled in memory with a cycle."""
        out: list[Node] = []
        seen = {name}
        cur = self.node(name)
        while cur is not None and cur.parent:
            if cur.parent in seen:
                break
            parent = self.node(cur.parent)
            if parent is None:
                break
            out.append(parent)
            seen.add(parent.name)
            cur = parent
        return out

    def resources_for(self, name: str) -> list[Resource]:
        """Resources visible at ``name``: inherited from ancestors, the
        NEAREST definition wins (design, Model)."""
        chain = list(reversed(self.ancestors(name)))  # farthest first
        if self.node(name) is not None:
            chain.append(self.node(name))
        winner: dict[str, Resource] = {}
        for node in chain:
            for r in node.resources:
                winner[r.name] = r
        return list(winner.values())

    def to_doc(self) -> dict:
        """The yaml-ready document, key order as documented."""
        doc: dict = {"version": self.version}
        rows = []
        for n in self.nodes:
            row: dict = {"name": n.name, "kind": n.kind}
            if n.parent is not None:
                row["parent"] = n.parent
            if n.uses is not None:
                row["uses"] = list(n.uses)
            if n.brief is not None:
                row["brief"] = n.brief
            if n.resources:
                row["resources"] = [
                    {"name": r.name, "mode": r.mode} for r in n.resources
                ]
            rows.append(row)
        doc["nodes"] = rows
        if self.parents:
            doc["parents"] = dict(self.parents)
        return doc


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def resolve_tree_path(path: str | None = None) -> Path:
    """Default the tree path next to the registry: ``<registry dir>/tree.yaml``.

    ``None`` -> ``~/.flightdeck/tree.yaml`` (the DEFAULT_REGISTRY's dir); an
    explicit registry-shaped path contributes only its directory.
    """
    if path is None:
        base = Path(os.path.expanduser(_registry.DEFAULT_REGISTRY))
        return base.parent / DEFAULT_TREE_BASENAME
    p = Path(os.path.expanduser(path))
    if p.name and p.suffix in (".yaml", ".yml"):
        return p.parent / DEFAULT_TREE_BASENAME
    return p


# --------------------------------------------------------------------------- #
# Parse + validate
# --------------------------------------------------------------------------- #

def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _bad(msg: str) -> MalformedTreeError:
    return MalformedTreeError(msg)


def _checked_mapping(obj, where: str) -> dict:
    if not isinstance(obj, dict):
        raise _bad(f"{where}: expected a mapping, got {type(obj).__name__}")
    return obj


def _checked_name(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{where}: name must be a non-empty string, got {value!r}")
    if "/" in value or any(c.isspace() for c in value):
        raise _bad(f"{where}: name {value!r} must not contain '/' or whitespace")
    return value


def _checked_string(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{where}: expected a non-empty string, got {value!r}")
    return value


def _reject_extras(row: Mapping, allowed: tuple, where: str) -> None:
    extras = sorted(set(row) - set(allowed))
    if extras:
        raise _bad(f"{where}: unknown key(s) {', '.join(extras)}")


def _parse_resources(raw, where: str) -> list[Resource]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _bad(f"{where} resources: expected a list, got {type(raw).__name__}")
    out: list[Resource] = []
    for i, item in enumerate(raw):
        rw = f"{where} resources[{i}]"
        row = _checked_mapping(item, rw)
        _reject_extras(row, _RESOURCE_KEYS, rw)
        name = _checked_name(row.get("name"), rw)
        mode = row.get("mode")
        if mode not in RESOURCE_MODES:
            raise _bad(f"{rw}: mode must be one of {list(RESOURCE_MODES)}, got {mode!r}")
        out.append(Resource(name=name, mode=mode))
    return out


def _parse_doc(doc, registry_names: Iterable[str] | None, source: str) -> Tree:
    where = source or "tree document"
    row = _checked_mapping(doc, where)
    _reject_extras(row, _DOC_KEYS, where)

    version = row.get("version")
    if not _is_int(version):
        raise _bad(f"{where}: 'version' must be an integer, got {version!r}")
    if version > SUPPORTED_VERSION:
        raise NewerTreeVersionError(
            f"{where}: file version {version} is newer than this hscc supports "
            f"({SUPPORTED_VERSION}); upgrade hscc — this file will not be rewritten"
        )
    if version < SUPPORTED_VERSION:
        raise _bad(
            f"{where}: file version {version} is no longer supported "
            f"(this hscc writes version {SUPPORTED_VERSION})"
        )

    raw_nodes = row.get("nodes")
    if raw_nodes is None:
        raw_nodes = []
    if not isinstance(raw_nodes, list):
        raise _bad(f"{where}: 'nodes' must be a list, got {type(raw_nodes).__name__}")

    nodes: list[Node] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_nodes):
        nwhere = f"{where} nodes[{i}]"
        nrow = _checked_mapping(item, nwhere)
        _reject_extras(nrow, _NODE_KEYS, nwhere)
        name = _checked_name(nrow.get("name"), nwhere)
        if name in seen:
            raise _bad(f"{nwhere}: duplicate node name {name!r}")
        seen.add(name)
        kind = nrow.get("kind")
        if kind not in KINDS:
            raise _bad(f"{nwhere} ({name}): kind must be one of {list(KINDS)}, got {kind!r}")
        parent = nrow.get("parent")
        if parent is not None:
            parent = _checked_name(parent, f"{nwhere} ({name}) parent")
        uses_raw = nrow.get("uses")
        uses: list[str] | None = None
        if kind == "effort":
            if uses_raw is None:
                raise _bad(f"{nwhere} ({name}): an effort needs 'uses' (registry entries)")
            if not isinstance(uses_raw, list):
                raise _bad(
                    f"{nwhere} ({name}): 'uses' must be a list, "
                    f"got {type(uses_raw).__name__}"
                )
            uses = [
                _checked_name(u, f"{nwhere} ({name}) uses[{j}]")
                for j, u in enumerate(uses_raw)
            ]
        elif uses_raw is not None:
            raise _bad(f"{nwhere} ({name}): 'uses' is only valid for an effort")
        brief = nrow.get("brief")
        if brief is not None:
            brief = _checked_string(brief, f"{nwhere} ({name}) brief")
        resources = _parse_resources(nrow.get("resources"), f"{nwhere} ({name})")
        nodes.append(Node(name=name, kind=kind, parent=parent,
                          uses=uses, brief=brief, resources=resources))

    by_name = {n.name: n for n in nodes}

    # parent targets: exist, are umbrellas, no self-parent, no cycles
    for n in nodes:
        if n.parent is None:
            continue
        p = by_name.get(n.parent)
        if p is None:
            raise _bad(f"{where}: node {n.name!r} has parent {n.parent!r} — no such node")
        if p.kind != "umbrella":
            raise _bad(
                f"{where}: node {n.name!r} has parent {n.parent!r} "
                f"which is kind {p.kind!r}, not 'umbrella'"
            )
        walk: set[str] = {n.name}
        cur: Node | None = n
        while cur is not None and cur.parent:
            if cur.parent in walk:
                raise _bad(f"{where}: parent cycle involving {cur.parent!r}")
            walk.add(cur.parent)
            cur = by_name.get(cur.parent)

    # registry cross-checks — only when the caller supplies the registry names
    reg_names: set[str] = set(registry_names) if registry_names is not None else set()
    if registry_names is not None:
        for n in nodes:
            if n.name in reg_names:
                raise _bad(
                    f"{where}: node name {n.name!r} is already used by a "
                    "registry entry"
                )
        for n in nodes:
            for u in (n.uses or []):
                if u not in reg_names:
                    raise _bad(
                        f"{where}: effort {n.name!r} uses {u!r} — no such "
                        "registry entry"
                    )

    # parents map: registry entry -> node
    raw_parents = row.get("parents")
    parents: dict[str, str] = {}
    if raw_parents is None:
        raw_parents = {}
    if not isinstance(raw_parents, dict):
        raise _bad(f"{where}: 'parents' must be a mapping, got {type(raw_parents).__name__}")
    for key, val in raw_parents.items():
        pwhere = f"{where} parents[{key!r}]"
        _checked_name(key, pwhere)
        _checked_name(val, pwhere)
        if val not in by_name:
            raise _bad(f"{pwhere}: {val!r} — no such node")
        if registry_names is not None and key not in reg_names:
            raise _bad(f"{pwhere}: {key!r} — no such registry entry")
        parents[key] = val

    return Tree(nodes=nodes, parents=parents, version=version)


def _read_doc_bytes(data: bytes, source: str) -> object:
    try:
        return yaml.safe_load(data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise MalformedTreeError(f"{source}: unreadable yaml — {exc}") from exc


def parse_tree(doc, registry_names: Iterable[str] | None = None,
               source: str = "") -> Tree:
    """Validate a plain document into a :class:`Tree`. Raises TreeError."""
    return _parse_doc(doc, registry_names, source)


# --------------------------------------------------------------------------- #
# Load / save
# --------------------------------------------------------------------------- #

def load_tree(path: str | None = None, *,
              registry_names: Iterable[str] | None = None) -> Tree | None:
    """Read + validate the tree file. Returns ``None`` when there is no tree.

    ``registry_names`` are the registry entry names used for the cross-checks
    (node-name collision, ``uses``, ``parents`` keys). Pass ``None`` to skip
    them; pass the loaded registry's names for the full design law. This
    module never opens the registry file itself — keeping its bytes untouched
    is release law.

    A missing file means "no tree" and costs nothing. A broken file raises
    :class:`TreeError`; it is never silently repaired.
    """
    p = Path(os.path.expanduser(path)) if path is not None else resolve_tree_path()
    if not p.exists():
        return None
    doc = _read_doc_bytes(p.read_bytes(), str(p))
    return _parse_doc(doc, registry_names, str(p))


def require_tree(path: str | None = None, *,
                 registry_names: Iterable[str] | None = None) -> Tree:
    """Like :func:`load_tree` but a missing file is a MissingTreeError."""
    t = load_tree(path, registry_names=registry_names)
    if t is None:
        p = Path(os.path.expanduser(path)) if path is not None else resolve_tree_path()
        raise MissingTreeError(f"no tree file at {p} (run the tree link command to create one)")
    return t


def save_tree(tree: Tree, path: str | None = None) -> None:
    """Atomically write the tree, backing up the previous bytes first.

    Write order: previous file -> ``<name>.bak``, new bytes -> temp file in the
    same directory -> ``os.replace``. A crash at any point leaves either the
    old file or the new one, never a half-written tree.

    Guard (design law: a broken or newer-versioned file is reported and never
    rewritten): the existing file — if any — is re-validated before anything
    is touched. A broken or newer on-disk file raises and stays untouched,
    no backup taken.
    """
    p = Path(os.path.expanduser(path)) if path is not None else resolve_tree_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    if p.exists():
        existing = p.read_bytes()
        if existing:
            doc = _read_doc_bytes(existing, str(p))
            if isinstance(doc, dict) and _is_int(doc.get("version")) \
                    and doc["version"] > SUPPORTED_VERSION:
                raise NewerTreeVersionError(
                    f"{p}: file version {doc['version']} is newer than this hscc "
                    f"supports ({SUPPORTED_VERSION}); refusing to rewrite it"
                )
            # validate against the tree being written's own name space; a
            # broken on-disk file never survives a save attempt
            _parse_doc(doc, None, str(p))
            bak = p.with_name(p.name + ".bak")
            bak.write_bytes(existing)

    data = yaml.safe_dump(tree.to_doc(), sort_keys=False)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    finally:
        if tmp.exists():  # pragma: no cover - only on the failure path
            tmp.unlink()


# --------------------------------------------------------------------------- #
# The one claim point for the resource lock (release law 4)
# --------------------------------------------------------------------------- #

class LockBackend(Protocol):
    """The adapter onto the patched Hermes' host-wide lock.

    ``status()`` reports whether that lock machinery is live (``"running"`` /
    ``"not_running"``); ``claim(resource, task)`` performs the claim. The
    adapter onto the real dispatch-gate patch lands with the one-writer gate
    task; until then nothing reports ``"running"`` and the lock is never
    claimable — which is exactly the release-law behaviour, not a placeholder.
    """

    def status(self) -> str: ...

    def claim(self, resource: str, task: str) -> None: ...


def claim_resource_lock(tree: Tree, resource: str, task: str, *,
                        backend: LockBackend | None) -> bool:
    """Claim ``resource`` for ``task`` through the host-wide lock. Single
    claim point — the one-writer gate (later task) is the only caller.

    Release law: the lock is NEVER claimed while the patched Hermes is not
    running. ``backend`` is required for a claim to mean anything; ``None``
    (not wired, patch absent, bootstrap not run, gateway not restarted) is
    treated as not running and REFUSED. An ``operator-only`` resource is
    never claimable by a card at all. Raises :class:`ResourceLockError` on
    every refusal so the caller holds the card with that reason.
    """
    visible = {r.name: r for r in _all_resources(tree)}
    res = visible.get(resource)
    if res is None:
        raise ResourceLockError(
            f"resource {resource!r} is not defined on this tree or its ancestors"
        )
    if res.mode == "operator-only":
        raise ResourceLockError(
            f"resource {resource!r} is operator-only; a card may never claim it"
        )

    status = "not_running" if backend is None else backend.status()
    if status != "running":
        raise ResourceLockError(
            f"one-writer lock NOT active (patched Hermes not running: {status!r}); "
            f"refusing to claim resource {resource!r}"
        )
    backend.claim(resource, task)
    return True


def _all_resources(tree: Tree) -> Iterable[Resource]:
    for n in tree.nodes:
        yield from n.resources
