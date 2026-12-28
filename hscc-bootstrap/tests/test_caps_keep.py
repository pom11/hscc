"""CAPS law, bootstrap side (card t_598fae61).

``_ensure_kanban_routing`` already never lowered an existing root cap
(fill-if-absent, t_dd03a5c7). This file adds the two missing halves:

* an EXPLICITLY-PASSED HSCC_MAX_IN_PROGRESS / HSCC_MAX_IN_PROGRESS_PER_PROFILE
  now actually applies — before this card the env vars only moved the DEFAULT
  (a value no config asked for), so an operator passing them still kept a
  stricter existing value and believed the move had happened. An explicit env
  statement is now honoured, up or down;
* every cap key's resolution is printed with its SOURCE — kept-existing /
  explicit-env / fresh-install default — because the release check found
  template-vs-live drift nobody could attribute after the fact.
"""
import pytest

import enable_plugins as ep


@pytest.fixture(autouse=True)
def _caps_env_scrub(monkeypatch):
    """Call-time env read: every test states its own env posture from a clean
    floor (same convention as test_enable_plugins' reload-based cap pins)."""
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS", raising=False)
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", raising=False)


LIVE = {"max_in_progress": 10, "max_in_progress_per_profile": 3}


def _routing(kanban):
    # default_assignee pre-set: _ensure_kanban_routing reports EVERY changed
    # key, and this file only speaks about the two caps keys. Callers assert
    # on the two caps keys ONLY — the function also fills its own defaults
    # (auto_review et al.), which are not this card's subject.
    cfg = {"kanban": {"default_assignee": "worker"}}
    cfg["kanban"].update(kanban)
    lines = ep._ensure_kanban_routing(cfg)
    caps = {k: cfg["kanban"][k] for k in
            ("max_in_progress", "max_in_progress_per_profile")}
    return caps, lines


def _caps_lines(lines):
    return [x for x in lines if x.startswith("max_in_progress")]


def test_explicit_env_moves_an_existing_pair(tmp_path, monkeypatch, capsys):
    """The finding's inverse: the ONLY way an explicit pair used to move a
    live config was to edit config.yaml by hand. Now the vars do it."""
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "12")
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", "4")
    kanban, lines = _routing(dict(LIVE))
    assert kanban["max_in_progress"] == 12
    assert kanban["max_in_progress_per_profile"] == 4
    assert _caps_lines(lines) == ["max_in_progress",
                                  "max_in_progress_per_profile"]
    out = capsys.readouterr().out
    assert "explicit env" in out and "12" in out


def test_no_env_keeps_the_existing_pair_and_says_so(capsys):
    """WANTED 1's headline posture, bootstrap side: existing 10/3, no
    variables, no flag → 10/3 stays, printed as kept with its source."""
    kanban, lines = _routing(dict(LIVE))
    assert kanban == dict(LIVE)
    assert _caps_lines(lines) == []
    out = capsys.readouterr().out
    assert "kept existing" in out
    assert "10" in out and "3" in out
    assert "HSCC_MAX_IN_PROGRESS" in out   # the fix hint names the exit hatch


def test_fresh_fill_reports_the_fleet_default_as_source(capsys):
    """Fresh install keeps the 10/3 fleet answer (NOT the template's 6/2 —
    two owners of one fresh-install default is the 30/10 footgun again)."""
    kanban, lines = _routing({})
    assert kanban["max_in_progress"] == 10
    assert kanban["max_in_progress_per_profile"] == 3
    assert "max_in_progress" in lines and "max_in_progress_per_profile" in lines
    assert "fresh-install default" in capsys.readouterr().out


def test_int_like_string_existing_is_kept(capsys):
    kanban, lines = _routing({"max_in_progress": "10",
                              "max_in_progress_per_profile": 3})
    assert kanban["max_in_progress"] == "10"
    assert _caps_lines(lines) == []
    assert "kept existing" in capsys.readouterr().out


def test_invalid_env_raises_naming_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "many")
    with pytest.raises(ValueError) as exc:
        _routing(dict(LIVE))
    assert "HSCC_MAX_IN_PROGRESS" in str(exc.value)


def test_existing_higher_than_default_still_never_rewritten():
    """The pre-existing never-lower law, re-pinned independently (mutation
    bait: the fill-if-absent branch). 30 is looser than the 10/3 default —
    a rewrite here was the ORIGINAL 30/10 footgun's shape."""
    kanban, lines = _routing({"max_in_progress": 30,
                              "max_in_progress_per_profile": 10})
    assert kanban == {"max_in_progress": 30, "max_in_progress_per_profile": 10}
    assert _caps_lines(lines) == []
