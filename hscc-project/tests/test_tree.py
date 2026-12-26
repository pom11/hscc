"""Tests for ``flightdeck.core.tree`` — tree.yaml load, validation, atomic save.

Build task 1 of the nested-projects design (docs/design/2026-12-24-nested-projects.md).
Everything writes under pytest ``tmp_path``; nothing here reads or writes a real
``~/.flightdeck``.

The four release-law pins (design "Upgrading" contract), in RELEASE LAW order:

  1. the registry file stays byte-identical through upgrade/use/rollback;
  2. nothing changes until the operator opts in (no tree file = nothing created);
  3. safe rollback: an older reader that never heard of tree.yaml still reads
     the registry byte-for-byte, and the saved tree is plain documented yaml;
  4. the gate NEVER claims the resource lock while the patched Hermes is
     not running — the single claim point refuses, fail-closed by default.
"""

import os

import pytest
import yaml

from flightdeck.core import registry, tree


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

REGISTRY_ROWS = """\
projects:
  - name: shop-api
    repo: ~/repos/shop-api
    board: shop-api
  - name: shop-app
    repo: ~/repos/shop-app
    board: shop-app
  - name: solo
    repo: ~/repos/solo
"""

TREE_DOC = """\
version: 1
nodes:
  - name: shop
    kind: umbrella
    resources:
      - {name: staging, mode: one-writer}
      - {name: production, mode: operator-only}
  - name: checkout
    kind: effort
    parent: shop
    uses: [shop-api, shop-app]
    brief: ~/briefs/checkout.md
parents:
  shop-api: shop
  shop-app: shop
"""


def seed(tmp_path, tree_text=TREE_DOC):
    """Write a registry + tree file under tmp_path; return (reg_path, tree_path)."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    tp = tmp_path / "tree.yaml"
    if tree_text is not None:
        tp.write_text(tree_text, encoding="utf-8")
    return reg, tp


def registry_names(reg_path):
    return [p.name for p in registry.load_registry(str(reg_path))]


# --------------------------------------------------------------------------- #
# Load
# --------------------------------------------------------------------------- #

def test_missing_tree_file_is_no_tree_and_costs_nothing(tmp_path):
    """A missing file means 'no tree' and costs nothing (design, Model)."""
    _, tp = seed(tmp_path, tree_text=None)
    assert tree.load_tree(str(tp), registry_names=[]) is None


def test_load_parses_the_designed_document(tmp_path):
    reg, tp = seed(tmp_path)
    t = tree.load_tree(str(tp), registry_names=registry_names(reg))
    assert t.version == 1
    assert [n.name for n in t.nodes] == ["shop", "checkout"]
    shop, checkout = t.nodes
    assert shop.kind == "umbrella"
    assert checkout.kind == "effort"
    assert checkout.parent == "shop"
    assert checkout.uses == ["shop-api", "shop-app"]
    assert checkout.brief == "~/briefs/checkout.md"
    assert t.parents == {"shop-api": "shop", "shop-app": "shop"}


def test_resources_inherit_from_ancestors_nearest_wins(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
    resources:
      - {name: staging, mode: one-writer}
      - {name: shared, mode: one-writer}
  - name: shop-eu
    kind: umbrella
    parent: shop
    resources:
      - {name: shared, mode: operator-only}
  - name: checkout
    kind: effort
    parent: shop-eu
    uses: []
""")
    t = tree.load_tree(str(tp), registry_names=[])
    got = {r.name: r.mode for r in t.resources_for("checkout")}
    assert got == {"staging": "one-writer", "shared": "operator-only"}


# --------------------------------------------------------------------------- #
# Validation — every refusal from the design's Model section
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("fragment, needle", [
    ("version: 1\nnodes:\n  - name: a\n    kind: widget\n", "kind"),
    ("version: 1\nnodes:\n  - name: a\n", "kind"),                       # kind missing
    ("version: 1\nnodes:\n  - name: a\n    kind: umbrella\n    parrot: x\n", "parrot"),
    ("version: 1\nnodes:\n  - name: a\n    kind: umbrella\n  - name: a\n    kind: umbrella\n", "duplicate"),
    ("version: [oops]\nnodes: []\n", "version"),
    ("version: 2\nnodes: []\n", "version"),
    ("version: 1\nnodes: {}\n", "nodes"),
    ("version: 1\nnodes: []\nparents: []\n", "parents"),
    ("version: 1\nnodes: []\ngarbage: 1\n", "garbage"),
])
def test_malformed_documents_are_refused(tmp_path, fragment, needle):
    _, tp = seed(tmp_path, tree_text=fragment)
    with pytest.raises(tree.TreeError) as ei:
        tree.load_tree(str(tp), registry_names=[])
    assert needle in str(ei.value).lower()


def test_missing_version_is_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="nodes: []\n")
    with pytest.raises(tree.TreeError, match="version"):
        tree.load_tree(str(tp), registry_names=[])


def test_newer_version_is_reported_as_such(tmp_path):
    _, tp = seed(tmp_path, tree_text="version: 99\nnodes: []\n")
    with pytest.raises(tree.NewerTreeVersionError):
        tree.load_tree(str(tp), registry_names=[])


def test_unparseable_yaml_is_reported_not_swallowed(tmp_path):
    _, tp = seed(tmp_path, tree_text="nodes: [ this is not : valid yaml")
    with pytest.raises(tree.TreeError):
        tree.load_tree(str(tp), registry_names=[])


def test_unknown_names_are_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: checkout
    kind: effort
    parent: ghost
    uses: []
""")
    with pytest.raises(tree.TreeError, match="ghost"):
        tree.load_tree(str(tp), registry_names=[])


def test_parent_must_be_an_umbrella(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: effort-a
    kind: effort
    uses: []
  - name: effort-b
    kind: effort
    parent: effort-a
    uses: []
""")
    with pytest.raises(tree.TreeError, match="umbrella"):
        tree.load_tree(str(tp), registry_names=[])


def test_self_parent_is_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
    parent: shop
""")
    with pytest.raises(tree.TreeError, match="shop"):
        tree.load_tree(str(tp), registry_names=[])


def test_name_already_used_by_the_registry_is_refused(tmp_path):
    """A node name may not collide with a registry entry name (design, Model)."""
    reg, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop-api
    kind: umbrella
""")
    with pytest.raises(tree.TreeError, match="shop-api"):
        tree.load_tree(str(tp), registry_names=registry_names(reg))


def test_uses_must_name_registry_entries(tmp_path):
    reg, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: checkout
    kind: effort
    uses: [ghost-entry]
""")
    with pytest.raises(tree.TreeError, match="ghost-entry"):
        tree.load_tree(str(tp), registry_names=registry_names(reg))


def test_parents_must_name_a_node(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes: []
parents:
  shop-api: ghost
""")
    with pytest.raises(tree.TreeError, match="ghost"):
        tree.load_tree(str(tp), registry_names=[])


def test_effort_without_uses_is_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: checkout
    kind: effort
""")
    with pytest.raises(tree.TreeError, match="uses"):
        tree.load_tree(str(tp), registry_names=[])


def test_unknown_resource_mode_is_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
    resources:
      - {name: staging, mode: two-writer}
""")
    with pytest.raises(tree.TreeError, match="two-writer"):
        tree.load_tree(str(tp), registry_names=[])


def test_malformed_resource_entry_is_refused(tmp_path):
    _, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
    resources:
      - staging
""")
    with pytest.raises(tree.TreeError):
        tree.load_tree(str(tp), registry_names=[])


def test_registry_dependency_errors_stay_registry_errors(tmp_path):
    """Cross-check guard: a registry name that breaks registry.load_registry
    (unresolvable depends_on) must surface as RegistryError, not pass silently."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(
        "projects:\n  - name: a\n    repo: ~/a\n    depends_on: [ghost]\n",
        encoding="utf-8",
    )
    with pytest.raises(registry.RegistryError):
        registry_names(reg)


# --------------------------------------------------------------------------- #
# Save — atomic, with backup
# --------------------------------------------------------------------------- #

def test_save_round_trips_byte_stable(tmp_path):
    reg, tp = seed(tmp_path)
    names = registry_names(reg)
    t = tree.load_tree(str(tp), registry_names=names)
    tree.save_tree(t, str(tp))
    first = tp.read_bytes()
    again = tree.load_tree(str(tp), registry_names=names)
    tree.save_tree(again, str(tp))
    assert tp.read_bytes() == first  # idempotent — re-save changes nothing


def test_save_creates_backup_of_previous_bytes(tmp_path):
    reg, tp = seed(tmp_path)
    original = tp.read_bytes()
    t = tree.load_tree(str(tp), registry_names=registry_names(reg))
    t.nodes.append(tree.Node(name="extra", kind="umbrella"))
    tree.save_tree(t, str(tp))
    bak = tp.with_name(tp.name + ".bak")
    assert bak.read_bytes() == original
    assert tp.read_bytes() != original


def test_save_is_atomic_no_temp_litter_and_tree_survives(tmp_path):
    reg, tp = seed(tmp_path)
    t = tree.load_tree(str(tp), registry_names=registry_names(reg))
    tree.save_tree(t, str(tp))
    # the sanctioned backup may exist; any OTHER tree.yaml.* sibling
    # (a leaked temp file) must not
    leftovers = [p.name for p in tp.parent.iterdir()
                 if p.name.startswith("tree.yaml.") and p.name != "tree.yaml.bak"]
    assert leftovers == []


def test_save_refuses_to_rewrite_a_broken_file(tmp_path):
    """A broken file is reported and never rewritten (design, Model)."""
    _, tp = seed(tmp_path, tree_text="nodes: [ this is not : valid yaml")
    broken = tp.read_bytes()
    good = tree.Tree(nodes=[tree.Node(name="shop", kind="umbrella")])
    with pytest.raises(tree.TreeError):
        tree.save_tree(good, str(tp))
    assert tp.read_bytes() == broken  # untouched
    assert not (tp.with_name("tree.yaml.bak")).exists()


def test_save_refuses_to_rewrite_a_newer_version(tmp_path):
    _, tp = seed(tmp_path, tree_text="version: 99\nnodes: []\n")
    newer = tp.read_bytes()
    good = tree.Tree(nodes=[tree.Node(name="shop", kind="umbrella")])
    with pytest.raises(tree.NewerTreeVersionError):
        tree.save_tree(good, str(tp))
    assert tp.read_bytes() == newer
    assert not (tp.with_name("tree.yaml.bak")).exists()


def test_save_creates_parents_and_no_backup_on_first_write(tmp_path):
    tp = tmp_path / "deep" / "nested" / "tree.yaml"
    good = tree.Tree(nodes=[tree.Node(name="shop", kind="umbrella")])
    tree.save_tree(good, str(tp))
    assert tp.exists()
    assert not tp.with_name("tree.yaml.bak").exists()


# --------------------------------------------------------------------------- #
# RELEASE LAW 1 — registry byte-identical through upgrade / use / rollback
# --------------------------------------------------------------------------- #

def test_release_law_registry_bytes_identical_through_tree_lifecycle(tmp_path):
    """Tree use NEVER touches the registry file — not one byte."""
    reg, tp = seed(tmp_path)
    before = reg.read_bytes()
    names = registry_names(reg)

    t = tree.load_tree(str(tp), registry_names=names)
    t.nodes.append(tree.Node(name="ship", kind="umbrella"))
    tree.save_tree(t, str(tp))
    t2 = tree.load_tree(str(tp), registry_names=names)
    assert t2.parents == {"shop-api": "shop", "shop-app": "shop"}

    assert reg.read_bytes() == before


# --------------------------------------------------------------------------- #
# RELEASE LAW 2 — nothing changes until opt-in
# --------------------------------------------------------------------------- #

def test_release_law_no_tree_file_means_nothing_is_created(tmp_path):
    """No tree file = no tree = NO writes at all anywhere near the home dir."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    before = sorted(os.listdir(tmp_path))

    # A full "upgrade" pass: load registry, load tree (absent), save registry
    # through the registry code path — never through tree code.
    projects = registry.load_registry(str(reg))
    assert tree.load_tree(str(tmp_path / "tree.yaml"),
                         registry_names=[p.name for p in projects]) is None

    assert sorted(os.listdir(tmp_path)) == before


# --------------------------------------------------------------------------- #
# RELEASE LAW 3 — safe rollback: the previous version ignores tree.yaml
# --------------------------------------------------------------------------- #

def test_release_law_rollback_reader_sees_registry_untouched_and_plain_tree(tmp_path):
    """Simulate rollback: a reader that never heard of tree.yaml.

    The registry (all the old version knows) must parse identically, and the
    tree file must be plain yaml with no custom tags or unknown machinery —
    the old version simply never opens it.
    """
    reg, tp = seed(tmp_path)
    registry_before = registry.load_registry(str(reg))

    t = tree.load_tree(str(tp), registry_names=[p.name for p in registry_before])
    tree.save_tree(t, str(tp))

    # old-version behaviour = re-read the registry only
    assert registry.load_registry(str(reg)) == registry_before

    # the saved tree is plain mapping yaml under documented keys
    doc = yaml.safe_load(tp.read_text(encoding="utf-8"))
    assert set(doc) <= {"version", "nodes", "parents"}
    assert doc["version"] == tree.SUPPORTED_VERSION


# --------------------------------------------------------------------------- #
# RELEASE LAW 4 — the gate NEVER claims the lock when patched Hermes is absent
# --------------------------------------------------------------------------- #

class Backend:
    """Fake lock backend: records every claim the gate attempts."""

    def __init__(self, status):
        self.status_value = status
        self.claimed = []

    def status(self):
        return self.status_value

    def claim(self, resource, task):
        self.claimed.append((resource, task))


def _loaded_tree(tmp_path):
    reg, tp = seed(tmp_path)
    return tree.load_tree(str(tp), registry_names=registry_names(reg))


def test_release_law_claim_refused_when_backend_reports_not_running(tmp_path):
    t = _loaded_tree(tmp_path)
    b = Backend("not_running")
    with pytest.raises(tree.ResourceLockError, match="not running"):
        tree.claim_resource_lock(t, "staging", "t_deadbeef", backend=b)
    assert b.claimed == []


def test_release_law_lock_check_fails_closed_with_no_backend(tmp_path):
    """No backend wired (patched Hermes never detected) => refuse, don't guess."""
    t = _loaded_tree(tmp_path)
    with pytest.raises(tree.ResourceLockError, match="not running"):
        tree.claim_resource_lock(t, "staging", "t_deadbeef", backend=None)


def test_claim_allowed_only_when_backend_running_and_resource_claims_lock(tmp_path):
    t = _loaded_tree(tmp_path)
    b = Backend("running")
    assert tree.claim_resource_lock(t, "staging", "t_deadbeef", backend=b) is True
    assert b.claimed == [("staging", "t_deadbeef")]


def test_operator_only_resource_is_never_claimable(tmp_path):
    t = _loaded_tree(tmp_path)
    b = Backend("running")
    with pytest.raises(tree.ResourceLockError, match="operator-only"):
        tree.claim_resource_lock(t, "production", "t_deadbeef", backend=b)
    assert b.claimed == []


def test_unknown_resource_is_refused_before_the_backend_is_consulted(tmp_path):
    t = _loaded_tree(tmp_path)
    b = Backend("running")
    with pytest.raises(tree.ResourceLockError, match="ghost"):
        tree.claim_resource_lock(t, "ghost", "t_deadbeef", backend=b)
    assert b.claimed == []
