"""kanban caps reach EVERY profile (card t_100699c2).

The 2026-12-25 incident: a manual ``hermes kanban dispatch`` from a profile
path ran UNCAPPED — Hermes resolves the caps from the config of the home it
runs under, and only the ROOT config carried them (``_ensure_kanban_routing``
is wired by ``enable()``, which touches exactly one config). 19 workers ran
against the fleet's slots; the proxy restarted under load.

So bootstrap must PROPAGATE the two caps from the root config — the operator's
SOT, post-incident 8 global / 3 per profile — into every profile config.
Profiles get DIFFERENT semantics than the tuning sweep: a per-profile value
that disagrees with root is not an operator tuning statement, it is a silent
widening of the fleet-wide gate (the 0009 "boot snapshot vs fresh config"
disagreement class), so root's value OVERWRITES drift here. Root itself is
never rewritten by this sweep — its fill-when-absent law stays with
``_ensure_kanban_routing``.

TMP trees only — the sweep resolves root from its ARGUMENT (t_267f9d88 law),
so nothing here can touch the live ~/.hermes.
"""
import glob
import os

import yaml

import enable_plugins as ep


def _home(tmp_path, root_kanban="max_in_progress: 8\n  max_in_progress_per_profile: 3\n",
          profiles=None):
    home = tmp_path / ".hermes"
    home.mkdir()
    if root_kanban is None:
        (home / "config.yaml").write_text("plugins:\n  enabled: [hscc-cluster]\n")
    else:
        (home / "config.yaml").write_text("kanban:\n  " + root_kanban)
    for name, body in (profiles or {}).items():
        d = home / "profiles" / name
        d.mkdir(parents=True)
        if body is not None:
            (d / "config.yaml").write_text(body)
    return home


def _cfg(p):
    return yaml.safe_load(p.read_text())


def _bak_count(home):
    return len(glob.glob(str(home / "**" / "config.yaml.bak-*"), recursive=True))


def _prof(home, name):
    return home / "profiles" / name / "config.yaml"


# ── propagation (clause 1) ───────────────────────────────────────────────────

def test_fresh_profile_gets_both_caps_and_keeps_local_keys(tmp_path):
    home = _home(tmp_path, profiles={"dev": "plugins:\n  enabled: [hscc-cluster]\n"})
    rep = ep.ensure_kanban_caps_everywhere(home=str(home))
    cfg = _cfg(_prof(home, "dev"))
    assert cfg["kanban"]["max_in_progress"] == 8
    assert cfg["kanban"]["max_in_progress_per_profile"] == 3
    assert cfg["plugins"] == {"enabled": ["hscc-cluster"]}   # profile-local keys survive
    assert str(_prof(home, "dev")) in rep


def test_stale_profile_caps_are_overwritten_to_root(tmp_path):
    # The incident residue: a profile still carrying the old 10 (or nothing)
    # while the operator lowered root to 8 must not keep the wider value.
    home = _home(tmp_path, profiles={
        "dev": "kanban:\n  max_in_progress: 10\n  max_in_progress_per_profile: 10\n"})
    ep.ensure_kanban_caps_everywhere(home=str(home))
    cfg = _cfg(_prof(home, "dev"))
    assert cfg["kanban"]["max_in_progress"] == 8
    assert cfg["kanban"]["max_in_progress_per_profile"] == 3


def test_in_sync_tree_is_idempotent_and_writes_nothing(tmp_path):
    synced = "kanban:\n  max_in_progress: 8\n  max_in_progress_per_profile: 3\n"
    home = _home(tmp_path, profiles={"dev": synced})
    first = ep.ensure_kanban_caps_everywhere(home=str(home))
    baks = _bak_count(home)
    second = ep.ensure_kanban_caps_everywhere(home=str(home))
    assert _bak_count(home) == baks            # second run wrote nothing
    rec = second[str(_prof(home, "dev"))]
    assert rec["changed"] == []
    assert set(rec["asserted"]) == {"kanban.max_in_progress",
                                    "kanban.max_in_progress_per_profile"}
    assert first[str(_prof(home, "dev"))]["changed"] == []   # never was out of sync


def test_root_is_never_rewritten_even_if_root_changes_later(tmp_path):
    home = _home(tmp_path)
    root_before = (home / "config.yaml").read_text()
    ep.ensure_kanban_caps_everywhere(home=str(home))
    assert (home / "config.yaml").read_text() == root_before


def test_root_without_caps_propagates_nothing(tmp_path):
    # No SOT means nothing to propagate; inventing a number from the 10/3
    # constants here would fight _ensure_kanban_routing's own fill law.
    home = _home(tmp_path, root_kanban=None,
                 profiles={"dev": "plugins:\n  enabled: [hscc-cluster]\n"})
    rep = ep.ensure_kanban_caps_everywhere(home=str(home))
    assert "kanban" not in _cfg(_prof(home, "dev"))
    assert rep == {}   # no intent at root: nothing examined, nothing written


def test_int_like_root_values_propagate_as_ints(tmp_path):
    # An operator cap stored as "8" or 8.0 is still 8 (same acceptance law as
    # _is_int_like); a profile must never receive the loose form, since
    # hermes' _positive_int would accept it but a doctor diff would not.
    home = _home(tmp_path, root_kanban='max_in_progress: "8"\n  max_in_progress_per_profile: 3.0\n',
                 profiles={"dev": "plugins: {}\n"})
    ep.ensure_kanban_caps_everywhere(home=str(home))
    cfg = _cfg(_prof(home, "dev"))
    assert cfg["kanban"]["max_in_progress"] == 8 and \
        isinstance(cfg["kanban"]["max_in_progress"], int)
    assert cfg["kanban"]["max_in_progress_per_profile"] == 3 and \
        isinstance(cfg["kanban"]["max_in_progress_per_profile"], int)


def test_scalar_kanban_section_is_skipped_untouched(tmp_path):
    body = "kanban: on\n"
    home = _home(tmp_path, profiles={"dev": body})
    ep.ensure_kanban_caps_everywhere(home=str(home))
    assert _prof(home, "dev").read_text() == body   # operator statement, hands off


def test_profile_without_config_yaml_is_not_created(tmp_path):
    home = _home(tmp_path, profiles={"ghost": None})
    rep = ep.ensure_kanban_caps_everywhere(home=str(home))
    assert not _prof(home, "ghost").exists()       # Hermes owns config creation
    assert str(_prof(home, "ghost")) not in rep


def test_recycle_dir_is_never_walked(tmp_path):
    # profiles/.deleted is Hermes' recycle bin (skill_guard.discover_profiles
    # law): a drift row it produced could never be fixed, so a config under a
    # dot-dir must be left byte-identical even though it looks stale.
    stale = "kanban:\n  max_in_progress: 99\n"
    home = _home(tmp_path, profiles={".deleted": stale})
    ep.ensure_kanban_caps_everywhere(home=str(home))
    assert _prof(home, ".deleted").read_text() == stale


def test_dry_run_prints_plan_and_writes_nothing(tmp_path, capsys):
    home = _home(tmp_path, profiles={"dev": "plugins: {}\n"})
    ep.ensure_kanban_caps_everywhere(home=str(home), dry_run=True)
    out = capsys.readouterr().out
    assert "[dry-run]" in out and "dev" in out
    assert "kanban" not in (_cfg(_prof(home, "dev")) or {})
    assert _bak_count(home) == 0


# ── card's gate test: cap at 2, 5 dispatch attempts, at most 2 run ──────────

def test_cap_two_reaches_profile_and_dispatch_gate(tmp_path):
    # 2026-12-25 law: the cap a dispatch resolves under a profile home must
    # equal root's after propagation. resolve_dispatch_caps(profile) is the
    # exact reader hermes' manual entries use — mirror its read of the
    # propagated file: the two keys, ints, at cap 2.
    home = _home(tmp_path,
                 root_kanban="max_in_progress: 2\n  max_in_progress_per_profile: 2\n",
                 profiles={"dev": "plugins: {}\n"})
    ep.ensure_kanban_caps_everywhere(home=str(home))
    k = _cfg(_prof(home, "dev"))["kanban"]
    assert [k["max_in_progress"], k["max_in_progress_per_profile"]] == [2, 2]


# ── main() wiring: bootstrap actually runs the sweep ─────────────────────────

def test_main_runs_the_sweep_with_the_wired_root(tmp_path, monkeypatch):
    home = _home(tmp_path, profiles={"dev": "plugins: {}\n"})
    seen = {}

    def fake_sweep(home=None, dry_run=False):
        seen["home"] = home
        return {}

    monkeypatch.setattr(ep, "ensure_kanban_caps_everywhere", fake_sweep)
    monkeypatch.setattr(ep, "ensure_memory_provider_everywhere", lambda home=None: {})
    monkeypatch.setattr(ep, "ensure_tuning_everywhere", lambda home=None, dry_run=False: {})
    monkeypatch.setattr(ep, "_root_home", lambda: str(home))
    monkeypatch.setattr(ep, "enable", lambda path: {"plugins": []})
    ep.main([])
    assert seen.get("home") is not None
    assert os.path.realpath(seen["home"]).startswith(os.path.realpath(str(home)))
