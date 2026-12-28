"""Doctor row: kanban dispatch caps synced to every profile (card t_100699c2).

Feature-side leg — the row's verdict on fixture homes only (skill
hscc-doctor-row: tests exercise the feature module directly with tmp roots;
the seam inside run_doctor() is pinned in test_doctor_row_registry.py).

The posture this row exists to name: after 2026-12-25, a profile config
without ``kanban.max_in_progress`` is a dispatch entry with NO cap — so a
fleet that never ran the t_100699c2 bootstrap step must read RED here, by
design, naming every offender.
"""
import doctor_kanban_caps as dkc


def _home(tmp_path, root="kanban:\n  max_in_progress: 8\n  max_in_progress_per_profile: 3\n",
          profiles=None):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    if root is not None:
        (home / "config.yaml").write_text(root)
    for name, body in (profiles or {}).items():
        d = home / "profiles" / name
        d.mkdir(parents=True)
        if body is not None:
            (d / "config.yaml").write_text(body)
    return home


def _check(home):
    return dkc.doctor_check(hermes_home=str(home))


def test_synced_fleet_is_green(tmp_path):
    synced = ("kanban:\n  max_in_progress: 8\n  max_in_progress_per_profile: 3\n"
              "plugins:\n  enabled: [hscc-cluster]\n")
    r = _check(_home(tmp_path, profiles={"dev": synced, "ops": synced}))
    assert r["ok"] is True
    assert "2 profile(s)" in r["detail"]


def test_missing_caps_name_the_profile(tmp_path):
    r = _check(_home(tmp_path, profiles={
        "dev": "plugins: {}\n",
        "ops": "kanban:\n  max_in_progress: 8\n  max_in_progress_per_profile: 3\n"}))
    assert r["ok"] is False
    assert "dev: kanban.max_in_progress=missing" in r["detail"]
    assert "ops" not in r["detail"]           # only offenders are named
    assert r["fatal"] is False


def test_drifted_caps_are_named_with_both_sides(tmp_path):
    r = _check(_home(tmp_path, profiles={
        "dev": "kanban:\n  max_in_progress: 19\n  max_in_progress_per_profile: 3\n"}))
    assert r["ok"] is False
    assert "dev: kanban.max_in_progress=19 (root: 8)" in r["detail"]


def test_root_without_caps_names_the_incident_posture(tmp_path):
    r = _check(_home(tmp_path, root="plugins: {}\n", profiles={"dev": "plugins: {}\n"}))
    assert r["ok"] is False
    assert "uncapped" in r["detail"]


def test_no_root_config_is_red_not_crash(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    r = _check(home)
    assert r["ok"] is False and "no root config" in r["detail"]


def test_profile_without_config_declares_nothing(tmp_path):
    r = _check(_home(tmp_path, profiles={"ghost": None}))
    assert r["ok"] is True                     # absence of config is not drift
    assert "0 profile(s)" in r["detail"]


def test_recycle_dir_never_moves_the_verdict(tmp_path):
    # skill hscc-doctor-row: a finding under profiles/.deleted can never be
    # fixed, so it must not be a finding at all.
    r = _check(_home(tmp_path, profiles={".deleted": "plugins: {}\n"}))
    assert r["ok"] is True


def test_root_with_only_one_cap_only_checks_that_one(tmp_path):
    r = _check(_home(tmp_path,
                     root="kanban:\n  max_in_progress: 2\n",
                     profiles={"dev": "kanban:\n  max_in_progress: 2\n"}))
    assert r["ok"] is True


def test_refuses_inside_pytest_without_the_seam():
    # The fence: THIS module under pytest with no hermes_home must name the
    # seam and read nothing — never fall back to the operator's ~/.hermes.
    r = dkc.doctor_check()
    assert r["ok"] is False
    assert "refused" in r["detail"]
    assert "hermes_home" in r["fix"]


# ── t_598fae61: live-vs-last-set dimension ──────────────────────────────────
# WANTED 3: the row compares the LIVE root caps against the last values a
# governed run RESOLVED (caps-last-set.json, written by
# cluster_template._apply_caps_declaration) — NOT against the shipped
# template, which is a fresh-install start value and the exact comparison
# that produced the release-check false alarm (template 6/2 vs live 10/3
# is not drift; live 6/2 with last-set 10/3 IS).

import json


def _record(home, resolved, generated="2026-12-20T10:00:00+02:00"):
    (home / "caps-last-set.json").write_text(json.dumps(
        {"generated_at": generated, "resolved": resolved}))


def test_agreeing_record_stays_green_and_is_named(tmp_path):
    home = _home(tmp_path, profiles={})
    _record(home, {"max_in_progress": {"value": 8, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "env"}})
    r = _check(home)
    assert r["ok"] is True
    assert "record agrees" in r["detail"]


def test_no_record_is_green_and_says_so(tmp_path):
    r = _check(_home(tmp_path, profiles={}))
    assert r["ok"] is True
    assert "no caps-last-set record" in r["detail"]


def test_lowered_from_last_set_is_named_with_both_values(tmp_path):
    """THE posture: a governed run left 10/3, something later lowered the
    root to 6/2 (the release-check scenario, minus the template guesswork)."""
    home = _home(tmp_path,
                 root=("kanban:\n  max_in_progress: 6\n"
                       "  max_in_progress_per_profile: 2\n"),
                 profiles={})
    _record(home, {"max_in_progress": {"value": 10, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "kept existing"}})
    r = _check(home)
    assert r["ok"] is False and r["fatal"] is False
    assert "last set 10" in r["detail"] and "live 6" in r["detail"]
    assert "last set 3" in r["detail"]
    assert "HSCC_MAX_IN_PROGRESS" in r["fix"]


def test_raised_from_last_set_is_also_drift(tmp_path):
    """Any inequality: a hand-edit upward that no governed run sanctioned is
    just as unattributable as a silent lowering."""
    home = _home(tmp_path,
                 root="kanban:\n  max_in_progress: 12\n"
                      "  max_in_progress_per_profile: 3\n",
                 profiles={})
    _record(home, {"max_in_progress": {"value": 10, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "kept existing"}})
    r = _check(home)
    assert r["ok"] is False
    assert "max_in_progress: live 12, last set 10" in r["detail"]


def test_recorded_key_missing_live_is_drift(tmp_path):
    home = _home(tmp_path,
                 root="kanban:\n  max_in_progress_per_profile: 3\n",
                 profiles={})
    _record(home, {"max_in_progress": {"value": 10, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "kept existing"}})
    r = _check(home)
    assert r["ok"] is False
    assert "max_in_progress: live missing, last set 10" in r["detail"]


def test_corrupt_record_is_red_never_green(tmp_path):
    home = _home(tmp_path, profiles={})
    (home / "caps-last-set.json").write_text("{not json")
    r = _check(home)
    assert r["ok"] is False
    assert "caps-last-set.json" in r["detail"]


def test_unreadable_shape_is_red(tmp_path):
    home = _home(tmp_path, profiles={})
    (home / "caps-last-set.json").write_text(json.dumps([1, 2]))
    r = _check(home)
    assert r["ok"] is False and "caps-last-set.json" in r["detail"]


def test_foreign_keys_in_the_record_are_ignored(tmp_path):
    home = _home(tmp_path, profiles={})
    _record(home, {"max_in_progress": {"value": 8, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "kept existing"},
                   "whatever_next": {"value": 99, "source": "env"}})
    assert _check(home)["ok"] is True


def test_a_silent_record_entry_is_drift_too(tmp_path):
    """A recorded key that live no longer declares at all: the value was
    deleted, not just moved."""
    home = _home(tmp_path,
                 root="kanban:\n  max_in_progress: 8\n",
                 profiles={})
    _record(home, {"max_in_progress": {"value": 8, "source": "kept existing"},
                   "max_in_progress_per_profile": {"value": 3,
                                                   "source": "kept existing"}})
    r = _check(home)
    assert r["ok"] is False
    assert "max_in_progress_per_profile: live missing, last set 3" in r["detail"]


def test_one_root_isolation_a_sibling_record_never_moves_this_home(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _record(other, {"max_in_progress": {"value": 99, "source": "env"},
                    "max_in_progress_per_profile": {"value": 9,
                                                    "source": "env"}})
    home = _home(tmp_path, profiles={})
    r = _check(home)
    assert r["ok"] is True                     # asked-about home has NO record
    assert "no caps-last-set record" in r["detail"]
