"""t_c9c9addf (PLAYBOOK 03) — the four facts about a PLAYBOOK.md, one reader.

The card's TESTS clause is "each of the four findings, and a clean file":
missing, over 8 KB, 'fill in' count, days-since-change — each pinned alone,
plus a clean playbook that must raise NOTHING. Everything runs under a tmp
HERMES_HOME and a tmp registry; no test reads or writes ``~/.hermes`` or
``~/.flightdeck``.

The fleet sweep (doctor_check) is pinned here too — the doctor row in
hscc-bootstrap only adapts this verdict, so wording/thresholds live here.
"""

import os

import pytest

import playbook_status as ps


def _seed(tmp_path, profile="myproj-orch", text="# playbook\nfill in\n",
          mtime=None):
    home = tmp_path / "profiles" / profile
    home.mkdir(parents=True)
    path = home / "PLAYBOOK.md"
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return str(path)


# --------------------------------------------------------------------------- #
# clean file — the positive control
# --------------------------------------------------------------------------- #

def test_clean_playbook_has_no_findings(tmp_path):
    path = _seed(tmp_path, text="# filled playbook\n- Repo: x\n")
    facts = ps.check_playbook(path)
    assert facts["findings"] == []
    assert facts == {
        "path": path, "missing": False, "oversize": False, "fill_in": 0,
        "stale": False, "days": 0, "findings": [], "size_bytes": len(
            "# filled playbook\n- Repo: x\n".encode()),
    }


# --------------------------------------------------------------------------- #
# finding 1 — missing
# --------------------------------------------------------------------------- #

def test_missing_file_is_a_finding(tmp_path):
    facts = ps.check_playbook(str(tmp_path / "nope" / "PLAYBOOK.md"))
    assert facts["missing"] is True
    assert facts["findings"] == ["missing"]
    # Nothing to measure — None, never a fake 0.
    assert facts["size_bytes"] is None and facts["days"] is None


# --------------------------------------------------------------------------- #
# finding 2 — over 8 KB
# --------------------------------------------------------------------------- #

def test_over_8k_is_a_finding(tmp_path):
    path = _seed(tmp_path, text="x" * (ps.SIZE_LIMIT_BYTES + 1))
    facts = ps.check_playbook(path)
    assert facts["oversize"] is True
    assert any("over" in f for f in facts["findings"])
    # At the limit is still clean: the brief says UNDER 8 KB, the check bites
    # the first byte over it.
    at_limit = _seed(tmp_path, profile="at-limit-orch",
                     text="x" * ps.SIZE_LIMIT_BYTES)
    assert ps.check_playbook(at_limit)["oversize"] is False


# --------------------------------------------------------------------------- #
# finding 3 — 'fill in' left
# --------------------------------------------------------------------------- #

def test_fill_in_count_is_reported(tmp_path):
    path = _seed(tmp_path, text="a fill in b fill in\nc Fill in fill in\n")
    facts = ps.check_playbook(path)
    assert facts["fill_in"] == 3          # case-sensitive token
    assert any("3 'fill in' left" == f for f in facts["findings"])


# --------------------------------------------------------------------------- #
# finding 4 — days since last change
# --------------------------------------------------------------------------- #

def test_stale_days_since_change(tmp_path):
    import time
    old = time.time() - 45 * 86400
    path = _seed(tmp_path, text="# done\n", mtime=old)
    facts = ps.check_playbook(path)
    assert facts["days"] == 45
    assert facts["stale"] is True
    assert facts["findings"] == ["unchanged for 45 d"]
    # One day under the threshold is not stale.
    fresh = _seed(tmp_path, profile="fresh-orch", text="# done\n",
                  mtime=time.time() - (ps.STALE_DAYS - 1) * 86400)
    early = ps.check_playbook(fresh)
    assert early["stale"] is False and early["findings"] == []


# --------------------------------------------------------------------------- #
# path resolution — the ONE ladder
# --------------------------------------------------------------------------- #

def test_playbook_path_walks_the_profile_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "p-orch"))
    # A PROFILE-scoped home resolves to the ROOT's profiles tree, not the
    # caller's own home (the same rung PB-1's writer walks).
    got = ps.playbook_path("myproj-orch", env={
        "HERMES_HOME": str(tmp_path / "profiles" / "p-orch")})
    assert got == str(tmp_path / "profiles" / "myproj-orch" / "PLAYBOOK.md")


# --------------------------------------------------------------------------- #
# doctor_check — fleet posture (WARN-only, never raises, never fatal)
# --------------------------------------------------------------------------- #

def _fleet(tmp_path, rows, main=True):
    """registry.yaml + profiles for [(name, text_or_None)]; main=True seeds
    the main orchestrator's own playbook (profile 'general' — no
    main-orchestrator.json stored, so the default name)."""
    reg = tmp_path / "registry.yaml"
    lines = ["projects:\n"]
    for name, _ in rows:
        lines.append(f"  - name: {name}\n    board: {name}\n")
    reg.write_text("".join(lines), encoding="utf-8")
    env = {"HERMES_HOME": str(tmp_path)}
    if main:
        _seed(tmp_path, profile="general", text="# main playbook\n")
    for name, text in rows:
        if text is not None:
            _seed(tmp_path, profile=f"{name}-orch", text=text)
    return str(reg), env


def test_doctor_green_fleet_is_ok(tmp_path):
    reg, env = _fleet(tmp_path, [("alpha", "# full playbook\n")])
    res = ps.doctor_check(registry_path=reg, env=env,
                          hscc_dir=str(tmp_path / "hscc"))
    assert res["ok"] is True and res["fatal"] is False
    assert res["detail"] == "2 playbook(s) present, filled, current"


def test_doctor_warns_per_finding_never_fatal(tmp_path):
    reg, env = _fleet(tmp_path, [("gone", None), ("full", "# done\n")],
                      main=False)
    res = ps.doctor_check(registry_path=reg, env=env,
                          hscc_dir=str(tmp_path / "hscc"))
    assert res["ok"] is False and res["fatal"] is False
    assert "gone: missing" in res["detail"]


def test_doctor_unreadable_registry_is_unverified_not_clean(tmp_path):
    res = ps.doctor_check(registry_path=str(tmp_path / "broken.yaml"),
                          env={"HERMES_HOME": str(tmp_path)},
                          hscc_dir=str(tmp_path / "hscc"))
    # An EMPTY/absent registry is not "unreadable" — it lists no projects,
    # so only the main orchestrator is checked (and it is missing -> WARN).
    assert res["ok"] is False and res["fatal"] is False
    res2 = ps.doctor_check(registry_path=_bad_yaml(tmp_path),
                           env={"HERMES_HOME": str(tmp_path)},
                           hscc_dir=str(tmp_path / "hscc"))
    assert res2["ok"] is False and res2["fatal"] is False
    assert res2["detail"].startswith("UNVERIFIED")


def _bad_yaml(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("\t: [unclosed\n", encoding="utf-8")
    return str(p)
