"""NESTED 08 laws: ``hscc project status EFFORT`` — text and JSON from ONE source.

Design ``docs/design/2026-12-24-nested-projects.md``, part 8 (build order) over
part 1's sentence: "Status of an effort: goal, cards per board and state, what
is held and why, decisions, and what waits for the operator. ``--json`` has the
same content. A board that cannot be read is shown as unknown, never as zero."

The card narrows this task to the three roll-ups that exist TODAY —
**lanes** (the effort's boards, cards per state), **holds** (the gate's named
refusals, read through NESTED 07's single reader) and **decisions** (the store
is NESTED 09's, so the seam is a reader that says NOT WIRED rather than
reporting a false zero) — plus the law that the human text and ``--json`` are
two renderings of one dict.

Everything is written under pytest ``tmp_path`` and every board read is
injected: no test touches a real ``~/.flightdeck`` or a live board.
"""

import json
from types import SimpleNamespace

from flightdeck.cli import build_parser, main

REGISTRY_ROWS = """\
projects:
  - name: shop-api
    repo: ~/repos/shop-api
    board: shop-api
  - name: shop-app
    repo: ~/repos/shop-app
    board: shop-app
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


def seed(tmp_path, tree_text=TREE_DOC, registry_rows=REGISTRY_ROWS):
    """Registry + tree under tmp_path; returns the ``--registry`` argv prefix."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(registry_rows, encoding="utf-8")
    if tree_text is not None:
        (tmp_path / "tree.yaml").write_text(tree_text, encoding="utf-8")
    return ["--registry", str(reg)]


def _hold(board, tid, reason, held_s=7200):
    return {"board": board, "id": tid, "title": "wire it", "status": "ready",
            "reason": reason, "held_since": 900, "first_held": 900,
            "held_s": held_s}


CARDS_API = {"ready": 2, "running": 1, "done": 5}
CARDS_APP = {"ready": 1}


def fake_cards(cards_by_board, fail=()):
    """Lane-reader double: board -> status counts, raising for ``fail``."""
    def cards_for(board):
        if board in fail:
            raise RuntimeError("board 'gone' unreadable: locked")
        return dict(cards_by_board.get(board, {}))
    return cards_for


def fake_holds(holds, errors=(), seen=None):
    def holds_for(boards):
        if seen is not None:
            seen.update(boards)
        return {"holds": [h for h in holds if h["board"] in boards],
                "errors": list(errors)}
    return holds_for


# --------------------------------------------------------------------------- #
# Registration and resolution
# --------------------------------------------------------------------------- #

def test_status_is_a_registered_top_level_command():
    """``hscc project status NAME`` parses and dispatches to the effort
    command — the surface the design names in part 1."""
    args = build_parser().parse_args(["status", "checkout"])
    assert getattr(args, "func", None) is not None


def test_unknown_effort_is_refused_naming_it(tmp_path, capsys):
    prefix = seed(tmp_path)
    assert main(prefix + ["status", "nope"]) == 1
    err = capsys.readouterr().err
    assert "nope" in err and "no such effort" in err


def test_a_missing_tree_file_refuses(tmp_path, capsys):
    """No tree = nothing is grouped: the command says so, it never invents an
    empty effort."""
    prefix = seed(tmp_path, tree_text=None)
    assert main(prefix + ["status", "checkout"]) == 1
    assert "no tree file" in capsys.readouterr().err


def test_a_non_effort_node_is_refused_naming_its_kind(tmp_path, capsys):
    """``shop`` is an umbrella, not an effort — answering with an empty
    roll-up would read as "no lanes"."""
    prefix = seed(tmp_path)
    assert main(prefix + ["status", "shop"]) == 1
    assert "umbrella" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Lanes — cards per board and state; unknown is never zero
# --------------------------------------------------------------------------- #

def test_one_lane_row_per_used_entry_with_board_and_state(tmp_path, capsys,
                                                          monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards",
                        fake_cards({"shop-api": CARDS_API,
                                    "shop-app": CARDS_APP}))
    assert main(seed(tmp_path) + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "lanes:" in out
    assert "shop-api" in out and "board=shop-api" in out
    assert "ready=2" in out and "running=1" in out and "done=5" in out


def test_an_effort_says_what_it_is(tmp_path, capsys, monkeypatch):
    """goal / parent / brief / resources — the identity lines of the design's
    effort status, from the tree node itself."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    main(seed(tmp_path) + ["status", "checkout"])
    out = capsys.readouterr().out
    assert "effort: checkout" in out
    assert "parent: shop" in out
    assert "brief:" in out
    assert "staging (one-writer)" in out and "production (operator-only)" in out


def test_a_use_that_is_not_a_registry_entry_is_named_never_dropped(capsys):
    """A ``uses`` name the registry lacks is a defect, answered twice over:
    the tree's own load law refuses it at the CLI, and the collector — which a
    later task may hand a tree of its own — keeps the lane as a NAMED UNKNOWN
    row instead of silently shrinking the effort."""
    from flightdeck.commands import effort_status as es
    from flightdeck.core import tree as tree_core

    t = tree_core.Tree(
        nodes=[tree_core.Node(name="checkout", kind="effort",
                              uses=["shop-api", "shop-ghost"])])
    proj = SimpleNamespace(name="shop-api", board="shop-api")
    doc = es.collect_effort_status(t.node("checkout"), t, [proj],
                                   cards_for=lambda b: {"ready": 1},
                                   holds_for=lambda boards: {},
                                   decisions_for=lambda n, registry=None: None)
    assert [l["entry"] for l in doc["lanes"]] == ["shop-api", "shop-ghost"]
    ghost = doc["lanes"][1]
    assert ghost["cards"] is None
    assert "no such registry entry" in ghost["unknown"]
    assert any("shop-ghost" in e for e in doc["errors"])
    assert "shop-ghost" in "\n".join(es.render_status(doc))


def test_a_lane_entry_without_a_board_says_board_not_set(
        tmp_path, capsys, monkeypatch):
    """A registry row may omit ``board``. Falling back to Hermes' CURRENT
    board would report someone else's cards as this effort's."""
    from flightdeck.commands import effort_status as es
    prefix = seed(
        tmp_path,
        registry_rows=REGISTRY_ROWS.replace("    board: shop-app\n", ""))
    monkeypatch.setattr(es, "read_lane_cards",
                        fake_cards({"shop-api": CARDS_API}))
    assert main(prefix + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "shop-app" in out
    assert "board not set" in out


def test_an_unreadable_lane_is_unknown_never_zero(tmp_path, capsys,
                                                  monkeypatch):
    """Design acceptance: "An effort over two boards, one unreadable: status
    says unknown for it" — the row carries UNKNOWN, not ``ready=0``."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards",
                        fake_cards({"shop-api": CARDS_API},
                                   fail=("shop-app",)))
    assert main(seed(tmp_path) + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "UNKNOWN" in out
    assert "locked" in out                       # the fault is named too


# --------------------------------------------------------------------------- #
# Holds — the gate's named refusals, through NESTED 07's single reader
# --------------------------------------------------------------------------- #

def test_holds_on_the_effort_boards_roll_up(tmp_path, capsys, monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(
        es, "read_holds",
        lambda boards: fake_holds(
            [_hold("shop-api", "t_1", "resource 'staging' is writer-locked")],
        )(boards))
    assert main(seed(tmp_path) + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "shop-api/t_1" in out
    assert "writer-locked" in out


def test_the_roll_up_asks_only_about_the_effort_boards(tmp_path, monkeypatch):
    """An effort's status is NOT the whole-host listing: the hold reader is
    handed exactly the effort's own boards."""
    from flightdeck.commands import effort_status as es
    seen = set()
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(es, "read_holds", fake_holds([], seen=seen))
    main(seed(tmp_path) + ["status", "checkout"])
    assert seen == {"shop-api", "shop-app"}


def test_a_hold_on_a_foreign_board_does_not_appear(tmp_path, capsys,
                                                   monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(
        es, "read_holds",
        lambda boards: fake_holds(
            [_hold("shop-api", "t_ours", "ours"),
             _hold("other-board", "t_theirs", "theirs")])(boards))
    main(seed(tmp_path) + ["status", "checkout"])
    out = capsys.readouterr().out
    assert "shop-api/t_ours" in out
    assert "theirs" not in out


def test_hold_lines_use_the_shared_reader_shape(tmp_path, capsys, monkeypatch):
    """NESTED 07's ``render_holds`` is the one line shape every hold surface
    prints — the effort status does not invent its own."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(
        es, "read_holds",
        lambda boards: fake_holds(
            [_hold("shop-api", "t_1", "resource 'staging' is held by the "
                                     "operator: mine")],
            errors=["board enumeration failed: no such file"])(boards))
    main(seed(tmp_path) + ["status", "checkout"])
    out = capsys.readouterr().out
    assert any(line.lstrip().startswith("shop-api/t_1 — ")
               for line in out.splitlines())
    assert "held 2h" in out
    assert "UNKNOWN" in out and "enumeration failed" in out


def test_a_hold_reader_that_raises_is_unknown_never_empty(tmp_path, capsys,
                                                          monkeypatch):
    from flightdeck.commands import effort_status as es
    def boom(boards):
        raise RuntimeError("kanban lib unreachable")
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(es, "read_holds", boom)
    assert main(seed(tmp_path) + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "holds: UNKNOWN" in out
    assert "kanban lib unreachable" in out


# --------------------------------------------------------------------------- #
# Decisions — a reader that says NOT WIRED rather than a false zero
# --------------------------------------------------------------------------- #

def test_injected_decisions_render_in_order(tmp_path, capsys, monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    monkeypatch.setattr(es, "read_decisions",
                        lambda name, registry: ["2026-12-24: ship the rewrite",
                                                "2026-12-26: freeze the schema"])
    main(seed(tmp_path) + ["status", "checkout"])
    out = capsys.readouterr().out
    i, j = out.index("ship the rewrite"), out.index("freeze the schema")
    assert i < j


def test_wired_decisions_reader_answers_none_recorded_never_absent(
        tmp_path, capsys, monkeypatch):
    """NESTED 09 wired the store: with no file yet the status says
    'none recorded' — a checked nothing. 'not wired' was the pre-store
    answer and belongs to a store that no longer has to be promised."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    main(seed(tmp_path) + ["status", "checkout"])
    out = capsys.readouterr().out
    assert "decisions: none recorded" in out


# --------------------------------------------------------------------------- #
# ONE source: text and --json are two renderings of the same dict
# --------------------------------------------------------------------------- #

def test_json_and_text_carry_the_same_facts(tmp_path, capsys, monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards",
                        fake_cards({"shop-api": CARDS_API,
                                    "shop-app": CARDS_APP}))
    monkeypatch.setattr(
        es, "read_holds",
        lambda boards: fake_holds(
            [_hold("shop-api", "t_1", "resource 'staging' is writer-locked")],
        )(boards))
    monkeypatch.setattr(es, "read_decisions",
                        lambda name, registry: ["2026-12-24: ship the rewrite"])
    prefix = seed(tmp_path)

    main(prefix + ["status", "checkout"])
    text = capsys.readouterr().out
    main(prefix + ["--json", "status", "checkout"])
    doc = json.loads(capsys.readouterr().out)

    assert doc["effort"] == "checkout" and doc["kind"] == "effort"
    assert doc["parent"] == "shop"
    assert [lane["entry"] for lane in doc["lanes"]] == ["shop-api", "shop-app"]
    assert doc["lanes"][0]["cards"] == CARDS_API
    assert doc["holds"][0]["id"] == "t_1"
    assert doc["decisions"] == ["2026-12-24: ship the rewrite"]

    # the identity of every fact, in both renderings
    assert len(text.splitlines()) >= len(doc["lanes"])
    for lane in doc["lanes"]:
        assert lane["entry"] in text
        for status, n in lane["cards"].items():
            assert f"{status}={n}" in text
    assert "resource 'staging' is writer-locked" in text
    assert "ship the rewrite" in text


def test_an_unreadable_lane_is_unknown_in_both_renderings(tmp_path, capsys,
                                                          monkeypatch):
    """The JSON must not be the optimistic one: an unreadable lane is
    ``cards: null`` + a named error, matching the text's UNKNOWN."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards",
                        fake_cards({"shop-api": CARDS_API},
                                   fail=("shop-app",)))
    prefix = seed(tmp_path)
    main(prefix + ["--json", "status", "checkout"])
    doc = json.loads(capsys.readouterr().out)
    lane = [l for l in doc["lanes"] if l["entry"] == "shop-app"][0]
    assert lane["cards"] is None
    assert lane["unknown"] and "locked" in lane["unknown"]
    assert any("shop-app" in e for e in doc["errors"])


def test_the_registry_file_stays_byte_identical(tmp_path, monkeypatch):
    """Release law of the whole nested lane: a read command never opens the
    registry for write."""
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", fake_cards({}))
    prefix = seed(tmp_path)
    reg = tmp_path / "registry.yaml"
    before = reg.read_bytes()
    main(prefix + ["status", "checkout"])
    assert reg.read_bytes() == before
