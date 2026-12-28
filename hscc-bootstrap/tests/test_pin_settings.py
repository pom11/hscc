"""The `Install: pin Hermes settings` stage (card t_1f93c813, hscc 2.23.0).

v1.1.0 flipped four default behaviors that are WRONG for an unattended fleet,
and a key that is simply ABSENT from config.yaml means "silently inherit the
new default". The measurements this stage pins against are from a pristine
v1.1.0 tree (hermes_cli/config_defaults.py at tag v1.1.0):

  display.prompt_suggestions  default True  -> we pin False (extra model call per reply)
  plugins.auto_apply          default True  -> we pin False (our plugins are pinned by hscc)
  cron.proactive              default True  -> we pin False (cron only runs what we ask)
  goals.max_turns             default 250   -> we pin 20    (HF-01 row 4: the fleet
                                                          KEEPS 20; pinned so no
                                                          upstream default moves it)

The law these tests hold:

  * after a run, every EXISTING config carries each key EXPLICITLY with the
    pinned value — that is the whole point of the stage ("never inherit");
  * an operator-set value is never clobbered (present key wins, even if it
    equals the old default or contradicts our pin);
  * a re-run writes nothing (no drift, no fresh .bak per bootstrap);
  * a config.yaml that does not exist yet is Hermes' to create — the stage
    reports NOT WIRED instead of fabricating one (same posture as
    enable_plugins' config-wiring stage);
  * the sweep is driven ONLY by the explicit --home argument; a worker's
    profile-scoped HERMES_HOME must never reach the live tree (t_267f9d88 class);
  * bootstrap.sh hosts the stage, delegates to the module (never reimplements),
    plans nothing in dry-run, and fails loud-but-non-fatal.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent.parent
BOOTSTRAP = REPO / "hscc-bootstrap" / "bootstrap.sh"
SRC = BOOTSTRAP.read_text()

import pin_settings

STAGE = "Install: pin Hermes settings"

_sentinel = object()


def _mk_home(tmp_path, root_cfg=_sentinel, profiles=None):
    """Build a throwaway Hermes home. ``root_cfg=None`` means: no config.yaml."""
    home = tmp_path / "hermes"
    home.mkdir()
    if root_cfg is not _sentinel:
        _write_cfg(home / "config.yaml", root_cfg)
    for name, cfg in (profiles or {}).items():
        pdir = home / "profiles" / name
        pdir.mkdir(parents=True)
        if cfg is not _sentinel:
            _write_cfg(pdir / "config.yaml", cfg)
    return home


def _write_cfg(path, cfg):
    if cfg is _sentinel or cfg is None:
        return                           # no config.yaml at all
    if isinstance(cfg, str):
        path.write_text(cfg, encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def _read_cfg(path):
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _bak_count(d):
    return sum(1 for p in Path(d).iterdir() if ".bak-" in p.name)


# ── the pinned values themselves (pristine v1.1.0 measurement) ──────────────

def test_pinned_table_is_exactly_the_four_keys():
    assert pin_settings.PINNED == {
        "display.prompt_suggestions": False,
        "plugins.auto_apply": False,
        "cron.proactive": False,
        "goals.max_turns": 20,
        "delegation.max_tasks_per_call": 0,
        "compression.prepare_ahead": True,
        "lsp.enabled": False,
    }


# ── dynamic: the write itself ───────────────────────────────────────────────

def test_absent_keys_are_written_explicitly(tmp_path):
    home = _mk_home(tmp_path, {"model": {"default": "worker-model"}})
    pin_settings.sweep(home=str(home))
    cfg = _read_cfg(home / "config.yaml")
    assert cfg["display"]["prompt_suggestions"] is False
    assert cfg["plugins"]["auto_apply"] is False
    assert cfg["cron"]["proactive"] is False
    assert cfg["goals"]["max_turns"] == 20
    # nothing else touched
    assert cfg["model"] == {"default": "worker-model"}


def test_operator_value_is_never_clobbered(tmp_path):
    home = _mk_home(
        tmp_path,
        "display:\n  prompt_suggestions: true\n  bell_on_complete: true\n"
        "goals:\n  max_turns: 100\n",
    )
    pin_settings.sweep(home=str(home))
    cfg = _read_cfg(home / "config.yaml")
    assert cfg["display"]["prompt_suggestions"] is True   # operator kept
    assert cfg["display"]["bell_on_complete"] is True      # sibling kept
    assert cfg["goals"]["max_turns"] == 100                # operator kept
    assert cfg["plugins"]["auto_apply"] is False           # absent -> pinned
    assert cfg["cron"]["proactive"] is False               # absent -> pinned


def test_rerun_is_a_noop(tmp_path):
    home = _mk_home(tmp_path, {})
    changed1 = pin_settings.sweep(home=str(home))
    assert changed1, "first run must report the four writes"
    text = (home / "config.yaml").read_text(encoding="utf-8")
    changed2 = pin_settings.sweep(home=str(home))
    assert changed2 == {}
    assert (home / "config.yaml").read_text(encoding="utf-8") == text


def test_missing_config_is_not_created(tmp_path, capsys):
    home = _mk_home(tmp_path, None)
    rc = pin_settings.main(["--home", str(home)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "NOT WIRED" in out
    assert not (home / "config.yaml").exists()


def test_profile_tree_is_swept(tmp_path):
    home = _mk_home(
        tmp_path,
        {},
        profiles={"worker": {"plugins": {"enabled": ["hscc-cluster"]}},
                  "orch": None},  # fresh profile: no config yet
    )
    pin_settings.sweep(home=str(home))
    root = _read_cfg(home / "config.yaml")
    worker = _read_cfg(home / "profiles" / "worker" / "config.yaml")
    assert root["cron"]["proactive"] is False
    assert worker["cron"]["proactive"] is False
    # an existing section (plugins.enabled) is preserved, auto_apply added
    assert worker["plugins"]["enabled"] == ["hscc-cluster"]
    assert worker["plugins"]["auto_apply"] is False
    # a profile WITHOUT a config stays without one (Hermes owns fresh homes)
    assert not (home / "profiles" / "orch" / "config.yaml").exists()


def test_sweep_never_reads_ambient_hermes_home(tmp_path, monkeypatch):
    # The t_267f9d88 class: a dispatched worker exports a profile-scoped
    # HERMES_HOME; an env-derived sweep would rewrite the live tree from a
    # test. The home argument must win outright.
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _write_cfg(decoy / "config.yaml", {})
    monkeypatch.setenv("HERMES_HOME", str(decoy))
    home = _mk_home(tmp_path, {})
    pin_settings.sweep(home=str(home))
    decoy_cfg = _read_cfg(decoy / "config.yaml")
    assert decoy_cfg == {}, "ambient HERMES_HOME must not be written"
    assert _read_cfg(home / "config.yaml")["goals"]["max_turns"] == 20


def test_backup_written_once_before_first_change(tmp_path):
    home = _mk_home(tmp_path, {})
    assert _bak_count(home) == 0
    pin_settings.sweep(home=str(home))
    assert _bak_count(home) == 1, "one .bak-<stamp> before the first real write"


def test_cli_reports_and_exits_zero(tmp_path):
    home = _mk_home(tmp_path, {})
    r = subprocess.run(
        [sys.executable, str(REPO / "hscc-bootstrap" / "pin_settings.py"),
         "--home", str(home)],
        capture_output=True, text=True, env={**os.environ, "HERMES_HOME": str(home)},
    )
    assert r.returncode == 0, r.stderr
    for key in ("display.prompt_suggestions", "plugins.auto_apply",
                "cron.proactive", "goals.max_turns"):
        assert key in r.stdout


# ── static: the bootstrap.sh stage ──────────────────────────────────────────

def _stage_body():
    m = re.search(rf'hdr "{re.escape(STAGE)}.*?\n(hdr ")', SRC, re.S)
    assert m, f"the '{STAGE}' stage is absent or not terminated by the next header"
    return m.group(0)


def test_stage_exists_and_delegates():
    body = _stage_body()
    assert "pin_settings.py" in body
    assert "$DRY_RUN" in body, "dry-run must PLAN, never write"
    assert "die " not in body, "settings pin is non-fatal: warn, never die"


def test_stage_advertises_the_four_pins():
    # An operator reading bootstrap --stage output (or a dry run) must be able
    # to see WHICH defaults are being forced, without opening the module.
    body = _stage_body()
    for key in ("display.prompt_suggestions=false", "plugins.auto_apply=false",
                "cron.proactive=false", "goals.max_turns=20",
                "delegation.max_tasks_per_call=0",
                "compression.prepare_ahead=true", "lsp.enabled=false"):
        assert key in body, f"{key} missing from the stage's plan line"


# ── the one-time goals stamp correction (PR #1144 review, 2.24.0) ────────────

def test_goals_stamp_250_becomes_20_once(tmp_path):
    """2.23.0 wrote 250 into homes that had NO value; EXACTLY that stamp
    converts to the fleet value, is reported, and gets a backup as today."""
    home = _mk_home(tmp_path,
                    root_cfg={"goals": {"max_turns": 250}},
                    profiles={"worker": {"goals": {"max_turns": 250}}})
    results = pin_settings.sweep(home)
    assert len(results) == 2
    for added in results.values():
        # the other six PINNED keys are absent here too and fill as today;
        # the marker is what the correction must add on top
        assert "goals.max_turns (250->20)" in added
        assert "goals.max_turns" not in added       # never filled AND converted
    assert _read_cfg(home / "config.yaml")["goals"]["max_turns"] == 20
    assert _read_cfg(home / "profiles" / "worker" / "config.yaml")["goals"]["max_turns"] == 20
    assert _bak_count(home / "profiles" / "worker") == 1   # backed up as today


def test_goals_other_numbers_stay(tmp_path):
    """60 from a trial, 20 already, 250 authored as TEXT — all operator
    statements: hands off. Only the numeric 250 stamp converts."""
    home = _mk_home(
        tmp_path,
        root_cfg=None,
        profiles={"trial60": {"goals": {"max_turns": 60}},
                  "done": {"goals": {"max_turns": 20}},
                  "text": {"goals": {"max_turns": "250"}}})
    results = pin_settings.sweep(home)   # the other six pins fill (absent);
    for added in results.values():      # goals keys must NOT be touched
        assert not any(a.startswith("goals.max_turns") for a in added)
    for name, want in (("trial60", 60), ("done", 20), ("text", "250")):
        assert _read_cfg(home / "profiles" / name / "config.yaml")["goals"]["max_turns"] == want


def test_goals_absent_still_gets_20(tmp_path):
    """The fill-when-absent law is untouched by the correction: a goals
    section WITHOUT the key (or no section at all) receives 20 as a pin."""
    home = _mk_home(tmp_path,
                    root_cfg={"goals": {"other": 1}, "display": {}},
                    profiles={"fresh": {}})
    results = pin_settings.sweep(home)
    by_str = {str(k): v for k, v in results.items()}   # sweep keys are str paths
    assert "goals.max_turns" in by_str[str(home / "config.yaml")]
    assert "goals.max_turns" in by_str[str(home / "profiles" / "fresh" / "config.yaml")]
    assert _read_cfg(home / "config.yaml")["goals"]["max_turns"] == 20


def test_goals_correction_second_run_changes_nothing(tmp_path):
    home = _mk_home(tmp_path, root_cfg={"goals": {"max_turns": 250}})
    assert len(pin_settings.sweep(home)) == 1
    before = (home / "config.yaml").read_text(encoding="utf-8")
    baks = _bak_count(home)
    assert pin_settings.sweep(home) == {}          # steady state: nothing to do
    assert (home / "config.yaml").read_text(encoding="utf-8") == before
    assert _bak_count(home) == baks                # no fresh .bak per bootstrap
