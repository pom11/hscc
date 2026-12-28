"""NESTED 10 laws: the brief comment on cards entering an effort.

Design ``docs/design/2026-12-24-nested-projects.md``, part 4: "When a card
enters an effort, hscc adds ONE comment with the brief path, a digest of the
brief and the effort's decisions. If the brief changes before the card
starts, the comment is refreshed. Running cards are not touched." — and the
card's harder law: ONE comment per card, idempotent, NEVER duplicated on
re-run.

The refresh clause met a measured backend: ``hermes_cli.kanban_db`` exposes
``add_comment`` (l.1617) and ``list_comments`` (l.1646) and NO UPDATE/DELETE
on ``task_comments`` — a comment cannot be replaced, so "ONE comment, never
duplicated" is the law that yields, and the refresh clause becomes a
``stale`` VERDICT, never a second post. The comment's own header carries the
content sha (``hscc:brief <sha>``) that makes a re-run decidable.

The Playbook line follows the PLAYBOOK 03 wording agreement: when a playbook
path is supplied it is printed verbatim as the single line
``Playbook: <path>`` — the resolver lives in another lane
(``hscc-roles/playbook_status.py``, PR 1134, unmerged at this base), so
nothing here derives a path of its own.

Everything is written under pytest ``tmp_path``: no test touches a real
``~/.flightdeck`` or a live board.
"""

import json

import pytest

from flightdeck.cli import main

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
  - name: checkout
    kind: effort
    parent: shop
    uses: [shop-api, shop-app]
    brief: {brief}
parents:
  shop-api: shop
  shop-app: shop
"""

BRIEF_TEXT = """\
# Ship checkout by Friday

Backend owns the payment rows.
App owns the form.
No deploys to LIVE without the operator.
"""


TREE_TWO = """\
version: 1
nodes:
  - name: shop
    kind: umbrella
  - name: checkout
    kind: effort
    parent: shop
    uses: [shop-api, shop-app]
    brief: {brief}
  - name: returns
    kind: effort
    parent: shop
    uses: {returns_uses}
    brief: ~/r.md
parents:
  shop-api: shop
  shop-app: shop
"""


def seed(tmp_path, *, tree_text=None, brief_text=BRIEF_TEXT):
    """Registry + tree + brief file under tmp_path; returns the argv prefix."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    if brief_text is not None:
        brief = tmp_path / "checkout.md"
        brief.write_text(brief_text, encoding="utf-8")
    else:
        brief = tmp_path / "missing-brief.md"
    (tmp_path / "tree.yaml").write_text(
        tree_text if tree_text is not None
        else TREE_DOC.format(brief=brief), encoding="utf-8")
    return ["--registry", str(reg)]


def card(cid, body="", *, status="ready", board="shop-api", started_at=None):
    return {"id": cid, "title": cid, "body": body, "status": status,
            "board": board, "started_at": started_at}


# --------------------------------------------------------------------------- #
# The comment body — pure construction
# --------------------------------------------------------------------------- #

def test_body_opens_with_the_sha_marker_line():
    from flightdeck.core import brief

    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["Ship checkout by Friday"],
                              decisions=[])
    head = body.splitlines()[0]
    assert head.startswith("hscc:brief ")
    sha = head.split(" ")[1]
    assert sha and sha == sha[:12] and all(c in "0123456789abcdef" for c in sha)


def test_body_names_the_brief_path_and_carries_the_digest_verbatim():
    from flightdeck.core import brief

    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["line one", "line two"],
                              decisions=[])
    assert "Brief: ~/b.md" in body.splitlines()
    assert "line one" in body and "line two" in body


def test_decisions_render_under_a_header_and_empty_is_said_as_none():
    from flightdeck.core import brief

    body = brief.comment_body(
        effort="checkout", brief="~/b.md", digest=["g"],
        decisions=["2026-12-24T09:00:00+02:00 — gate on claim"])
    lines = body.splitlines()
    assert "Decisions:" in lines
    assert "- 2026-12-24T09:00:00+02:00 — gate on claim" in lines

    empty = brief.comment_body(effort="checkout", brief="~/b.md",
                               digest=["g"], decisions=[])
    assert "Decisions: none recorded" in empty.splitlines()


def test_an_unknown_decision_line_is_carried_verbatim_not_dropped():
    from flightdeck.core import brief

    body = brief.comment_body(
        effort="checkout", brief="~/b.md", digest=["g"],
        decisions=["UNKNOWN — decisions file unreadable: PermissionError"])
    assert "UNKNOWN — decisions file unreadable: PermissionError" in body


def test_playbook_line_prints_the_supplied_path_verbatim_and_only_when_given():
    from flightdeck.core import brief

    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["g"], decisions=[],
                              playbook="~/.hermes/profiles/orch/playbook.md")
    playbooks = [l for l in body.splitlines() if "Playbook" in l]
    # the SINGLE line of the agreement — exact prefix, exact path, nothing else
    assert playbooks == ["Playbook: ~/.hermes/profiles/orch/playbook.md"]

    without = brief.comment_body(effort="checkout", brief="~/b.md",
                                 digest=["g"], decisions=[])
    assert not any("Playbook" in l for l in without.splitlines())


def test_the_marker_sha_covers_the_content_and_moves_when_it_moves():
    from flightdeck.core import brief

    def sha(**over):
        args = dict(effort="checkout", brief="~/b.md", digest=["g"],
                    decisions=[])
        args.update(over)
        return brief.card_sha(brief.comment_body(**args))

    base = sha()
    assert sha() == base                                  # stable, re-run safe
    assert sha(decisions=["d1"]) != base                  # a new decision
    assert sha(digest=["changed"]) != base                # a rewritten brief
    assert sha(brief="~/moved.md") != base                # a moved brief
    assert sha(playbook="p") != base                      # a new playbook line


def test_card_sha_recognizes_only_a_brief_comment():
    from flightdeck.core import brief

    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["g"], decisions=[])
    assert brief.card_sha(body) == body.splitlines()[0].split(" ")[1]
    assert brief.card_sha("WIP: something a worker left") is None
    assert brief.card_sha("hscc:brief notahex!!") is None


# --------------------------------------------------------------------------- #
# digest_brief — the brief's own words, clipped and honest
# --------------------------------------------------------------------------- #

def test_digest_takes_leading_lines_strips_markup_and_clips(tmp_path):
    from flightdeck.core import brief

    p = tmp_path / "long.md"
    p.write_text("# Title\n\n\nsecond line\n" + ("x" * 200) + "\nfifth\nsixth\nseventh\n",
                 encoding="utf-8")
    lines = brief.digest_brief(str(p))
    assert lines[0] == "Title"                       # heading markup stripped
    assert lines[1] == "second line"
    assert len(lines) == 6                           # capped at six
    assert lines[2].startswith("xxx") and lines[2].endswith("…")
    assert len(lines[2]) == 101                      # 100 chars + the ellipsis


def test_digest_of_an_unreadable_brief_names_the_fault_and_raises(tmp_path):
    from flightdeck.core import brief

    with pytest.raises(brief.BriefError) as ei:
        brief.digest_brief(str(tmp_path / "nope.md"))
    assert "nope.md" in str(ei.value)


# --------------------------------------------------------------------------- #
# ensure_card_brief — the ONE-comment law
# --------------------------------------------------------------------------- #

def make_env(cards_comments):
    """comments/add fakes over a shared {card_id: [comment bodies]} store."""
    added = []

    def comments_for(card_id):
        return [{"body": b} for b in cards_comments.get(card_id, [])]

    def add_comment(card_id, body):
        added.append((card_id, body))
        cards_comments.setdefault(card_id, []).append(body)

    return comments_for, add_comment, added


def test_no_brief_comment_yet_posts_exactly_one_with_the_hscc_author():
    from flightdeck.core import brief

    comments_for, add_comment, added = make_env({})
    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["g"], decisions=[])
    c = card("t_1")
    verdict, note = brief.ensure_card_brief(c, body, comments_for=comments_for,
                                            add_comment=add_comment)
    assert verdict == "posted" and not note
    assert len(added) == 1 and added[0][0] == "t_1"


def test_a_rerun_with_the_same_content_adds_nothing():
    from flightdeck.core import brief

    store = {}
    comments_for, add_comment, added = make_env(store)
    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["g"], decisions=[])
    c = card("t_1")
    brief.ensure_card_brief(c, body, comments_for=comments_for,
                            add_comment=add_comment)
    verdict, _ = brief.ensure_card_brief(c, body, comments_for=comments_for,
                                         add_comment=add_comment)
    assert verdict == "unchanged"
    assert len(added) == 1                      # the FIRST post stands alone


def test_changed_content_is_reported_stale_and_never_double_posts():
    """The refresh clause on a backend that cannot edit: say so, add nothing.

    kanban_db has no UPDATE/DELETE for task_comments — posting a second
    comment to "refresh" is exactly the duplicate the card forbids.
    """
    from flightdeck.core import brief

    store = {}
    comments_for, add_comment, added = make_env(store)
    c = card("t_1")
    brief.ensure_card_brief(
        c, brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["old"], decisions=[]),
        comments_for=comments_for, add_comment=add_comment)
    verdict, note = brief.ensure_card_brief(
        c, brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["new"], decisions=[]),
        comments_for=comments_for, add_comment=add_comment)
    assert verdict == "stale"
    assert "kanban_db" in note                   # names the missing surface
    assert len(added) == 1                       # never a second post


def test_a_foreign_brief_comment_left_by_anyone_still_blocks_a_second_post():
    """Marker-matching is not author-matching: a stale brief comment is
    recognized even when a human pasted it — the ONE-comment law holds."""
    from flightdeck.core import brief

    body = brief.comment_body(effort="checkout", brief="~/b.md",
                              digest=["g"], decisions=[])
    comments_for, add_comment, added = make_env({"t_1": [body]})
    verdict, _ = brief.ensure_card_brief(
        card("t_1"), body, comments_for=comments_for, add_comment=add_comment)
    assert verdict == "unchanged"
    assert not added


# --------------------------------------------------------------------------- #
# list_card_comments — the board-DB read, kanban.py's shape
# --------------------------------------------------------------------------- #

class _FakeConn:
    def close(self):
        pass


def test_list_card_comments_reads_the_owning_board_through_kdb(monkeypatch):
    from types import SimpleNamespace

    from flightdeck.core import kanban

    class FakeKdb:
        def connect(self, *, board=None, db_path=None):
            assert board == "shop-api"
            return _FakeConn()

        def list_comments(self, conn, task_id):
            assert task_id == "t_1"
            # hermes' Comment rows are objects, not dicts — the fake is
            # the same shape the real kanban_db hands back.
            return [SimpleNamespace(id=7, task_id="t_1", author="hscc",
                                    body="b", created_at=1)]

    monkeypatch.setattr(kanban, "find_card",
                        lambda cid, **kw: {"id": cid, "board": "shop-api"})
    out = kanban.list_card_comments("t_1", _kdb=FakeKdb())
    assert out == [{"id": 7, "author": "hscc", "body": "b", "created_at": 1}]


def test_list_card_comments_raises_for_a_missing_card(monkeypatch):
    from flightdeck.core import kanban

    monkeypatch.setattr(kanban, "find_card", lambda cid, **kw: None)
    with pytest.raises(KeyError):
        kanban.list_card_comments("t_gone", _kdb=object())


# --------------------------------------------------------------------------- #
# The command — hscc project brief EFFORT
# --------------------------------------------------------------------------- #

@pytest.fixture()
def fake_boards(monkeypatch):
    """Board I/O for the command, over an in-memory comment store."""
    from flightdeck.commands import brief as cmd
    from flightdeck.core import kanban

    store = {"cards": {}, "comments": {}}

    def read_cards(board):
        return store["cards"].get(board, [])

    def read_comments(card_id):
        return [{"body": b} for b in store["comments"].get(card_id, [])]

    def add_comment(card_id, body):
        store["comments"].setdefault(card_id, []).append(body)

    monkeypatch.setattr(cmd, "read_cards", read_cards)
    monkeypatch.setattr(cmd, "read_card_comments", read_comments)
    monkeypatch.setattr(cmd, "add_comment", add_comment)
    monkeypatch.setattr(kanban, "add_card_comment",
                        lambda *a, **k: pytest.fail(
                            "real kanban.add_card_comment was reached"))
    return store


def run_brief(tmp_path, capsys, argv_extra=()):
    rc = main(seed(tmp_path) + ["brief", "checkout"] + list(argv_extra))
    return rc, capsys.readouterr().out


def test_refuses_without_a_tree_file(tmp_path, capsys):
    (tmp_path / "registry.yaml").write_text(REGISTRY_ROWS, encoding="utf-8")
    assert main(["--registry", str(tmp_path / "registry.yaml"),
                 "brief", "checkout"]) == 1
    assert "no tree file" in capsys.readouterr().err


def test_refuses_an_unknown_name_and_a_non_effort(tmp_path, capsys):
    rc = main(seed(tmp_path) + ["brief", "nope"])
    assert rc == 1 and "no such effort" in capsys.readouterr().err
    rc = main(seed(tmp_path) + ["brief", "shop"])
    assert rc == 1 and "not 'effort'" in capsys.readouterr().err


def test_a_card_declaring_the_effort_gets_its_brief(tmp_path, capsys,
                                                    fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 0
    posted = fake_boards["comments"]["t_1"]
    assert len(posted) == 1
    assert f"Brief: {tmp_path / 'checkout.md'}" in posted[0]
    assert "Ship checkout by Friday" in posted[0]
    assert "shop-api/t_1  posted" in out


def test_the_efforts_decisions_riders_along_from_the_store(tmp_path, capsys,
                                                           fake_boards):
    from flightdeck.core import decisions
    decisions.append_decision("checkout", "gate on claim",
                              registry_path=str(tmp_path / "registry.yaml"))
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc, _ = run_brief(tmp_path, capsys)
    assert rc == 0
    assert "gate on claim" in fake_boards["comments"]["t_1"][0]
    assert "decisions: none" not in fake_boards["comments"]["t_1"][0]


def test_no_effort_line_on_a_single_effort_board_still_briefs(tmp_path,
                                                              capsys,
                                                              fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "just a body")]
    rc, _ = run_brief(tmp_path, capsys)
    assert rc == 0
    assert len(fake_boards["comments"]["t_1"]) == 1


def test_a_second_effort_on_the_board_silences_the_implicit_read(tmp_path,
                                                                 capsys,
                                                                 fake_boards):
    tree = TREE_TWO.format(brief=tmp_path / "checkout.md",
                           returns_uses="[shop-api]")
    fake_boards["cards"]["shop-api"] = [card("t_1", "just a body")]
    rc = main(seed(tmp_path, tree_text=tree) + ["brief", "checkout"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "t_1" not in fake_boards["comments"]
    assert "2 efforts" in out                       # the named reason


def test_declaring_the_other_effort_and_declaring_nothing_are_different(tmp_path,
                                                                        capsys,
                                                                        fake_boards):
    tree = TREE_TWO.format(brief=tmp_path / "checkout.md",
                           returns_uses="[shop-api, shop-app]")
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: returns\n")]
    rc = main(seed(tmp_path, tree_text=tree) + ["brief", "checkout"])
    assert rc == 0
    assert "t_1" not in fake_boards["comments"]     # another effort's card


def test_started_cards_are_never_touched(tmp_path, capsys, fake_boards):
    fake_boards["cards"]["shop-api"] = [
        card("t_run", "Effort: checkout\n", status="running",
             started_at=1766000000),
        card("t_done", "Effort: checkout\n", status="done"),
    ]
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 0
    assert not fake_boards["comments"]
    assert "already started" in out


def test_a_malformed_declaration_line_is_skipped_naming_the_line(tmp_path,
                                                                 capsys,
                                                                 fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_bad", "Effort:\n")]
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 0
    assert not fake_boards["comments"]
    assert "malformed" in out.lower()


def test_an_unreadable_board_is_an_error_row_and_rc_1_but_others_still_run(
        tmp_path, capsys, fake_boards):
    from flightdeck.commands import brief as cmd
    fake_boards["cards"]["shop-app"] = [card("t_2", "Effort: checkout\n",
                                             board="shop-app")]

    prev = cmd.read_cards                    # the fixture's reader

    def boom(board):
        if board == "shop-api":
            raise RuntimeError("database is locked")
        return prev(board)

    cmd.read_cards = boom                    # fixture already patched it
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 1
    assert "shop-api" in out and "database is locked" in out
    assert len(fake_boards["comments"]["t_2"]) == 1


def test_a_missing_brief_refuses_the_whole_effort_with_rc_1(tmp_path, capsys,
                                                            fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc = main(seed(tmp_path, brief_text=None) + ["brief", "checkout"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "missing-brief.md" in err              # the fault is NAMED
    assert not fake_boards["comments"]            # and nothing was written


def test_rerunning_the_command_posts_nothing_new(tmp_path, capsys,
                                                 fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 0 and len(fake_boards["comments"]["t_1"]) == 1
    rc, out = run_brief(tmp_path, capsys)
    assert rc == 0
    assert len(fake_boards["comments"]["t_1"]) == 1
    assert "shop-api/t_1  unchanged" in out


def test_json_prints_the_same_rows_the_text_surface_shows(tmp_path, capsys,
                                                          fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc = main(["--json"] + seed(tmp_path) + ["brief", "checkout"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert doc["effort"] == "checkout"
    assert {"board": "shop-api", "card": "t_1", "verdict": "posted"} in doc["rows"]
    assert doc["errors"] == []


def test_the_registry_and_tree_files_stay_byte_identical(tmp_path, capsys,
                                                         fake_boards):
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    prefix = seed(tmp_path)                       # files exist from here on
    reg = (tmp_path / "registry.yaml").read_bytes()
    tree = (tmp_path / "tree.yaml").read_bytes()
    assert main(prefix + ["brief", "checkout"]) == 0
    capsys.readouterr()
    assert (tmp_path / "registry.yaml").read_bytes() == reg
    assert (tmp_path / "tree.yaml").read_bytes() == tree


# --------------------------------------------------------------------------- #
# NESTED 11b point 6 — the Playbook line from the ONE resolver, and the
# returnable sweep the daemon tick calls.
# --------------------------------------------------------------------------- #

def test_playbook_line_from_the_one_resolver(tmp_path, capsys, fake_boards,
                                             monkeypatch):
    """PLAYBOOK 03 (PR 1134) is on main: the comment's Playbook line is
    playbook_status.playbook_path's answer, reached through the SHARED
    resolve_orchestrator. No second derivation may exist."""
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "hscc-roles"))
    import playbook_status
    from flightdeck.commands import brief as cmd
    monkeypatch.setattr(cmd, "_playbook_answer",
                        lambda name, reg: playbook_status.playbook_path(
                            "orch-checkout"))
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc, _ = run_brief(tmp_path, capsys)
    assert rc == 0
    lines = fake_boards["comments"]["t_1"][0].splitlines()
    playbook = [ln for ln in lines if ln.startswith("Playbook: ")]
    assert playbook and "orch-checkout" in playbook[0]
    assert playbook[0].endswith("PLAYBOOK.md")


def test_a_playbook_fault_answers_none_never_raises(tmp_path, monkeypatch):
    """The resolver's own contract: ANY fault — unknown orchestrator, no
    playbook lane on this host — answers None. A None line, never a
    blocked brief."""
    import sys
    import types
    from flightdeck.commands import brief as cmd

    boom = types.ModuleType("playbook_status")

    def pb(profile):
        raise RuntimeError("playbook lane gone")

    boom.playbook_path = pb
    monkeypatch.setitem(sys.modules, "playbook_status", boom)
    # the seeded registry gives shop-api a real identity; only the
    # playbook_path call faults — and _playbook_answer swallows it.
    seed(tmp_path)
    assert cmd._playbook_answer("shop-api",
                                str(tmp_path / "registry.yaml")) is None


def test_no_playbook_line_when_the_resolver_answers_none(tmp_path, capsys,
                                                         fake_boards,
                                                         monkeypatch):
    from flightdeck.commands import brief as cmd
    monkeypatch.setattr(cmd, "_playbook_answer", lambda name, reg: None)
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    rc, _ = run_brief(tmp_path, capsys)
    assert rc == 0
    assert "Playbook" not in fake_boards["comments"]["t_1"][0]


def test_sweep_effort_returns_what_the_command_prints(tmp_path, capsys,
                                                      fake_boards):
    from flightdeck.commands import brief as cmd
    seed(tmp_path)
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    doc = cmd.sweep_effort("checkout",
                           registry_path=str(tmp_path / "registry.yaml"))
    assert capsys.readouterr().out == ""       # the walk PRINTS nothing
    assert doc["effort"] == "checkout"
    assert doc["errors"] == []
    assert [r["verdict"] for r in doc["rows"]] == ["posted"]


def test_sweep_boards_filter_touches_only_listed_boards(tmp_path,
                                                        fake_boards):
    from flightdeck.commands import brief as cmd
    seed(tmp_path)
    fake_boards["cards"]["shop-api"] = [card("t_1", "Effort: checkout\n")]
    fake_boards["cards"]["shop-app"] = [card("t_2", "Effort: checkout\n")]
    doc = cmd.sweep_effort("checkout",
                           registry_path=str(tmp_path / "registry.yaml"),
                           boards={"shop-api"})
    assert {r["board"] for r in doc["rows"]} == {"shop-api"}
