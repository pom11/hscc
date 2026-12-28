"""CAPS law (card t_598fae61): a template apply never lowers caps the ROOT
config already carries.

Release-check finding: the shipped 4node templates declare 6/2 (start values),
the live fleet has run 10/3 since 2026-12-03, and ``_apply_caps_declaration``
wrote the DECLARED pair unconditionally — so a bootstrap that ends in
``hscc template apply`` (the command bootstrap.sh itself suggests) silently
put the fleet back on the old numbers.

The law pinned here, per key:
  1. an explicitly-passed HSCC_MAX_IN_PROGRESS / _PER_PROFILE wins — the
     operator is speaking in this very run;
  2. else ``force=True`` (--force-caps) writes the template's declared value;
  3. else an EXISTING int value in the root config is KEPT, no matter what the
     template declares;
  4. else (fresh install: key absent) the template's declared value is written
     as the start value.
Every resolution is reported per key (value + source) and recorded in
``caps-last-set.json`` beside the config — the doctor row compares live values
against that record, never against the template.
"""
import json
import os
import sys

import pytest
import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))

import cluster_template as ct  # noqa: E402

# The two pairs the finding is about, spelled as literals on purpose (a
# symbolic assert against the template would re-green by itself).
LIVE = {"max_in_progress": 10, "max_in_progress_per_profile": 3}
START = {"max_in_progress": 6, "max_in_progress_per_profile": 2}


@pytest.fixture(autouse=True)
def _caps_env_scrub(monkeypatch):
    """The env-override is a CALL-TIME read — so every caps test must state
    its own env posture. Scrub the operator keys to a clean floor; individual
    tests setenv the ones they mean to pass."""
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS", raising=False)
    monkeypatch.delenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", raising=False)


def _tpl():
    """The SHIPPED 4node template (declares 6/2) — the one the finding names."""
    return ct._load_intent("4node-flash-next-all")


def _conf(tmp_path, kanban=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    conf = tmp_path / "config.yaml"
    doc = {"model": {"default": "m"}}
    if kanban is not None:
        doc["kanban"] = kanban
    yaml.safe_dump(doc, conf.open("w"))
    return conf


def _kanban(conf):
    return (yaml.safe_load(conf.read_text()) or {}).get("kanban") or {}


def _record(tmp_path):
    return json.loads((tmp_path / "caps-last-set.json").read_text())


class TestNeverLower:
    def test_existing_live_caps_survive_a_plain_apply(self, tmp_path):
        """THE finding, made unmissable: fleet 10/3, apply of the 6/2 template,
        no env, no flag → nothing moves."""
        conf = _conf(tmp_path, kanban=dict(LIVE))
        res = ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf) == LIVE, "apply lowered the live caps"
        assert res["changed"] is False
        assert res["written"] is False
        assert res["keys"] == []
        for key, want in LIVE.items():
            assert res["resolved"][key]["value"] == want
            assert "kept existing" in res["resolved"][key]["source"]

    def test_existing_caps_survive_even_when_template_is_higher(self, tmp_path):
        """Not-lowering is the law; not-increasing-without-a-directive is the
        same law — the only inputs that move an existing value are env or flag."""
        conf = _conf(tmp_path, kanban={"max_in_progress": 2,
                                       "max_in_progress_per_profile": 1})
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf) == {"max_in_progress": 2,
                                 "max_in_progress_per_profile": 1}

    def test_fresh_install_gets_the_template_start_values(self, tmp_path):
        """WANTED 2: the 6/2 is a FRESH-INSTALL start value, still written
        when the config names nothing."""
        conf = _conf(tmp_path, kanban=None)
        res = ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf) == START
        assert res["changed"] is True and res["written"] is True
        assert res["keys"] == ["kanban.max_in_progress",
                               "kanban.max_in_progress_per_profile"]
        for key, want in START.items():
            assert res["resolved"][key]["value"] == want
            assert "fresh install" in res["resolved"][key]["source"]

    def test_operator_env_wins_over_existing(self, tmp_path, monkeypatch):
        """WANTED 1's exit hatch: the two variables, explicitly passed, move
        an existing pair — UP or DOWN, it is the operator speaking."""
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "14")
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", "4")
        conf = _conf(tmp_path, kanban=dict(LIVE))
        res = ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf) == {"max_in_progress": 14,
                                 "max_in_progress_per_profile": 4}
        assert res["changed"] is True
        for key in LIVE:
            assert "env" in res["resolved"][key]["source"]

    def test_operator_env_can_move_caps_down(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "4")
        conf = _conf(tmp_path, kanban=dict(LIVE))
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf)["max_in_progress"] == 4

    def test_env_wins_over_force_flag(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "14")
        conf = _conf(tmp_path, kanban=dict(LIVE))
        res = ct._apply_caps_declaration(_tpl(), config_yaml=conf, force=True)
        assert _kanban(conf)["max_in_progress"] == 14
        assert "env" in res["resolved"]["max_in_progress"]["source"]

    def test_force_flag_writes_declared_over_existing(self, tmp_path):
        """The flag is the operator's written statement: 6/2 wins over 10/3."""
        conf = _conf(tmp_path, kanban=dict(LIVE))
        res = ct._apply_caps_declaration(_tpl(), config_yaml=conf, force=True)
        assert _kanban(conf) == START
        assert res["changed"] is True
        assert "forced" in res["resolved"]["max_in_progress"]["source"]

    def test_per_key_mixture_env_keep_fresh(self, tmp_path, monkeypatch):
        """One run, three sources, three per-key verdicts — the report must
        name each value's origin separately, never one blended line."""
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "12")
        conf = _conf(tmp_path, kanban={"max_in_progress_per_profile": 3})
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf) == {"max_in_progress": 12,
                                 "max_in_progress_per_profile": 3}

    def test_int_like_existing_string_is_still_existing(self, tmp_path):
        """A cap stored as \"10\" is an operator statement: kept, not
        re-declared (acceptance mirrors bootstrap's _is_int_like)."""
        conf = _conf(tmp_path, kanban={"max_in_progress": "10"})
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        assert _kanban(conf)["max_in_progress"] == "10"

    def test_invalid_env_raises_not_silently_ignored(self, tmp_path,
                                                     monkeypatch):
        """A garbage value beside a caps key is an operator statement we
        cannot honour — fail the run rather than fall back to the template."""
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "many")
        conf = _conf(tmp_path, kanban=dict(LIVE))
        with pytest.raises(ValueError):
            ct._apply_caps_declaration(_tpl(), config_yaml=conf)

    def test_undeclared_template_still_writes_nothing(self, tmp_path):
        """Pre-existing law stays: apply owns only DECLARED caps; the
        fill-if-absent default belongs to bootstrap, one key one owner."""
        tpl = ct._load_intent("4node-flash-next-hibrid48")
        tpl.caps = {}
        conf = _conf(tmp_path, kanban=None)
        res = ct._apply_caps_declaration(tpl, config_yaml=conf)
        assert res["written"] is False and res["changed"] is False
        assert "kanban" not in (yaml.safe_load(conf.read_text()) or {})


class TestLastSetRecord:
    def test_record_names_every_resolved_key(self, tmp_path):
        conf = _conf(tmp_path, kanban=dict(LIVE))
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        rec = _record(tmp_path)
        assert set(rec["resolved"]) == set(LIVE)
        for key, want in LIVE.items():
            assert rec["resolved"][key]["value"] == want
            assert "kept existing" in rec["resolved"][key]["source"]
        assert rec["generated_at"]

    def test_record_follows_the_directive_that_moved_caps(self, tmp_path,
                                                          monkeypatch):
        monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "14")
        conf = _conf(tmp_path, kanban=dict(LIVE))
        ct._apply_caps_declaration(_tpl(), config_yaml=conf)
        rec = _record(tmp_path)
        assert rec["resolved"]["max_in_progress"]["value"] == 14
        assert "env" in rec["resolved"]["max_in_progress"]["source"]

    def test_record_written_beside_the_config_under_test(self, tmp_path):
        """The record is scoped to the home whose config was resolved — a
        doctor row for home A must never compare against home B's record."""
        conf_a = _conf(tmp_path / "a", kanban=dict(LIVE))
        ct._apply_caps_declaration(_tpl(), config_yaml=conf_a)
        assert (tmp_path / "a" / "caps-last-set.json").is_file()
        assert not (tmp_path / "caps-last-set.json").exists()

    def test_no_caps_resolution_writes_no_record(self, tmp_path):
        conf = _conf(tmp_path, kanban=None)
        tpl = ct._load_intent("4node-flash-next-hibrid48")
        tpl.caps = {}
        ct._apply_caps_declaration(tpl, config_yaml=conf)
        assert not (tmp_path / "caps-last-set.json").exists()


class TestFlagPlumbing:
    def test_template_cli_passes_force_caps_through(self, monkeypatch):
        """bootstrap.sh's suggested command grows exactly one flag, and the
        dispatch reaches apply_template — pin the spelling end to end so
        docs/CLI/tests cannot drift apart."""
        import cluster_template_cli as cli

        seen = {}

        def fake_apply(name, confirm=False, recreate=False,
                       force_caps=False, take_node=None):
            seen.update(name=name, confirm=confirm, recreate=recreate,
                        force_caps=force_caps)
            # t_eaba8f04: the reclaim flag is a SEPARATE mover — its absence
            # here is the pin that --force-caps never rides on it.
            assert seen.get("take_node", None) is None
            return {"status": "ok"}

        monkeypatch.setattr(cli, "apply_template", fake_apply)
        cli.cmd_cluster_template(["apply", "4node-flash-next-all",
                                  "--confirm", "--force-caps"])
        assert seen == {"name": "4node-flash-next-all", "confirm": True,
                        "recreate": False, "force_caps": True}

    def test_apply_usage_line_advertises_the_flag(self):
        """The usage string an operator reads at the missing-name error
        advertises --force-caps (a flag nobody can discover is a flag nobody
        uses)."""
        import cluster_template_cli as cli

        usage = cli.cmd_cluster_template([])["subcommands"]
        assert "--force-caps" in usage["apply <name> [--confirm] "
                                       "[--force-recreate] [--force-caps]"]

    def test_template_apply_surface_threads_force_caps(self):
        """apply_template's signature carries the flag down to the caps
        step — pin the parameter, not just its existence somewhere."""
        import inspect

        sig = inspect.signature(ct.apply_template)
        assert "force_caps" in sig.parameters
