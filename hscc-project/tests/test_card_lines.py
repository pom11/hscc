"""Failing-first suite for ``flightdeck.core.card_lines`` (NESTED 03, t_a19026eb).

Design: ``docs/design/2026-12-24-nested-projects.md`` — "Card lines":

    Orchestrators create cards with the native tools, so the facts live in the
    card body, one per line, at the start of a line::

        Effort: checkout
        Uses: staging (write)
        Waits for: shop-api/t_1234abcd

    ``Effort:`` may be left out when the board belongs to exactly one effort.
    An unknown effort, resource or card is a lint error and holds the card
    with that reason. It is never ignored.

The law this suite pins, in order:

1. PARSE: a line counts only at the START of a line (no indent), with the
   exact label and ``": "``. ``Effort:`` appears at most once; ``Uses:`` and
   ``Waits for:`` repeat, one per line, in body order.
2. MALFORMED is REJECTED, naming the offending line: a bare/empty value, a
   second ``Effort:`` line, a ``Uses:`` without ``(write)``/``(read)``, an
   unknown mode, a ``Waits for:`` without ``<board>/<task>``.
3. LINT (against the tree + a wait resolver): unknown effort, unknown
   resource, missing/archived wait target — every reason NAMES the offending
   line. Parse errors surface as lint reasons too, so a gate that only calls
   :func:`lint_card_lines` can never mistake a malformed card for a clean
   one (design fail direction: a declared card whose parse raises is HELD,
   not started).
4. CYCLES: :func:`wait_cycles` reports wait cycles across cards (design part
   3: "Wait cycles are reported by lint and by status").
5. The gate's fail-direction pair: a card WITHOUT declaration lines is
   "ordinary" (no reasons, nothing declared) whether or not a tree exists.
"""

from __future__ import annotations

import pytest

from flightdeck.core import card_lines
from flightdeck.core.tree import Tree, Node, Resource


# --------------------------------------------------------------------------- #
# Fixture tree (the design's own example, extended with a resource per level)
# --------------------------------------------------------------------------- #

def _tree() -> Tree:
    return Tree(
        nodes=[
            Node(name="shop", kind="umbrella", resources=[
                Resource(name="shop-net", mode="one-writer")]),
            Node(name="checkout", kind="effort", parent="shop",
                 uses=["shop-api", "shop-app"], resources=[
                Resource(name="staging", mode="one-writer"),
                Resource(name="production", mode="operator-only")]),
            Node(name="shop-api", kind="repo"),
        ],
        parents={"shop-api": "shop"},
    )


def _resolve(status):
    """A wait-target resolver: card_status(ref) -> str | None (None = missing)."""
    return lambda ref: status


# --------------------------------------------------------------------------- #
# 1. Parse — the design's shape
# --------------------------------------------------------------------------- #

def test_parses_the_designs_three_lines():
    body = (
        "Do the thing.\n"
        "\n"
        "Effort: checkout\n"
        "Uses: staging (write)\n"
        "Waits for: shop-api/t_1234abcd\n"
        "\n"
        "More prose.\n"
    )
    d = card_lines.parse_card_lines(body)
    assert d.effort == "checkout"
    assert d.effort_line == 3
    assert [(u.resource, u.mode, u.line) for u in d.uses] == [
        ("staging", "write", 4)]
    assert [(w.board, w.task, w.line) for w in d.waits] == [
        ("shop-api", "t_1234abcd", 5)]


def test_declared_with_no_lines_is_falsy_not_none():
    d = card_lines.parse_card_lines("just a normal card body\n")
    assert d.effort is None
    assert d.uses == []
    assert d.waits == []
    assert card_lines.declares(d) is False


def test_uses_read_mode_is_accepted():
    d = card_lines.parse_card_lines("Uses: staging (read)\n")
    assert [(u.resource, u.mode) for u in d.uses] == [("staging", "read")]


def test_uses_repeat_one_per_line_in_order():
    d = card_lines.parse_card_lines(
        "Uses: staging (read)\n"
        "Uses: production (write)\n"
    )
    assert [(u.resource, u.mode, u.line) for u in d.uses] == [
        ("staging", "read", 1), ("production", "write", 2)]


def test_multiple_waits_repeat_in_order():
    d = card_lines.parse_card_lines(
        "Waits for: shop-api/t_1234abcd\n"
        "Waits for: shop-app/t_9f8e7d6c\n"
    )
    assert [w.task for w in d.waits] == ["t_1234abcd", "t_9f8e7d6c"]


def test_start_of_line_only_indent_does_not_count():
    d = card_lines.parse_card_lines(
        "notes:\n"
        "  Effort: checkout\n"
        "    Uses: staging (write)\n"
    )
    assert d.effort is None
    assert d.uses == []


def test_mid_line_mention_does_not_count():
    d = card_lines.parse_card_lines(
        "Set Effort: checkout before running the gate.\n"
    )
    assert d.effort is None


def test_crlf_and_no_trailing_newline():
    d = card_lines.parse_card_lines(
        "Effort: checkout\r\nUses: staging (read)\r\nWaits for: b/t_1")
    assert d.effort == "checkout"
    assert len(d.uses) == 1
    assert d.waits[0].task == "t_1"


def test_uses_task_style_with_inner_underscores():
    d = card_lines.parse_card_lines("Waits for: board_two/t_1234abcd")
    assert (d.waits[0].board, d.waits[0].task) == ("board_two", "t_1234abcd")


def test_trailing_space_is_tolerated():
    d = card_lines.parse_card_lines("Effort: checkout   \n")
    assert d.effort == "checkout"


# --------------------------------------------------------------------------- #
# 2. Malformed lines are rejected and NAMED
# --------------------------------------------------------------------------- #

def test_missing_mode_is_rejected_naming_the_line():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines(
            "intro line\n"
            "Uses: staging\n"
        )
    err = ei.value
    assert err.line == 2
    assert "Uses: staging" in err.text
    assert "Uses: staging" in str(err)


def test_unknown_mode_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines("Uses: staging (writeish)")
    assert ei.value.line == 1
    assert "(write)" in str(ei.value) and "(read)" in str(ei.value)


def test_mode_with_space_inside_parens_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Uses: staging ( write )")


def test_empty_effort_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines("Effort:   ")
    assert ei.value.line == 1


def test_empty_uses_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines("Uses:")
    assert ei.value.line == 1


def test_empty_waits_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines("Waits for:")
    assert ei.value.line == 1


def test_second_effort_line_is_rejected_naming_it():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines(
            "Effort: checkout\n"
            "Uses: staging (read)\n"
            "Effort: shipping\n"
        )
    assert ei.value.line == 3
    assert "Effort: shipping" in ei.value.text


def test_waits_missing_slash_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Waits for: t_1234abcd")


def test_waits_missing_task_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Waits for: shop-api/")


def test_waits_missing_board_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Waits for: /t_1234abcd")


def test_waits_extra_slash_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Waits for: a/b/t_1234abcd")


def test_waits_whitespace_in_task_is_rejected():
    with pytest.raises(card_lines.MalformedCardLineError):
        card_lines.parse_card_lines("Waits for: shop-api/t_1 t_2")


def test_lowercase_labels_are_not_declaration_lines():
    # The grammar is exact. A lowercase "uses:" is body prose — never parsed,
    # never an error (cards are hand-written prose first).
    d = card_lines.parse_card_lines(
        "effort: checkout\n"
        "uses: staging\n"
        "waits for: shop-api/t_1234abcd\n"
    )
    assert d.effort is None and d.uses == [] and d.waits == []


def test_first_malformed_line_wins():
    with pytest.raises(card_lines.MalformedCardLineError) as ei:
        card_lines.parse_card_lines(
            "Uses: staging (write)\n"
            "Uses: nope\n"
            "Uses: also-nope\n"
        )
    assert ei.value.line == 2


# --------------------------------------------------------------------------- #
# 3. Lint — unknown effort / resource / card hold, each naming the line
# --------------------------------------------------------------------------- #

def test_lint_clean_design_card():
    d = card_lines.parse_card_lines(
        "Effort: checkout\n"
        "Uses: staging (write)\n"
        "Waits for: shop-api/t_1234abcd\n"
    )
    # NESTED 06 tightened this pin: a wait is satisfied by "done" only —
    # a target merely "ready" means the card is NOT yet done waiting.
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_resolve("done"))
    assert reasons == []


def test_lint_unknown_effort_names_the_line():
    d = card_lines.parse_card_lines("Effort: bogus\n")
    reasons = card_lines.lint_card_lines(d, tree=_tree())
    assert len(reasons) == 1
    assert "unknown effort 'bogus'" in reasons[0]
    assert "line 1" in reasons[0]
    assert "Effort: bogus" in reasons[0]


def test_lint_effort_must_name_an_effort_node():
    # A repo or umbrella is a known name but not an effort.
    d = card_lines.parse_card_lines("Effort: shop\n")
    reasons = card_lines.lint_card_lines(d, tree=_tree())
    assert len(reasons) == 1
    assert "not an effort" in reasons[0]


def test_lint_unknown_resource_names_the_line():
    d = card_lines.parse_card_lines(
        "Effort: checkout\n"
        "Uses: devbox (write)\n"
    )
    reasons = card_lines.lint_card_lines(d, tree=_tree())
    assert len(reasons) == 1
    assert "unknown resource 'devbox'" in reasons[0]
    assert "line 2" in reasons[0]
    assert "Uses: devbox (write)" in reasons[0]


def test_lint_uses_inherited_resource_is_clean():
    d = card_lines.parse_card_lines(
        "Effort: checkout\n"
        "Uses: shop-net (read)\n"
    )
    assert card_lines.lint_card_lines(d, tree=_tree()) == []


def test_lint_without_effort_line_uses_default_effort():
    # "Effort: may be left out when the board belongs to exactly one effort"
    # — the caller computes that one and passes it in.
    d = card_lines.parse_card_lines("Uses: staging (write)\n")
    assert card_lines.lint_card_lines(
        d, tree=_tree(), default_effort="checkout") == []
    d2 = card_lines.parse_card_lines("Uses: devbox (write)\n")
    reasons = card_lines.lint_card_lines(
        d2, tree=_tree(), default_effort="checkout")
    assert len(reasons) == 1 and "unknown resource" in reasons[0]


def test_lint_wait_archived_holds_naming_the_reason():
    d = card_lines.parse_card_lines("Waits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(d, resolve=_resolve("archived"))
    assert len(reasons) == 1
    assert "archived" in reasons[0]
    assert "line 1" in reasons[0]
    assert "Waits for: shop-api/t_1234abcd" in reasons[0]


def test_lint_wait_missing_holds_with_missing():
    d = card_lines.parse_card_lines("Waits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(d, resolve=_resolve(None))
    assert len(reasons) == 1
    assert "missing" in reasons[0]


def test_lint_wait_without_a_resolver_cannot_be_verified():
    # Fail-closed: a declared wait whose status was never checked cannot
    # silently pass lint.
    d = card_lines.parse_card_lines("Waits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(d)
    assert len(reasons) == 1
    assert "cannot be verified" in reasons[0]


def test_lint_reports_every_problem_not_just_the_first():
    d = card_lines.parse_card_lines(
        "Effort: bogus\n"
        "Uses: devbox (write)\n"
        "Waits for: shop-api/t_gone\n"
    )
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_resolve("archived"))
    assert len(reasons) == 3
    assert all("line" in r for r in reasons)


def test_lint_surfaces_parse_errors_as_reasons_never_raises():
    # A gate that only calls lint_card_lines can never mistake a malformed
    # declaration for a clean one (design fail direction).
    reasons = card_lines.lint_card_lines_text("Uses: staging\n")
    assert len(reasons) == 1
    assert "line 1" in reasons[0]
    assert "Uses: staging" in reasons[0]


# --------------------------------------------------------------------------- #
# 3b. Waits — NESTED 06 (t_c097bd82): only DONE releases a wait
# --------------------------------------------------------------------------- #
#
# Design part 3: "Waits for: holds a ready card until the named card is
# done. A waited-for card that is archived or missing holds with that
# reason." NESTED 03's resolver contract — ANY live state passes — verified
# only that the ref resolves to something; a card released while its target
# is merely "ready" starts before the thing it waits for has happened.
# NESTED 06 makes the wait's own status answer the question: "done" is the
# only release, every other status holds NAMING that status.
#
# Second law, same task: an UNRESOLVABLE ref is a named fail-closed hold.
# The resolver reads real boards (the gate injects it); a ref whose board
# cannot be read must hold the waiting card with a reason naming the ref
# and the fault — lint never leaks the resolver's exception, and never
# passes a wait it could not read.

def test_lint_wait_target_done_is_clean():
    d = card_lines.parse_card_lines("Waits for: shop-api/t_1234abcd\n")
    assert card_lines.lint_card_lines(d, resolve=_resolve("done")) == []


@pytest.mark.parametrize("status", [
    "todo", "ready", "claimed", "running", "blocked", "review", "triage"])
def test_lint_wait_target_not_done_holds_naming_the_status(status):
    d = card_lines.parse_card_lines("Waits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(d, resolve=_resolve(status))
    assert len(reasons) == 1
    assert "not done" in reasons[0]
    assert f"'{status}'" in reasons[0]          # the status itself is named
    assert "line 1" in reasons[0]
    assert "Waits for: shop-api/t_1234abcd" in reasons[0]


def test_lint_wait_resolver_fault_holds_named_fail_closed():
    def resolver(ref):
        raise RuntimeError("board 'ghost' is not registered")
    d = card_lines.parse_card_lines("Waits for: ghost/t_9\n")
    reasons = card_lines.lint_card_lines(d, resolve=resolver)
    assert len(reasons) == 1
    assert "ghost/t_9" in reasons[0]
    assert "cannot be verified" in reasons[0]
    assert "board 'ghost' is not registered" in reasons[0]


def test_lint_text_wait_resolver_fault_never_raises():
    # The gate-facing entry point: a raising board read is a REASON, not a
    # crash — the 0021 boundary's fail-closed law needs lint to be total.
    def resolver(ref):
        raise OSError("unreadable board db")
    reasons = card_lines.lint_card_lines_text(
        "Waits for: ghost/t_9\n", resolve=resolver)
    assert len(reasons) == 1
    assert "ghost/t_9" in reasons[0]
    assert "unreadable board db" in reasons[0]


def test_lint_wait_resolver_fault_is_per_ref_not_whole_card():
    # One unreadable board must not swallow the other refs' answers:
    # every wait gets its own verdict (the card is still held — by ALL
    # of its reasons, not a single blanket fault).
    def resolver(ref):
        if ref.board == "ghost":
            raise RuntimeError("board 'ghost' is not registered")
        return "done"
    d = card_lines.parse_card_lines(
        "Waits for: ghost/t_9\n"
        "Waits for: shop-api/t_done\n")
    reasons = card_lines.lint_card_lines(d, resolve=resolver)
    assert len(reasons) == 1
    assert "ghost/t_9" in reasons[0]


# --------------------------------------------------------------------------- #
# 4. Wait cycles across cards are reported
# --------------------------------------------------------------------------- #

def test_wait_cycles_two_cards():
    a = card_lines.parse_card_lines("Waits for: b/t_two\n")
    b = card_lines.parse_card_lines("Waits for: a/t_one\n")
    cycles = card_lines.wait_cycles(
        {"a/t_one": (a, "a"), "b/t_two": (b, "b")})
    assert len(cycles) == 1
    joined = " -> ".join(cycles[0])
    assert "a/t_one" in joined and "b/t_two" in joined


def test_wait_cycles_self_wait():
    a = card_lines.parse_card_lines("Waits for: a/t_one\n")
    cycles = card_lines.wait_cycles({"a/t_one": (a, "a")})
    assert len(cycles) == 1
    assert "a/t_one" in " -> ".join(cycles[0])


def test_wait_cycles_three_cards():
    decls = {
        "a/t_1": (card_lines.parse_card_lines("Waits for: b/t_2\n"), "a"),
        "b/t_2": (card_lines.parse_card_lines("Waits for: c/t_3\n"), "b"),
        "c/t_3": (card_lines.parse_card_lines("Waits for: a/t_1\n"), "c"),
    }
    cycles = card_lines.wait_cycles(decls)
    assert len(cycles) == 1
    assert [len(c) for c in cycles] == [3]


def test_wait_cycles_diamond_is_clean():
    decls = {
        "a/t_1": (card_lines.parse_card_lines("Waits for: b/t_2\n"), "a"),
        "b/t_2": (card_lines.parse_card_lines("Waits for: c/t_3\n"), "b"),
        "c/t_3": (card_lines.parse_card_lines("", ), "c"),
    }
    assert card_lines.wait_cycles(decls) == []


def test_wait_cycles_reports_two_distinct_cycles():
    decls = {
        "a/t_1": (card_lines.parse_card_lines("Waits for: b/t_2\n"), "a"),
        "b/t_2": (card_lines.parse_card_lines("Waits for: a/t_1\n"), "b"),
        "d/t_4": (card_lines.parse_card_lines("Waits for: e/t_5\n"), "d"),
        "e/t_5": (card_lines.parse_card_lines("Waits for: d/t_4\n"), "e"),
    }
    assert len(card_lines.wait_cycles(decls)) == 2


# --------------------------------------------------------------------------- #
# 5. Gate fail direction — ordinary cards are ordinary
# --------------------------------------------------------------------------- #

def test_card_without_lines_is_ordinary_no_reasons():
    # The design's fail direction: "A card without them starts as today."
    d = card_lines.parse_card_lines(
        "Ordinary body mentioning nothing special.\n")
    assert card_lines.declares(d) is False
    assert card_lines.lint_card_lines(d, tree=None) == []


def test_declares_true_for_any_one_line():
    for body in ("Effort: checkout\n", "Uses: staging (read)\n",
                 "Waits for: a/t_1\n"):
        assert card_lines.declares(card_lines.parse_card_lines(body)) is True


def test_gate_parse_error_is_not_treated_as_ordinary():
    # "Uses:" ALONE still declares a card — the fail direction holds it, it
    # cannot silently start.
    assert card_lines.declares_text("Uses: staging\n") is True
    assert card_lines.declares_text("Uses:\n") is True
    assert card_lines.declares_text("Uses: staging (write)\n") is True
    assert card_lines.declares_text("Effort: checkout\n") is True
    assert card_lines.declares_text("Waits for: shop-api/t_1234abcd\n") is True
    assert card_lines.declares_text("nothing here\n") is False


def test_parse_never_rewrites_the_input():
    body = "Effort: checkout\nUses: staging (write)\n"
    card_lines.parse_card_lines(body)
    assert body == "Effort: checkout\nUses: staging (write)\n"


# --------------------------------------------------------------------------- #
# NESTED 11b point 1 — archived FINISHED releases; archived UNFINISHED holds
#
# Finished cards get archived all the time (~290 archived cards on the fleet
# boards carry completed_at). A resolver that answers the TARGET RECORD
# ({"status", "completed_at", ...} — what gate.get_running actually reads)
# releases the wait on status "done" OR on "archived" with completed_at set;
# an archived target WITHOUT completed_at holds with a text saying it was
# archived unfinished. A bare status string keeps its old meaning (the
# NESTED 06 law) — a record merely adds the completed_at signal.
# --------------------------------------------------------------------------- #

def _rec(status, completed_at=None):
    return lambda ref: {"status": status, "completed_at": completed_at,
                        "worker_pid": None, "fingerprint": None}


def test_waits_archived_finished_record_releases():
    d = card_lines.parse_card_lines(
        "Effort: checkout\nWaits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_rec("archived", 1798000000))
    assert reasons == []


def test_waits_archived_unfinished_record_holds_naming_unfinished():
    d = card_lines.parse_card_lines(
        "Effort: checkout\nWaits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_rec("archived", None))
    assert len(reasons) == 1
    assert "archived" in reasons[0] and "unfinished" in reasons[0]
    assert "shop-api/t_1234abcd" in reasons[0]


def test_waits_done_record_releases_and_other_statuses_still_hold():
    d = card_lines.parse_card_lines(
        "Effort: checkout\nWaits for: shop-api/t_1234abcd\n")
    assert card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_rec("done")) == []
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=_rec("running", 1798000000))
    assert len(reasons) == 1
    assert "not done" in reasons[0] and "'running'" in reasons[0]


def test_waits_record_missing_target_holds_missing():
    d = card_lines.parse_card_lines(
        "Effort: checkout\nWaits for: shop-api/t_1234abcd\n")
    reasons = card_lines.lint_card_lines(
        d, tree=_tree(), resolve=lambda ref: None)
    assert len(reasons) == 1 and "missing" in reasons[0]
