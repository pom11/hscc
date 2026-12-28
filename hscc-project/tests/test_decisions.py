"""NESTED 09 laws: the shared decisions store and ``hscc project decide``.

Design ``docs/design/2026-12-24-nested-projects.md``, part 5:
"``hscc project decide EFFORT "text"`` appends a dated decision." — and the
card's law for where it lives: an APPEND-ONLY file under the tree dir.

Three surfaces of law, one file:

* the store itself (``flightdeck.core.decisions``): append-only bytes, dated
  lines, per-effort file under ``<tree dir>/decisions/``, a missing file is a
  CHECKED nothing ([]), never a fault, and a file that cannot be read says
  UNKNOWN — never the empty list the old NOT-WIRED seam's replacement must
  never lie about.
* the command (``hscc project decide EFFORT "text"``): refuses a missing
  tree, an unknown name, a non-effort node and an empty text WITHOUT writing
  anything; leaves registry.yaml and tree.yaml byte-identical.
* the seam NESTED 08 left: ``effort_status.read_decisions`` now answers from
  the store instead of NOT WIRED — decisions recorded through ``decide`` show
  up in ``hscc project status``, text and JSON.

Everything is written under pytest ``tmp_path``: no test touches a real
``~/.flightdeck``.
"""

import json
import re
from datetime import datetime, timedelta, timezone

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
parents:
  shop-api: shop
  shop-app: shop
"""

#: A fixed local time with an offset — the store stamps with the operator's
#: own zone, so a frozen one must survive verbatim.
WHEN = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone(timedelta(hours=2)))
WHEN_STAMP = "2026-12-24T09:00:00+02:00"


def seed(tmp_path, tree_text=TREE_DOC):
    """Registry (+ optional tree) under tmp_path; argv prefix for main()."""
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    if tree_text is not None:
        (tmp_path / "tree.yaml").write_text(tree_text, encoding="utf-8")
    return ["--registry", str(reg)]


# --------------------------------------------------------------------------- #
# The store — append-only lines under <tree dir>/decisions/<effort>.md
# --------------------------------------------------------------------------- #

def test_append_writes_one_dated_line_under_the_tree_dir(tmp_path):
    from flightdeck.core import decisions

    reg = str(tmp_path / "registry.yaml")
    entry = decisions.append_decision("checkout", "gate on claim",
                                      registry_path=reg, when=WHEN)
    path = tmp_path / "decisions" / "checkout.md"
    assert path.exists()
    assert path.read_text(encoding="utf-8") == f"- {WHEN_STAMP} — gate on claim\n"
    # the append answers with the entry it stored, timestamp first
    assert entry == f"{WHEN_STAMP} — gate on claim"


def test_a_second_append_never_touches_the_first_bytes(tmp_path):
    """Append-only is the file's whole promise: the previous bytes stay."""
    from flightdeck.core import decisions

    reg = str(tmp_path / "registry.yaml")
    decisions.append_decision("checkout", "first", registry_path=reg,
                              when=WHEN)
    path = tmp_path / "decisions" / "checkout.md"
    before = path.read_bytes()
    decisions.append_decision("checkout", "second", registry_path=reg,
                              when=WHEN + timedelta(days=1))
    assert path.read_bytes().startswith(before)


def test_read_returns_the_dated_entries_in_order(tmp_path):
    from flightdeck.core import decisions

    reg = str(tmp_path / "registry.yaml")
    decisions.append_decision("checkout", "ship the rewrite", registry_path=reg,
                              when=WHEN)
    decisions.append_decision("checkout", "freeze the schema", registry_path=reg,
                              when=WHEN + timedelta(days=2))
    assert decisions.read_decisions("checkout", registry_path=reg) == [
        f"{WHEN_STAMP} — ship the rewrite",
        f"2026-12-26T09:00:00+02:00 — freeze the schema",
    ]


def test_a_missing_file_reads_the_empty_list(tmp_path):
    """No file yet is a CHECKED nothing — [] — not a fault and not None.
    The NOT-WIRED era is over: this store exists now."""
    from flightdeck.core import decisions

    reg = str(tmp_path / "registry.yaml")
    assert decisions.read_decisions("checkout", registry_path=reg) == []


def test_blank_lines_are_skipped_and_hand_edits_survive(tmp_path):
    """A line that is not an entry (someone edited the file) is SHOWN, not
    dropped — an entry nobody can see is the quiet-zero class again."""
    from flightdeck.core import decisions

    d = tmp_path / "decisions"
    d.mkdir()
    (d / "checkout.md").write_text(
        "\n"
        "we decided things by hand once\n"
        "\n"
        f"- {WHEN_STAMP} — real entry\n",
        encoding="utf-8")
    reg = str(tmp_path / "registry.yaml")
    assert decisions.read_decisions("checkout", registry_path=reg) == [
        "we decided things by hand once",
        f"{WHEN_STAMP} — real entry",
    ]


def test_an_unreadable_file_says_unknown_never_empty(tmp_path):
    """"None recorded" is a claim that was checked. A file that cannot be
    read answers UNKNOWN naming the fault — the lane's whole law."""
    from flightdeck.core import decisions

    d = tmp_path / "decisions"
    d.mkdir()
    (d / "checkout.md").mkdir()          # a directory where the file belongs
    reg = str(tmp_path / "registry.yaml")
    out = decisions.read_decisions("checkout", registry_path=reg)
    assert len(out) == 1
    assert out[0].startswith("UNKNOWN")


@pytest.mark.parametrize("text", ["", "   ", "\t"])
def test_append_refuses_blank_text(tmp_path, text):
    from flightdeck.core import decisions
    with pytest.raises(decisions.DecisionError):
        decisions.append_decision("checkout", text,
                                  registry_path=str(tmp_path / "r.yaml"))


def test_append_refuses_a_newline_in_the_text(tmp_path):
    """One decision is one line. Re-wrapping operator text silently would
    edit the decision; refusing says the constraint out loud."""
    from flightdeck.core import decisions
    with pytest.raises(decisions.DecisionError):
        decisions.append_decision("checkout", "two\nlines",
                                  registry_path=str(tmp_path / "r.yaml"))


@pytest.mark.parametrize("name", ["a/b", "a b", ""])
def test_append_refuses_a_name_that_could_escape_the_dir(tmp_path, name):
    from flightdeck.core import decisions
    with pytest.raises(decisions.DecisionError):
        decisions.append_decision(name, "x",
                                  registry_path=str(tmp_path / "r.yaml"))


def test_the_default_stamp_is_dated_with_the_local_offset(tmp_path):
    """No injected WHEN means the operator's own clock: ISO date, time, and
    an explicit UTC offset — never a bare date, never a floating time."""
    from flightdeck.core import decisions

    entry = decisions.append_decision(
        "checkout", "now", registry_path=str(tmp_path / "r.yaml"))
    stamp = entry.split(" — ")[0]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}",
                        stamp)


# --------------------------------------------------------------------------- #
# The command — hscc project decide EFFORT "text"
# --------------------------------------------------------------------------- #

def test_decide_is_a_registered_command():
    from flightdeck.cli import build_parser
    args = build_parser().parse_args(["decide", "checkout", "gate on claim"])
    assert args.command == "decide"


def test_decide_records_under_the_tree_dir_and_says_where(tmp_path, capsys):
    assert main(seed(tmp_path) + ["decide", "checkout", "gate on claim"]) == 0
    out = capsys.readouterr().out
    assert "gate on claim" in out
    path = tmp_path / "decisions" / "checkout.md"
    assert path.exists() and "gate on claim" in path.read_text(encoding="utf-8")
    assert "decisions" in out            # the surface names the file it wrote


def test_decide_twice_keeps_both_in_order(tmp_path, capsys):
    prefix = seed(tmp_path)
    assert main(prefix + ["decide", "checkout", "first call"]) == 0
    capsys.readouterr()
    assert main(prefix + ["decide", "checkout", "second call"]) == 0
    body = (tmp_path / "decisions" / "checkout.md").read_text(encoding="utf-8")
    assert body.index("first call") < body.index("second call")


def test_decide_on_an_unknown_name_writes_nothing(tmp_path, capsys):
    assert main(seed(tmp_path) + ["decide", "nope", "text"]) == 1
    err = capsys.readouterr().err
    assert "nope" in err and "no such effort" in err
    assert not (tmp_path / "decisions").exists()


def test_decide_on_a_non_effort_node_names_its_kind(tmp_path, capsys):
    assert main(seed(tmp_path) + ["decide", "shop", "text"]) == 1
    assert "umbrella" in capsys.readouterr().err
    assert not (tmp_path / "decisions").exists()


def test_decide_without_a_tree_refuses_and_creates_nothing(tmp_path, capsys):
    assert main(seed(tmp_path, tree_text=None) + ["decide", "checkout",
                                                  "text"]) == 1
    assert "no tree file" in capsys.readouterr().err
    assert not (tmp_path / "decisions").exists()


def test_decide_refuses_empty_text(tmp_path, capsys):
    assert main(seed(tmp_path) + ["decide", "checkout", "   "]) == 1
    assert "empty" in capsys.readouterr().err


def test_decide_leaves_registry_and_tree_byte_identical(tmp_path):
    """Release law of the nested lane: the registry never changes, and
    decide is not a tree editor either."""
    prefix = seed(tmp_path)
    before = ((tmp_path / "registry.yaml").read_bytes(),
              (tmp_path / "tree.yaml").read_bytes())
    main(prefix + ["decide", "checkout", "gate on claim"])
    after = ((tmp_path / "registry.yaml").read_bytes(),
             (tmp_path / "tree.yaml").read_bytes())
    assert after == before


def test_decide_json_prints_the_recorded_decision(tmp_path, capsys):
    prefix = seed(tmp_path)
    assert main(prefix + ["--json", "decide", "checkout",
                          "gate on claim"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["effort"] == "checkout"
    assert doc["text"] == "gate on claim"
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", doc["when"])


# --------------------------------------------------------------------------- #
# The NESTED 08 seam, now wired: status reads the store
# --------------------------------------------------------------------------- #

def _patch_quiet_reads(monkeypatch):
    from flightdeck.commands import effort_status as es
    monkeypatch.setattr(es, "read_lane_cards", lambda board: {})
    monkeypatch.setattr(es, "read_holds",
                        lambda boards: {"holds": [], "errors": []})


def test_status_lists_recorded_decisions(tmp_path, capsys, monkeypatch):
    _patch_quiet_reads(monkeypatch)
    prefix = seed(tmp_path)
    main(prefix + ["decide", "checkout", "gate on claim"])
    capsys.readouterr()
    assert main(prefix + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "decisions:" in out
    assert "gate on claim" in out
    assert "not wired" not in out        # the old answer is gone for good


def test_status_json_carries_the_dated_entries(tmp_path, capsys, monkeypatch):
    _patch_quiet_reads(monkeypatch)
    prefix = seed(tmp_path)
    main(prefix + ["decide", "checkout", "gate on claim"])
    capsys.readouterr()
    assert main(prefix + ["--json", "status", "checkout"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert len(doc["decisions"]) == 1
    assert doc["decisions"][0].endswith("gate on claim")
    assert "T" in doc["decisions"][0]    # dated, not bare text


def test_status_with_no_decisions_yet_says_none_recorded(tmp_path, capsys,
                                                        monkeypatch):
    """The store is wired now: a checked-empty effort says 'none recorded'.
    'not wired' was the pre-store answer and must not come back as a lie."""
    _patch_quiet_reads(monkeypatch)
    prefix = seed(tmp_path)
    assert main(prefix + ["status", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "decisions: none recorded" in out
