"""Tests for ``hscc project tree`` / ``tree link`` / ``tree unlink``.

Build task 2 of the nested-projects design
(docs/design/2026-12-24-nested-projects.md).

Surface decision pinned here: the design names ``hscc project link CHILD PARENT``
/ ``unlink``, but ``hscc project link`` is ALREADY released as the
session-to-project binder with the same two-positional shape, and the design's
upgrade law forbids changing how anything that exists behaves. The tree
mutations therefore live under the ``tree`` command as subforms
(``hscc project tree link/unlink``), the surface ``flightdeck.core.tree``
itself names in its MissingTreeError ("run the tree link command"). The
released session ``link``/``unlink`` keep working untouched — pinned by
``test_session_link_surface_untouched``.

Everything writes under pytest ``tmp_path``; nothing reads or writes a real
``~/.flightdeck``.
"""

import json

import pytest

from flightdeck.cli import build_parser, main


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
    """Write registry + tree under tmp_path; return (argv_prefix, tree_file).

    ``argv_prefix`` ends with the ``--registry`` flag pair; every command then
    resolves ``tree.yaml`` next to that registry, exactly like production.
    """
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    tp = tmp_path / "tree.yaml"
    if tree_text is not None:
        tp.write_text(tree_text, encoding="utf-8")
    return ["--registry", str(reg)], tp


def run_cli(extra_args, prefix):
    return main(prefix + extra_args)


# --------------------------------------------------------------------------- #
# Registration — ``tree`` is a top-level flightdeck command
# --------------------------------------------------------------------------- #

def test_tree_is_a_registered_top_level_command():
    import io
    parser = build_parser()
    import contextlib
    with contextlib.redirect_stderr(io.StringIO()):
        args = parser.parse_args(["tree"])
    assert args.command == "tree"


def test_tree_link_and_unlink_parse_under_tree():
    parser = build_parser()
    link_args = parser.parse_args(["tree", "link", "shop-api", "shop"])
    assert link_args.command == "tree"
    assert link_args.tree_action == "link"
    assert link_args.child == "shop-api" and link_args.parent == "shop"
    unlink_args = parser.parse_args(["tree", "unlink", "shop-api", "shop"])
    assert unlink_args.tree_action == "unlink"
    assert unlink_args.child == "shop-api" and unlink_args.parent == "shop"


def test_session_link_surface_untouched():
    """`flightdeck project link <project> <session-id>` is released and MUST
    keep binding sessions: its parse result is unchanged by this card, and a
    top-level ``link`` command is NOT introduced beside it."""
    from flightdeck.commands import project as project_cmd

    parser = build_parser()
    args = parser.parse_args(["project", "link", "proj", "sess-1"])
    assert args.func is project_cmd.cmd_link

    import io
    import contextlib
    with contextlib.redirect_stderr(io.StringIO()):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["link", "proj", "sess-1"])
    assert exc.value.code == 2  # no top-level 'link' exists — before or after


# --------------------------------------------------------------------------- #
# tree — render
# --------------------------------------------------------------------------- #

def test_tree_with_no_file_says_so_and_creates_nothing(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text=None)
    capsys.readouterr()
    assert run_cli(["tree"], prefix) == 0
    out = capsys.readouterr().out
    assert "no tree file" in out
    assert not tp.exists()


def test_tree_prints_nodes_kinds_resources_and_links(tmp_path, capsys):
    prefix, _ = seed(tmp_path)
    capsys.readouterr()
    assert run_cli(["tree"], prefix) == 0
    out = capsys.readouterr().out
    assert "shop" in out and "umbrella" in out
    assert "checkout" in out and "effort" in out
    assert "staging (one-writer)" in out
    assert "production (operator-only)" in out
    assert "shop-api -> shop" in out


def test_tree_reports_lock_not_active(tmp_path, capsys):
    """Design, Upgrading: ``project tree`` says 'one-writer lock NOT active'
    while the patched Hermes is not wired — never implied."""
    prefix, _ = seed(tmp_path)
    capsys.readouterr()
    assert run_cli(["tree"], prefix) == 0
    out = capsys.readouterr().out
    assert "one-writer lock: NOT active" in out


def test_tree_json_carries_the_same_facts(tmp_path, capsys):
    prefix, _ = seed(tmp_path)
    capsys.readouterr()
    assert run_cli(["--json", "tree"], prefix) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["version"] == 1
    assert [n["name"] for n in doc["nodes"]] == ["shop", "checkout"]
    assert doc["parents"] == {"shop-api": "shop", "shop-app": "shop"}
    assert doc["lock"]["active"] is False


def test_tree_reports_broken_file_and_never_rewrites_it(tmp_path, capsys):
    bad = "version: 1\nnodes: not-a-list\n"
    prefix, tp = seed(tmp_path, tree_text=bad)
    capsys.readouterr()
    assert run_cli(["tree"], prefix) == 1
    err = capsys.readouterr().err
    assert "'nodes' must be a list" in err
    assert tp.read_text(encoding="utf-8") == bad


def test_tree_reports_newer_version_without_touching_it(tmp_path, capsys):
    newer = "version: 2\nnodes: []\n"
    prefix, tp = seed(tmp_path, tree_text=newer)
    capsys.readouterr()
    assert run_cli(["tree"], prefix) == 1
    err = capsys.readouterr().err
    assert "newer" in err
    assert tp.read_text(encoding="utf-8") == newer


# --------------------------------------------------------------------------- #
# tree link — both endpoints validated, cycles refused
# --------------------------------------------------------------------------- #

def test_tree_link_binds_registry_entry_to_node(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
parents: {}
""")
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop-api", "shop"], prefix) == 0
    out = capsys.readouterr().out
    assert "linked" in out
    import yaml
    doc = yaml.safe_load(tp.read_text(encoding="utf-8"))
    assert doc["parents"] == {"shop-api": "shop"}


def test_tree_link_leaves_registry_bytes_untouched(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
""")
    reg = tp.with_name("registry.yaml")
    before = reg.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop-api", "shop"], prefix) == 0
    assert reg.read_bytes() == before


def test_tree_link_writes_backup_of_previous_tree(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
""")
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop-api", "shop"], prefix) == 0
    bak = tp.with_name("tree.yaml.bak")
    assert bak.read_bytes() == original


def test_tree_link_refuses_unknown_child(tmp_path, capsys):
    """Both endpoints validated: CHILD must be a registry entry or a node."""
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "ghost", "shop"], prefix) == 1
    err = capsys.readouterr().err
    assert "ghost" in err and "no such" in err
    assert tp.read_bytes() == original


def test_tree_link_refuses_unknown_parent(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "solo", "nowhere"], prefix) == 1
    err = capsys.readouterr().err
    assert "nowhere" in err and "no such node" in err
    assert tp.read_bytes() == original


def test_tree_link_needs_an_existing_node_so_creates_no_tree_from_nothing(
    tmp_path, capsys
):
    """Opt-in law: with no tree file and no node to point at, a refused link
    creates nothing."""
    prefix, tp = seed(tmp_path, tree_text=None)
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop-api", "shop"], prefix) == 1
    err = capsys.readouterr().err
    assert "no such node" in err
    assert not tp.exists()


def test_tree_link_moves_a_node_under_an_umbrella(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
  - name: checkout
    kind: effort
    uses: [shop-api]
""")
    capsys.readouterr()
    assert run_cli(["tree", "link", "checkout", "shop"], prefix) == 0
    import yaml
    doc = yaml.safe_load(tp.read_text(encoding="utf-8"))
    by_name = {n["name"]: n for n in doc["nodes"]}
    assert by_name["checkout"]["parent"] == "shop"


def test_tree_link_refuses_node_parent_that_is_not_an_umbrella(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: shop
    kind: umbrella
  - name: checkout
    kind: effort
    parent: shop
    uses: []
""")
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop", "checkout"], prefix) == 1
    err = capsys.readouterr().err
    assert "umbrella" in err
    assert tp.read_bytes() == original


def test_tree_link_refuses_self_parent(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "shop", "shop"], prefix) == 1
    err = capsys.readouterr().err
    assert "itself" in err
    assert tp.read_bytes() == original


def test_tree_link_refuses_cycles(tmp_path, capsys):
    """u1 <- u2 <- u3 already nests; making u1 a child of u3 would close a
    cycle. Cycles are refused and nothing is written."""
    prefix, tp = seed(tmp_path, tree_text="""\
version: 1
nodes:
  - name: u1
    kind: umbrella
  - name: u2
    kind: umbrella
    parent: u1
  - name: u3
    kind: umbrella
    parent: u2
""")
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "link", "u1", "u3"], prefix) == 1
    err = capsys.readouterr().err
    assert "cycle" in err
    assert tp.read_bytes() == original
    assert not tp.with_name("tree.yaml.bak").exists()


# --------------------------------------------------------------------------- #
# tree unlink — the inverse, equally validated
# --------------------------------------------------------------------------- #

def test_tree_unlink_removes_a_parents_entry(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "shop-api", "shop"], prefix) == 0
    out = capsys.readouterr().out
    assert "unlinked" in out
    import yaml
    doc = yaml.safe_load(tp.read_text(encoding="utf-8"))
    assert "shop-api" not in doc["parents"]
    assert doc["parents"].get("shop-app") == "shop"


def test_tree_unlink_wrong_parent_refuses(tmp_path, capsys):
    """Both endpoints validated on unlink too: naming the wrong current
    parent is refused, nothing is removed."""
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "shop-api", "checkout"], prefix) == 1
    err = capsys.readouterr().err
    assert "checkout" in err
    assert tp.read_bytes() == original


def test_tree_unlink_not_linked_is_a_noop(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "solo"], prefix) == 0
    out = capsys.readouterr().out
    assert "nothing" in out
    assert tp.read_bytes() == original


def test_tree_unlink_unknown_child_refuses(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    original = tp.read_bytes()
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "ghost"], prefix) == 1
    err = capsys.readouterr().err
    assert "ghost" in err and "no such" in err
    assert tp.read_bytes() == original


def test_tree_unlink_clears_a_node_parent(tmp_path, capsys):
    prefix, tp = seed(tmp_path)
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "checkout"], prefix) == 0
    import yaml
    doc = yaml.safe_load(tp.read_text(encoding="utf-8"))
    by_name = {n["name"]: n for n in doc["nodes"]}
    assert "parent" not in by_name["checkout"]


def test_tree_unlink_refuses_without_a_tree_file(tmp_path, capsys):
    prefix, tp = seed(tmp_path, tree_text=None)
    capsys.readouterr()
    assert run_cli(["tree", "unlink", "shop-api"], prefix) == 1
    err = capsys.readouterr().err
    assert "no tree file" in err
    assert not tp.exists()
