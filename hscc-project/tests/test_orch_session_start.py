"""NESTED 11 laws: decisions at orchestrator session start.

Design ``docs/design/2026-12-24-nested-projects.md``, part 5:
"Attached orchestrators get the list at session start ... Explicit and
ordered, not left to semantic recall." and the card's law for the shape of
that list: a BOUNDED, DATED pull of the effort's decisions; a NO-OP for
non-efforts.

Two surfaces, one file:

* the pull (``flightdeck.core.orch_start.pull``): session id -> registry
  project -> efforts that use it -> their dated decisions, bounded to a
  tail with a visible earlier count. NO-OP is always an answer that
  NAMED its reason (unknown session, project with no effort, no tree).
  A fault is never a no-op: an unreadable registry or a broken tree
  RAISES, it does not fake a clean nothing.
* the command (``hscc project session-decisions SESSION_ID``): renders
  the block for the orchestrator that is starting — text and ``--json``
  from the same rows; no-op answers rc 0 with one named line, faults
  answer rc 1 on stderr.

The pull is READ-ONLY: registry.yaml, tree.yaml and every decisions file
keep their bytes across a pull — this is the whole nested lane's
release law.

Everything lives under pytest ``tmp_path``: no test touches a real
``~/.flightdeck``.
"""

import json

import pytest

from flightdeck.cli import main

REGISTRY_ROWS = """\
projects:
  - name: shop-api
    repo: ~/repos/shop-api
    board: shop-api
    session: sess-orch-api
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
parents:
  shop-api: shop
  shop-app: shop
"""


def seed(tmp_path, registry_rows=REGISTRY_ROWS, tree_text=TREE_DOC):
    """Registry (+ optional tree) under tmp_path; argv prefix for main()."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(registry_rows, encoding="utf-8")
    if tree_text is not None:
        (tmp_path / "tree.yaml").write_text(tree_text, encoding="utf-8")
    return ["--registry", str(reg)]


def decide(tmp_path, effort, text, stamp="2026-12-24T09:00:00+02:00"):
    """Put one entry-shaped line in the effort's store, the append-only way."""
    path = tmp_path / "decisions" / f"{effort}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"- {stamp} — {text}\n")
    return path


# --------------------------------------------------------------------------- #
# The pull — session -> project -> efforts -> dated, bounded decisions
# --------------------------------------------------------------------------- #

def test_pull_returns_named_noop_for_a_blank_session(tmp_path):
    from flightdeck.core import orch_start

    prefix = seed(tmp_path)
    res = orch_start.pull("", registry_path=prefix[1])
    assert res["noop"] is True
    assert res["reason"]  # a no-op without a reason is indistinguishable from a fault


def test_pull_noop_names_an_unknown_session(tmp_path):
    from flightdeck.core import orch_start

    prefix = seed(tmp_path)
    res = orch_start.pull("sess-nobody", registry_path=prefix[1])
    assert res["noop"] is True
    assert "sess-nobody" in res["reason"]


def test_pull_noop_when_no_project_carries_that_session(tmp_path):
    """shop-app has no session row of its own — a session matching NOTHING
    is a checked no-op naming the session, never a guess at a project."""
    from flightdeck.core import orch_start

    prefix = seed(tmp_path)
    res = orch_start.pull("sess-unknown", registry_path=prefix[1])
    assert res["noop"] is True
    assert "sess-unknown" in res["reason"]


def test_pull_noop_when_the_project_is_used_by_no_effort(tmp_path):
    tree_doc = """\
version: 1
nodes:
  - name: shop
    kind: umbrella
parents:
  shop-api: shop
"""
    prefix = seed(tmp_path, tree_text=tree_doc)
    res = _pull(tmp_path, "sess-orch-api")
    assert res["noop"] is True
    assert "shop-api" in res["reason"]


def _pull(tmp_path, session_id, **kw):
    from flightdeck.core import orch_start
    return orch_start.pull(session_id,
                           registry_path=str(tmp_path / "registry.yaml"), **kw)


def test_pull_noop_with_named_reason_when_no_tree_file(tmp_path):
    """No tree = nothing is grouped = the project belongs to no effort.
    That is a CHECKED nothing — a no-op, not a fault."""
    seed(tmp_path, tree_text=None)
    res = _pull(tmp_path, "sess-orch-api")
    assert res["noop"] is True
    assert "tree" in res["reason"]


def test_pull_answers_with_the_efforts_dated_decisions_in_order(tmp_path):
    seed(tmp_path)
    decide(tmp_path, "checkout", "gate on claim")
    decide(tmp_path, "checkout", "freeze the schema",
           stamp="2026-12-25T10:00:00+02:00")

    res = _pull(tmp_path, "sess-orch-api")
    assert res["noop"] is False
    assert res["project"] == "shop-api"
    (effort,) = res["efforts"]
    assert effort["effort"] == "checkout"
    assert effort["decisions"] == [
        "2026-12-24T09:00:00+02:00 — gate on claim",
        "2026-12-25T10:00:00+02:00 — freeze the schema",
    ]
    assert effort["hidden_earlier"] == 0


def test_pull_carries_a_non_entry_line_verbatim(tmp_path):
    """The store returns hand-edited lines verbatim; the pull passes them
    through — visible, dropped by nobody."""
    seed(tmp_path)
    path = tmp_path / "decisions" / "checkout.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("reviewed with the operator\n", encoding="utf-8")

    res = _pull(tmp_path, "sess-orch-api")
    (effort,) = res["efforts"]
    assert effort["decisions"] == ["reviewed with the operator"]


def test_pull_bounds_to_the_recent_tail_and_counts_the_earlier(tmp_path):
    seed(tmp_path)
    for i in range(25):
        decide(tmp_path, "checkout", f"d{i:02d}",
               stamp=f"2026-12-{(i % 28) + 1:02d}T09:00:00+02:00")

    res = _pull(tmp_path, "sess-orch-api")
    (effort,) = res["efforts"]
    assert len(effort["decisions"]) == 20            # the default bound
    assert effort["hidden_earlier"] == 5
    assert effort["decisions"][0] == "2026-12-06T09:00:00+02:00 — d05"
    assert effort["decisions"][-1] == "2026-12-25T09:00:00+02:00 — d24"


def test_pull_respects_a_smaller_limit(tmp_path):
    seed(tmp_path)
    for i in range(5):
        decide(tmp_path, "checkout", f"d{i}")

    res = _pull(tmp_path, "sess-orch-api", limit=2)
    (effort,) = res["efforts"]
    assert effort["decisions"] == [
        "2026-12-24T09:00:00+02:00 — d3",
        "2026-12-24T09:00:00+02:00 — d4",
    ]
    assert effort["hidden_earlier"] == 3


def test_pull_groups_every_effort_that_uses_the_project_in_tree_order(tmp_path):
    tree_doc = """\
version: 1
nodes:
  - name: delivery
    kind: effort
    uses: [shop-api]
  - name: checkout
    kind: effort
    uses: [shop-api, shop-app]
"""
    seed(tmp_path, tree_text=tree_doc)
    decide(tmp_path, "checkout", "gate on claim")
    decide(tmp_path, "delivery", "ship first")

    res = _pull(tmp_path, "sess-orch-api")
    assert [e["effort"] for e in res["efforts"]] == ["delivery", "checkout"]


def test_pull_takes_the_first_registry_row_holding_the_session(tmp_path):
    rows = """\
projects:
  - name: shop-api
    repo: ~/repos/shop-api
    board: shop-api
    session: sess-shared
  - name: shop-app
    repo: ~/repos/shop-app
    board: shop-app
    session: sess-shared
"""
    seed(tmp_path, registry_rows=rows)
    res = _pull(tmp_path, "sess-shared")
    assert res["project"] == "shop-api"


def test_pull_raises_when_the_registry_is_unreadable(tmp_path):
    """A fault is never a no-op: an unreadable registry cannot honestly
    answer 'no effort here'."""
    reg = tmp_path / "registry.yaml"
    reg.write_text("\tnot: [a mapping\n", encoding="utf-8")
    from flightdeck.core import registry as _registry
    from flightdeck.core import orch_start

    with pytest.raises(_registry.RegistryError):
        orch_start.pull("sess-orch-api", registry_path=str(reg))


def test_pull_raises_when_the_tree_is_broken(tmp_path):
    seed(tmp_path, tree_text="version: 1\nnodes: not-a-list\n")
    from flightdeck.core import orch_start, tree as _tree

    with pytest.raises(_tree.TreeError):
        _pull(tmp_path, "sess-orch-api")


def test_pull_never_writes_anything(tmp_path):
    prefix = seed(tmp_path)
    decide(tmp_path, "checkout", "gate on claim")
    reg = tmp_path / "registry.yaml"
    tree_f = tmp_path / "tree.yaml"
    dec = tmp_path / "decisions" / "checkout.md"
    before = [p.read_bytes() for p in (reg, tree_f, dec)]

    _pull(tmp_path, "sess-orch-api")

    assert [p.read_bytes() for p in (reg, tree_f, dec)] == before


# --------------------------------------------------------------------------- #
# The command — hscc project session-decisions SESSION_ID
# --------------------------------------------------------------------------- #

def test_cmd_renders_the_block_for_the_effort_orchestrator(tmp_path, capsys):
    prefix = seed(tmp_path)
    decide(tmp_path, "checkout", "gate on claim")

    rc = main(prefix + ["session-decisions", "sess-orch-api"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "checkout" in out
    assert "2026-12-24T09:00:00+02:00 — gate on claim" in out


def test_cmd_json_answers_the_same_rows(tmp_path, capsys):
    prefix = seed(tmp_path)
    decide(tmp_path, "checkout", "gate on claim")

    rc = main(prefix + ["--json", "session-decisions", "sess-orch-api"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["session"] == "sess-orch-api"
    assert doc["project"] == "shop-api"
    (effort,) = doc["efforts"]
    assert effort["effort"] == "checkout"
    assert effort["decisions"] == ["2026-12-24T09:00:00+02:00 — gate on claim"]


def test_cmd_noop_is_rc_zero_and_names_the_reason(tmp_path, capsys):
    prefix = seed(tmp_path)
    rc = main(prefix + ["session-decisions", "sess-nobody"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "no-op" in out.lower()
    assert "sess-nobody" in out


def test_cmd_json_noop_is_the_named_noop(tmp_path, capsys):
    prefix = seed(tmp_path)
    rc = main(prefix + ["--json", "session-decisions", "sess-nobody"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["noop"] is True
    assert "sess-nobody" in doc["reason"]


def test_cmd_shows_a_checked_nothing_as_zero_not_silence(tmp_path, capsys):
    """An EFFORT with no decisions yet is not a no-op — the checked nothing
    gets a row, so 'none recorded' stays an answer that looked."""
    prefix = seed(tmp_path)
    rc = main(prefix + ["session-decisions", "sess-orch-api"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "checkout" in out
    assert "no decisions" in out.lower()


def test_cmd_shows_the_hidden_earlier_count(tmp_path, capsys):
    prefix = seed(tmp_path)
    for i in range(25):
        decide(tmp_path, "checkout", f"d{i:02d}")
    rc = main(prefix + ["session-decisions", "sess-orch-api"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "d04" not in out          # an earlier one, now beyond the bound
    assert "d24" in out
    assert "20 shown, 5 earlier" in out


def test_cmd_fault_is_rc_one_naming_the_file(tmp_path, capsys):
    reg = tmp_path / "registry.yaml"
    reg.write_text("\tnot: [a mapping\n", encoding="utf-8")
    rc = main(["--registry", str(reg), "session-decisions", "sess-orch-api"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "session-decisions" in err
    assert str(reg) in err


def test_cmd_never_writes(tmp_path):
    seed(tmp_path)
    decide(tmp_path, "checkout", "gate on claim")
    reg = tmp_path / "registry.yaml"
    tree_f = tmp_path / "tree.yaml"
    dec = tmp_path / "decisions" / "checkout.md"
    before = [p.read_bytes() for p in (reg, tree_f, dec)]

    main(["--registry", str(reg), "session-decisions", "sess-orch-api"])

    assert [p.read_bytes() for p in (reg, tree_f, dec)] == before
