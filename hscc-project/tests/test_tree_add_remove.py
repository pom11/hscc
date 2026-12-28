"""NESTED 02b tests: `tree add` / `tree remove` + the `project remove` tree guard.

Two gaps found reviewing PR 1143 (build task 2 of
docs/design/2026-12-24-nested-projects.md):

1. No command creates a node, so the first umbrella had to be hand-written in
   tree.yaml and `tree link` on a fresh install can only refuse. The design's
   build order plans no such command in any other task, so this card adds
   `hscc project tree add NAME --kind umbrella|effort|repo
   [--parent P] [--uses a,b] [--brief PATH]` and `tree remove NAME`. Same law
   as link: the WHOLE pending document is re-validated before anything is
   saved; save goes through core ``save_tree`` (backup + atomic replace);
   the registry file is only ever read.

2. `project remove --apply` of a registry entry that the tree points at
   (``parents`` key, or an effort's ``uses``) left the WHOLE tree file
   invalid on the next read (reproduced against the real command before
   this law existed). Wanted: the remove command names the links and
   refuses, or removes them too when asked with ``--drop-tree-links``; the
   tree is never left unreadable by our own command. The registry file
   stays byte-identical except for what the remove command always did.

Everything writes under pytest ``tmp_path``; nothing touches a real
``~/.flightdeck``.
"""

import pytest

from flightdeck.cli import build_parser, main
from flightdeck.commands import project as project_cmd
from flightdeck.core import registry, tree as tree_core

from test_project import FakeRun, _ns
from test_tree_commands import REGISTRY_ROWS, TREE_DOC


def seed(tmp_path, tree_text=TREE_DOC):
    """Write registry + tree under tmp_path; return (prefix, reg_bytes, tree_file).

    Same shape as tests/test_tree_commands.py::seed — registry.yaml sits next
    to tree.yaml, exactly like production.
    """
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    tp = tmp_path / "tree.yaml"
    if tree_text is not None:
        tp.write_text(tree_text, encoding="utf-8")
    prefix = ["--registry", str(reg)]
    return prefix, reg.read_bytes(), tp


def tree_bytes(tp):
    return tp.read_bytes() if tp.exists() else None


# --------------------------------------------------------------------------- #
# argparse surface
# --------------------------------------------------------------------------- #

def test_tree_add_and_remove_parse_under_tree():
    parser = build_parser()
    a = parser.parse_args(["tree", "add", "shop", "--kind", "umbrella"])
    assert a.command == "tree" and a.tree_action == "add"
    assert a.name == "shop" and a.kind == "umbrella"
    assert a.parent is None and a.uses is None and a.brief is None

    b = parser.parse_args(["tree", "add", "checkout", "--kind", "effort",
                           "--parent", "shop", "--uses", "shop-api,shop-app",
                           "--brief", "~/briefs/checkout.md"])
    assert b.tree_action == "add" and b.parent == "shop"
    assert b.uses == "shop-api,shop-app" and b.brief == "~/briefs/checkout.md"

    c = parser.parse_args(["tree", "remove", "checkout"])
    assert c.tree_action == "remove" and c.name == "checkout"

    d = build_parser().parse_args(
        ["project", "remove", "shop-api", "--apply", "--drop-tree-links"])
    assert d.drop_tree_links is True and d.apply is True


# --------------------------------------------------------------------------- #
# tree add
# --------------------------------------------------------------------------- #

def test_add_umbrella_creates_the_first_tree_file(tmp_path, capsys):
    """The gap this closes: a fresh install has no tree file and every tree
    mutation used to refuse. `add` is the first writer."""
    prefix, reg_before, tp = seed(tmp_path, tree_text=None)
    assert not tp.exists()
    rc = main(prefix + ["tree", "add", "shop", "--kind", "umbrella"])
    assert rc == 0, capsys.readouterr().err
    assert tp.exists()
    t = tree_core.load_tree(str(tp), registry_names=["shop-api", "shop-app", "solo"])
    n = t.node("shop")
    assert n is not None and n.kind == "umbrella"
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before  # release law


def test_add_appends_to_an_existing_tree(tmp_path, capsys):
    prefix, reg_before, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "checkout2", "--kind", "effort",
                        "--parent", "shop", "--uses", "shop-api",
                        "--brief", "~/briefs/checkout2.md"])
    assert rc == 0, capsys.readouterr().err
    t = tree_core.load_tree(str(tp), registry_names=["shop-api", "shop-app", "solo"])
    n = t.node("checkout2")
    assert n is not None and n.kind == "effort" and n.parent == "shop"
    assert n.uses == ["shop-api"] and n.brief == "~/briefs/checkout2.md"
    assert t.node("checkout") is not None          # existing nodes survive
    assert t.parents == {"shop-api": "shop", "shop-app": "shop"}
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before
    assert tree_bytes(tp) != before


def test_add_repo_kind_is_accepted(tmp_path):
    prefix, _, tp = seed(tmp_path, tree_text=None)
    rc = main(prefix + ["tree", "add", "mirror", "--kind", "repo"])
    assert rc == 0
    assert tree_core.load_tree(str(tp), registry_names=["shop-api", "shop-app",
                                                        "solo"]).node("mirror").kind == "repo"


def test_add_effort_without_uses_is_refused_with_no_write(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "ghostly", "--kind", "effort",
                        "--parent", "shop"])
    assert rc == 1
    assert "uses" in capsys.readouterr().err
    assert tree_bytes(tp) == before


def test_add_effort_with_empty_uses_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "ghostly", "--kind", "effort",
                        "--uses", " "])
    assert rc == 1
    assert tree_bytes(tp) == before


def test_add_uses_on_a_non_effort_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path, tree_text=None)
    rc = main(prefix + ["tree", "add", "shop", "--kind", "umbrella",
                        "--uses", "shop-api"])
    assert rc == 1
    assert "--uses" in capsys.readouterr().err
    assert not tp.exists()


def test_add_uses_unknown_registry_entry_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "returns", "--kind", "effort",
                        "--parent", "shop", "--uses", "shop-api,ghost"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "ghost" in err                      # names what is wrong
    assert tree_bytes(tp) == before


def test_add_parent_must_be_an_existing_umbrella(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    # an effort cannot be a parent
    rc = main(prefix + ["tree", "add", "sub", "--kind", "effort",
                        "--parent", "checkout", "--uses", "shop-api"])
    assert rc == 1
    assert "umbrella" in capsys.readouterr().err
    # and a missing one is refused too
    rc = main(prefix + ["tree", "add", "sub", "--kind", "effort",
                        "--parent", "nowhere", "--uses", "shop-api"])
    assert rc == 1
    assert tree_bytes(tp) == before


def test_add_self_parent_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path, tree_text=None)
    rc = main(prefix + ["tree", "add", "shop", "--kind", "umbrella",
                        "--parent", "shop"])
    assert rc == 1
    assert not tp.exists()


def test_add_name_used_by_the_registry_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path, tree_text=None)
    rc = main(prefix + ["tree", "add", "shop-api", "--kind", "umbrella"])
    assert rc == 1
    assert "registry" in capsys.readouterr().err
    assert not tp.exists()


def test_add_existing_node_name_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "shop", "--kind", "umbrella"])
    assert rc == 1
    assert "already" in capsys.readouterr().err
    assert tree_bytes(tp) == before


def test_add_refused_while_the_tree_file_is_broken_or_newer(tmp_path, capsys):
    """Design law: a broken or newer-versioned file is reported, never rewritten."""
    prefix, _, tp = seed(tmp_path, tree_text="version: 1\nnodes: [oops\n")
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "add", "shop2", "--kind", "umbrella"])
    assert rc == 1
    assert tree_bytes(tp) == before

    prefix, _, tp2 = seed(tmp_path, tree_text="version: 2\nnodes: []\n")
    # (same dir: tp2 == tp; a newer file is a different refusal but the same law)
    before2 = tree_bytes(tp2)
    rc = main(prefix + ["tree", "add", "shop2", "--kind", "umbrella"])
    assert rc == 1
    assert "newer" in capsys.readouterr().err
    assert tree_bytes(tp2) == before2


# --------------------------------------------------------------------------- #
# tree remove
# --------------------------------------------------------------------------- #

def test_remove_leaf_node_leaves_a_valid_tree(tmp_path, capsys):
    prefix, reg_before, tp = seed(tmp_path)
    rc = main(prefix + ["tree", "remove", "checkout"])
    assert rc == 0, capsys.readouterr().err
    t = tree_core.load_tree(str(tp), registry_names=["shop-api", "shop-app", "solo"])
    assert t is not None and t.node("checkout") is None
    assert t.node("shop") is not None
    # the parents rows are links to `shop`, not to the removed effort:
    assert t.parents == {"shop-api": "shop", "shop-app": "shop"}
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before


def test_remove_is_refused_while_a_child_points_at_the_node(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "remove", "shop"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "checkout" in err                    # names the child
    assert tree_bytes(tp) == before


def test_remove_is_refused_while_parents_rows_point_at_the_node(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "remove", "shop"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "shop-api" in err and "shop-app" in err   # names every linking entry
    assert tree_bytes(tp) == before


def test_remove_unknown_node_is_refused(tmp_path, capsys):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["tree", "remove", "ghost"])
    assert rc == 1
    assert "ghost" in capsys.readouterr().err
    assert tree_bytes(tp) == before


def test_remove_registry_entry_says_use_unlink(tmp_path, capsys):
    """A registry entry is not a node — the refusal says what to run instead."""
    prefix, _, tp = seed(tmp_path)
    rc = main(prefix + ["tree", "remove", "shop-api"])
    assert rc == 1
    assert "unlink" in capsys.readouterr().err


def test_remove_without_a_tree_file_is_refused(tmp_path, capsys):
    prefix, _, _ = seed(tmp_path, tree_text=None)
    rc = main(prefix + ["tree", "remove", "checkout"])
    assert rc == 1
    assert "no tree file" in capsys.readouterr().err


def test_remove_unlink_remove_full_cycle(tmp_path, capsys):
    """unlink what points at the umbrella, then it removes cleanly."""
    prefix, _, tp = seed(tmp_path)
    assert main(prefix + ["tree", "unlink", "shop-api", "shop"]) == 0
    assert main(prefix + ["tree", "unlink", "shop-app", "shop"]) == 0
    assert main(prefix + ["tree", "remove", "checkout"]) == 0
    assert main(prefix + ["tree", "remove", "shop"]) == 0
    t = tree_core.load_tree(str(tp), registry_names=["shop-api", "shop-app", "solo"])
    assert t is not None and t.nodes == [] and t.parents == {}


# --------------------------------------------------------------------------- #
# gap 2 — `project remove` never leaves the tree unreadable
# --------------------------------------------------------------------------- #

def _load(prefix_tree, tmp_path):
    return tree_core.load_tree(str(prefix_tree),
                               registry_names=["shop-api", "shop-app", "solo"])


def test_project_remove_linked_entry_refused_naming_every_link(tmp_path, capsys):
    """THE reproduction, now the law: `project remove --apply` of a linked
    entry used to succeed and poison the whole tree file. It must refuse and
    name what points at the entry."""
    prefix, reg_before, tp = seed(tmp_path)
    rc = main(prefix + ["project", "remove", "shop-api", "--apply"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "shop-api -> shop" in err            # the parents row
    assert "checkout" in err                    # the effort that uses it
    assert "--drop-tree-links" in err           # the way through
    # registry byte-identical — the refusal changed NOTHING
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before
    # and the tree still reads:
    assert _load(tp, tmp_path) is not None


def test_project_remove_used_only_entry_also_refused(tmp_path, capsys):
    """An entry only in an effort's `uses` (no parents row) is a link too."""
    prefix, reg_before, tp = seed(tmp_path)
    rc = main(prefix + ["project", "remove", "shop-app", "--apply"])
    assert rc == 2
    assert "checkout" in capsys.readouterr().err
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before


def test_project_remove_with_flag_cleans_the_tree_first(tmp_path, capsys):
    """`--drop-tree-links` removes exactly the references to the entry —
    validated as a whole document, saved atomically — then removes."""
    prefix, _, tp = seed(tmp_path)
    rc = main(prefix + ["project", "remove", "shop-api", "--apply",
                        "--drop-tree-links"])
    assert rc == 0, capsys.readouterr().err
    names = [p.name for p in
             registry.load_registry(str(tmp_path / "registry.yaml"))]
    assert "shop-api" not in names and "solo" in names
    # registry lost only the shop-api rows — nothing else:
    reg_text = (tmp_path / "registry.yaml").read_text(encoding="utf-8")
    assert "shop-app" in reg_text and "solo" in reg_text
    t = _load(tp, tmp_path)                     # tree STILL READS
    assert "shop-api" not in t.parents          # its parents row is gone
    assert t.parents.get("shop-app") == "shop"  # the sibling row survives
    checkout = t.node("checkout")
    assert "shop-api" not in checkout.uses
    assert checkout.uses == ["shop-app"]


def test_project_remove_unreferenced_entry_is_untouched_behaviour(tmp_path, capsys):
    """No tree reference — the released remove behaves exactly as before,
    and the tree file keeps its bytes."""
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["project", "remove", "solo", "--apply"])
    assert rc == 0, capsys.readouterr().err
    assert tree_bytes(tp) == before


def test_project_remove_dry_run_warns_and_writes_nothing(tmp_path, capsys):
    """No --apply is the released dry-run posture: warn, change nothing."""
    prefix, reg_before, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["project", "remove", "shop-api"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "checkout" in out                    # the plan names the links
    assert "plan printed" in out
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before
    assert tree_bytes(tp) == before


def test_project_remove_flag_without_refs_touches_no_tree(tmp_path):
    prefix, _, tp = seed(tmp_path)
    before = tree_bytes(tp)
    rc = main(prefix + ["project", "remove", "solo", "--apply",
                        "--drop-tree-links"])
    assert rc == 0
    assert tree_bytes(tp) == before


def test_project_remove_fail_closed_while_the_tree_is_broken(tmp_path, capsys):
    """A tree we cannot read cannot be checked — the remove refuses outright
    (design law: a broken tree is reported, never worked around)."""
    prefix, reg_before, tp = seed(tmp_path, tree_text="version: 1\nnodes: [oops\n")
    rc = main(prefix + ["project", "remove", "solo", "--apply"])
    assert rc == 2
    assert "cannot read" in capsys.readouterr().err
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before


def test_project_remove_purge_linked_refused_before_any_step(tmp_path, capsys):
    """The purge path writes many artifacts — the guard must bite FIRST:
    no board archived, no profile touched, registry untouched."""
    prefix, reg_before, tp = seed(tmp_path)

    class RecKB:
        def __init__(self):
            self.removed = []

        def board_exists(self, slug):
            return True

        def remove_board(self, slug, *, archive=True):
            self.removed.append(slug)
            return {"slug": slug}

    kb = RecKB()
    args = _ns(name="shop-api", registry=str(tmp_path / "registry.yaml"),
               apply=True, purge=True, kanban=kb, waker_path=None,
               queue_path=None, run=FakeRun(profiles=["shop-api-orch"]))
    rc = project_cmd.cmd_remove(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "shop-api -> shop" in err and "checkout" in err
    assert kb.removed == []                     # nothing archived
    assert (tmp_path / "registry.yaml").read_bytes() == reg_before
    assert _load(tp, tmp_path) is not None      # the tree still reads


def test_no_registry_rename_command_exists(tmp_path):
    """The card's 'or renaming' clause: there is no rename verb in the
    registry surface — pinned so if one is ever added, the tree guard
    question resurfaces on purpose (it must route through the same law)."""
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["project", "rename", "shop-api", "shop-api2"])
