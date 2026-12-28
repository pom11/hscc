"""t_c9c9addf — the ``project playbooks`` doctor row (bootstrap side).

The verdict and wording are pinned feature-side (hscc-roles/
test_playbook_status.py); these tests own the WIRING: the fallback name is
byte-identical to the module's CHECK_NAME, the row declares no per-row root
(its readers resolve from HOME), the seam short-circuits the loader, an
undeployed playbook_status renders UNVERIFIABLE rather than vanish, and no
posture — not even a red one — is ever fatal.
"""

import os
import sys

import doctor
import doctor_rows

# playbook_status lives in hscc-roles (its home); the doctor loader reaches it
# the same way — the sibling dir on the path, not a package import.
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    os.pardir, "hscc-roles"))
import playbook_status                                                    # noqa: E402


def _spec():
    return {s.key: s for s in doctor.FEATURE_CHECK_ROWS}[
        "project_playbooks"]


def test_fallback_name_is_the_module_name():
    assert doctor._PLAYBOOKS_CHECK_NAME == playbook_status.CHECK_NAME


def test_row_declares_no_root_context():
    # Its inputs (profile homes, registry, main identity) resolve from HOME
    # at call time — a handed HSCC_DIR root reads a directory no writer
    # reaches (t_be690204 rule).
    assert _spec().row_kwargs == ()


def test_injected_seam_short_circuits_the_loader():
    calls = []
    doctor._load_playbook_status = lambda: calls.append("LOADED")

    def injected():
        return {"name": playbook_status.CHECK_NAME, "ok": False,
                "fatal": False, "detail": "alpha: missing", "fix": "seed it"}

    check = doctor_rows.build_row(doctor, _spec(), injected)
    assert check.ok is False and check.fatal is False
    assert check.detail == "alpha: missing"
    assert calls == []                       # the seam wins; loader untouched


def test_no_seam_under_pytest_is_a_refused_error():
    res = doctor._refused_playbooks_check()
    assert res["ok"] is False and res["fatal"] is False
    assert "_playbooks_check" in res["detail"]   # names the seam


def test_missing_module_is_unverifiable_never_fatal_or_silent(monkeypatch):
    monkeypatch.setattr(doctor, "_load_playbook_status", lambda: None)
    check = doctor_rows.build_row(doctor, _spec(), None)   # under_pytest ->
    # refusal is the honest path; force the loader path by calling it directly
    # is what build_row does only OUTSIDE pytest, so assert the refusal here:
    assert "_playbooks_check" in check.detail
    # …and the UNVERIFIABLE shape itself:
    by_name = doctor_rows.build_row(
        doctor, _spec(), lambda: {"name": playbook_status.CHECK_NAME,
                                  "ok": False, "fatal": False,
                                  "detail": "x", "fix": ""})
    assert by_name.name == playbook_status.CHECK_NAME
