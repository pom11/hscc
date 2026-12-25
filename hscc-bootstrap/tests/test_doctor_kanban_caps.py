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
