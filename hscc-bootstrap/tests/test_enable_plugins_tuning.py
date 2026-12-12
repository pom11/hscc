"""1.0.2 tuning assert in the bootstrap step (card t_499a6f0c).

Covers ensure_tuning_everywhere / _ensure_tuning on a TMP tree only — never
the live ~/.hermes. Fixture shapes mirror the fleet reality measured this
card: root + tuned profiles already carry all keys (the asserted steady
state), a fresh profile has NO compression/delegation/skills sections (the
fill case; --clone-from seeds and repaired configs land here too), and a
stricter hand-set value is an operator statement that must stay
byte-identical. kanban.worker_log_rotate_bytes is ROOT-ONLY (8 MiB).
"""
import glob
import os
import os.path

import yaml

import enable_plugins as ep

TUNED = ("compression:\n  idle_compact_after_seconds: 3600\n"
         "  prepare_ahead: true\n  max_attempts: 6\n"
         "  proactive_prune_tokens: 64000\n"
         "delegation:\n  auto_resume: true\n  max_iterations: 50\n"
         "skills:\n  index_desc_limit: 200\n")

CONFIGS = {
    # root: tuned (the 7 shared keys) + the root-only kanban knob
    "config.yaml": "# keep me: an operator comment\n" + TUNED +
                   "kanban:\n  worker_log_rotate_bytes: 8388608\n",
    # a tuned profile — the asserted steady state
    "tuned": TUNED,
    # a fresh profile — no sections at all (fill-everything case)
    "fresh": "plugins:\n  enabled: [hscc-cluster]\n",
    # stricter operator values — every one must survive byte-identical
    "strict": "compression:\n  idle_compact_after_seconds: 600\n"
              "  prepare_ahead: false\n  max_attempts: 2\n"
              "  proactive_prune_tokens: 1024\n"
              "delegation:\n  auto_resume: false\n  max_iterations: 5\n"
              "skills:\n  index_desc_limit: 80\n",
    # explicit null — a hole, not a statement — gets the fleet value
    "nullhole": "compression:\n  max_attempts: null\n"
                "delegation:\n  auto_resume: null\n",
    # type-different explicit values — statements, hands off
    "typed": "delegation:\n  max_iterations: 50.0\n"
             "compression:\n  prepare_ahead: 1\n",
    # non-mapping section — cannot edit safely, skip with reason
    "scalar": "compression: on\n",
}


def _home(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(CONFIGS["config.yaml"])
    prof = home / "profiles"
    for name, body in CONFIGS.items():
        if name == "config.yaml":
            continue
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(body)
    return home


def _rel(home, report):
    return {os.path.relpath(p, str(home)): r for p, r in report.items()}


def _bak_count(home):
    return len(glob.glob(str(home / "**" / "config.yaml.bak-*"),
                         recursive=True))


def test_fresh_profile_gets_seven_root_gets_eight(tmp_path):
    home = _home(tmp_path)
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home)))

    fresh = yaml.safe_load(
        (home / "profiles" / "fresh" / "config.yaml").read_text())
    assert set(fresh["compression"]) == {
        "idle_compact_after_seconds", "prepare_ahead", "max_attempts",
        "proactive_prune_tokens"}
    assert fresh["compression"]["proactive_prune_tokens"] == 64000
    assert fresh["delegation"]["max_iterations"] == 50   # profiles do NOT
    #                                                        inherit root's
    assert fresh["skills"]["index_desc_limit"] == 200
    assert "kanban" not in fresh, "root-only knob must not reach a profile"
    assert rep[os.path.join("profiles", "fresh", "config.yaml")]["changed"] == [
        "compression.idle_compact_after_seconds", "compression.prepare_ahead",
        "compression.max_attempts", "compression.proactive_prune_tokens",
        "delegation.auto_resume", "delegation.max_iterations",
        "skills.index_desc_limit"]

    root = yaml.safe_load((home / "config.yaml").read_text())
    assert root["kanban"]["worker_log_rotate_bytes"] == 8 * 1024 * 1024
    # the tuned root had zero holes: report says changed=[] everywhere but
    # the fresh profile, and the operator comment survived the untouched file
    assert rep["config.yaml"]["changed"] == []
    assert (home / "config.yaml").read_text() == CONFIGS["config.yaml"], \
        "a fully-tuned file is never rewritten"


def test_explicit_stricter_values_untouched(tmp_path):
    home = _home(tmp_path)
    path = home / "profiles" / "strict" / "config.yaml"
    before = path.read_bytes()
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home)))
    assert path.read_bytes() == before, "stricter values must be byte-stable"
    r = rep[os.path.join("profiles", "strict", "config.yaml")]
    assert r["changed"] == []
    assert r["asserted"] == []
    assert len(r["skipped"]) == 7          # every shared key is stricter
    assert "compression.max_attempts=2" in r["skipped"]


def test_null_filled_types_skipped(tmp_path):
    home = _home(tmp_path)
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home)))
    null = yaml.safe_load(
        (home / "profiles" / "nullhole" / "config.yaml").read_text())
    assert null["compression"]["max_attempts"] == 6      # null is a hole
    assert null["delegation"]["auto_resume"] is True
    r_typed = rep[os.path.join("profiles", "typed", "config.yaml")]
    assert sorted(r_typed["skipped"]) == [
        "compression.prepare_ahead=1", "delegation.max_iterations=50.0"]
    typed = yaml.safe_load(
        (home / "profiles" / "typed" / "config.yaml").read_text())
    assert typed["delegation"]["max_iterations"] == 50.0   # float kept
    assert typed["compression"]["prepare_ahead"] == 1      # int kept
    assert typed["skills"]["index_desc_limit"] == 200      # other holes filled


def test_scalar_section_skipped_with_reason(tmp_path, capsys):
    home = _home(tmp_path)
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home)))
    r = rep[os.path.join("profiles", "scalar", "config.yaml")]
    assert len(r["skipped"]) == 4          # all four compression keys
    assert "not a mapping" in r["skipped"][0]
    # the fill happens for the OTHER sections, but the scalar section is
    # never edited: the ruamel/PyYAML round-trip must keep it verbatim
    cfg = yaml.safe_load(
        (home / "profiles" / "scalar" / "config.yaml").read_text())
    assert not isinstance(cfg["compression"], dict)   # still the scalar
    assert cfg["delegation"]["max_iterations"] == 50  # other keys filled
    err = capsys.readouterr().err
    assert "scalar" in err and "not a mapping" in err   # names profile + reason


def test_second_run_writes_nothing(tmp_path):
    home = _home(tmp_path)
    ep.ensure_tuning_everywhere(home=str(home))          # first pass fills
    baks = _bak_count(home)
    snapshots = {p: (home / p).read_bytes() for p in [
        "config.yaml",
        os.path.join("profiles", "fresh", "config.yaml"),
        os.path.join("profiles", "nullhole", "config.yaml")]}
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home)))
    assert all(not r["changed"] for r in rep.values())
    assert _bak_count(home) == baks, "second pass must not back up anything"
    for p, blob in snapshots.items():
        assert (home / p).read_bytes() == blob


def test_dry_run_plans_without_writing(tmp_path, capsys):
    home = _home(tmp_path)
    snapshots = {p: (home / p).read_bytes() for p in [
        "config.yaml",
        os.path.join("profiles", "fresh", "config.yaml"),
        os.path.join("profiles", "strict", "config.yaml")]}
    rep = _rel(home, ep.ensure_tuning_everywhere(home=str(home), dry_run=True))
    for p, blob in snapshots.items():
        assert (home / p).read_bytes() == blob
    assert _bak_count(home) == 0
    out = capsys.readouterr().out
    assert "would assert compression.idle_compact_after_seconds" in out
    assert rep[os.path.join("profiles", "strict", "config.yaml")]["changed"] == []


def test_main_dry_run_plans_both_sweeps(tmp_path, capsys):
    """main(--dry-run) plans memory AND tuning, writes nothing, exits 0."""
    home = _home(tmp_path)
    snap = (home / "profiles" / "fresh" / "config.yaml").read_bytes()
    assert ep.main(["--dry-run", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "[dry-run] tuning:" in out                     # the new plan line
    assert "[dry-run] would assert" in out or "would assert" in out
    assert (home / "profiles" / "fresh" / "config.yaml").read_bytes() == snap
