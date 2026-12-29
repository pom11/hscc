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


# ── CAPS 2 (t_6d1a393d): an explicit directive must RE-RECORD the pair ──────
# The doctor row's own fix text for a live-vs-last-set drift says "re-run
# bootstrap … WITH HSCC_MAX_IN_PROGRESS / HSCC_MAX_IN_PROGRESS_PER_PROFILE
# set" — so that path has to actually clear the row. Before this card only
# cluster_template._apply_caps_declaration wrote caps-last-set.json, so a
# bootstrap move turned the row red and its stated fix did nothing.

import json

import yaml

import doctor_kanban_caps as dkc


def _root_home(tmp_path):
    """A root home with the live 10/3 pair — the WANTED 1 starting posture."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "kanban:\n"
        "  default_assignee: worker\n"
        "  max_in_progress: 10\n"
        "  max_in_progress_per_profile: 3\n")
    return home


def _record(home, mpi, mipp, stamp="2026-12-20T10:00:00+02:00"):
    (home / "caps-last-set.json").write_text(json.dumps(
        {"generated_at": stamp,
         "resolved": {
             "max_in_progress": {"value": mpi, "source": "kept existing"},
             "max_in_progress_per_profile": {
                 "value": mipp, "source": "kept existing"}}}))


def _bootstrap_caps(home):
    """The exact sequence enable() runs against its config_path: load,
    resolve WITH the config's directory, write back."""
    path = home / "config.yaml"
    cfg = yaml.safe_load(path.read_text()) or {}
    ep._ensure_kanban_routing(cfg, config_dir=str(home))
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))


def test_explicit_pair_re_records_and_clears_the_doctor_row(tmp_path,
                                                            monkeypatch):
    """WANTED 1 verbatim: record says 10/3, bootstrap with 12/4 → doctor
    green. The record must follow the directive, not just the config."""
    home = _root_home(tmp_path)
    _record(home, 10, 3)
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "12")
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", "4")
    _bootstrap_caps(home)
    rec = json.loads((home / "caps-last-set.json").read_text())
    assert rec["resolved"]["max_in_progress"]["value"] == 12
    assert rec["resolved"]["max_in_progress_per_profile"]["value"] == 4
    assert "explicit env" in rec["resolved"]["max_in_progress"]["source"]
    r = dkc.doctor_check(hermes_home=str(home))
    assert r["ok"] is True, r                       # the row its own fix cleared
    assert "record agrees" in r["detail"]


def test_no_variables_leave_the_record_byte_identical(tmp_path):
    """WANTED 2: without the variables the record is NOT touched — a fill
    run that re-stamps a record it resolved nothing from would launder any
    drift back to green."""
    home = _root_home(tmp_path)
    _record(home, 10, 3)
    before = (home / "caps-last-set.json").read_bytes()
    _bootstrap_caps(home)
    assert (home / "caps-last-set.json").read_bytes() == before
    r = dkc.doctor_check(hermes_home=str(home))
    assert r["ok"] is True and "record agrees" in r["detail"]


def test_no_variables_never_create_a_record(tmp_path):
    """Absence stays benign (test_doctor_kanban_caps pins it green): a
    bootstrap fill must not manufacture the first record either."""
    home = _root_home(tmp_path)
    _bootstrap_caps(home)
    assert not (home / "caps-last-set.json").exists()


def test_one_variable_records_the_whole_resolution(tmp_path, monkeypatch):
    """The gate is per-RUN (was a directive passed at all?), never per-key:
    one moved key records the run's FULL pair, kept keys included — the
    doctor then compares exactly what this run resolved, the apply writer's
    own semantics."""
    home = _root_home(tmp_path)
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "8")
    _bootstrap_caps(home)
    rec = json.loads((home / "caps-last-set.json").read_text())
    assert rec["resolved"]["max_in_progress"]["value"] == 8
    assert rec["resolved"]["max_in_progress_per_profile"]["value"] == 3
    assert "kept existing" in (
        rec["resolved"]["max_in_progress_per_profile"]["source"])
    r = dkc.doctor_check(hermes_home=str(home))
    assert r["ok"] is True and "record agrees" in r["detail"]


def test_record_lands_nowhere_without_the_config_dir(tmp_path, monkeypatch):
    """Direct resolver calls (the legacy suites) name no directory, so no
    bookkeeping may land in a CWD they never chose."""
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "12")
    monkeypatch.chdir(tmp_path)
    cfg = {"kanban": {"default_assignee": "worker",
                      "max_in_progress": 10,
                      "max_in_progress_per_profile": 3}}
    ep._ensure_kanban_routing(cfg)
    assert list(tmp_path.iterdir()) == []
