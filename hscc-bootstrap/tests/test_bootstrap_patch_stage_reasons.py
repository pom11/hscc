"""RT-6b (t_51525ca7) — the patch stage's warnings must carry apply_patches.py's
own reason, and the two clean outcomes must read differently.

The old stage ran `--check 2>/dev/null` and answered every failure with one
either/or — "already patched, or upstream drifted" — so the warning was never
evidence (the script's own error text was discarded) and never specific
(post-RT-6 an already-patched checkout checks GREEN, so "already patched" is
no longer a possible failure reason). The stage now captures stderr to a temp
file and prints the reason verbatim, and the apply branch distinguishes
"applied N new" from "none missing, this checkout is current".

These tests run the EXACT extracted stage block in bash against a stub
apply_patches.py in a fabricated BOOT_DIR — hermetic: no real checkout, no
operator home, TMPDIR pinned to the test dir (mirrors
test_bootstrap_hermes_dir_ladder.py's extract-and-run pattern; the resolver
itself is pinned there, so it is stubbed to success here).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = (HERE.parent / "bootstrap.sh").read_text()

_HDR = 'hdr "Install: hermes/sparkrun patches"'


def _stage() -> str:
    start = SRC.index(_HDR)
    end = SRC.index('hdr "', start + len(_HDR))
    return SRC[start:end]


STAGE = _stage()


def _code_lines(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines()
                     if not ln.lstrip().startswith("#"))


def _run(tmp_path, scenarios):
    """Execute the extracted stage with a stub apply_patches.py.

    scenarios: {"check": {"rc", "out", "err"}, "apply": {...}} — the stub
    echoes the canned bytes on stdout/stderr and exits rc, per mode.
    Returns (rc, stdout, tmpdir).
    """
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "apply_patches.py").write_text(
        "import json, sys\n"
        f"DATA = json.loads({json.dumps(json.dumps(scenarios))})\n"
        "mode = 'check' if '--check' in sys.argv else 'apply'\n"
        "d = DATA[mode]\n"
        "sys.stdout.write(d.get('out', ''))\n"
        "sys.stderr.write(d.get('err', ''))\n"
        "sys.exit(d['rc'])\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    checkout = tmp_path / "checkout"

    env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
    env.update({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": str(home), "TMPDIR": str(tmpdir)})
    script = (
        "set -uo pipefail\n"
        'ok()   { echo "OK: $1"; }\n'
        'warn() { echo "WARN: $1"; }\n'
        "hdr()  { :; }\n"
        'plan() { echo "PLAN: $1"; }\n'
        "SKIP_PATCHES=false\nDRY_RUN=false\n"
        'resolve_hermes_dir() { HERMES_DIR="' + str(checkout) + '"; '
        'HERMES_DIR_FROM="stub"; return 0; }\n'
        f'PYBIN="{sys.executable}"\n'
        f'BOOT_DIR="{boot}"\n'
        + STAGE
    )
    p = subprocess.run(["bash", "-c", script], capture_output=True,
                       text=True, env=env, timeout=60)
    return p.returncode, p.stdout, tmpdir


_CHECK_DRIFT = {
    "check": {
        "rc": 1,
        "out": json.dumps({"ok": False, "set": "hermes", "mode": "check",
                           "patches": [
                               {"patch": "0001-a.patch", "applies": True,
                                "already": True},
                               {"patch": "0014-x.patch", "applies": False,
                                "error": "error: patch failed: agent/core.py:12"}]}),
        "err": "apply_patches: 0014-x.patch does not apply against current "
               "upstream: error: patch failed: agent/core.py:12\n",
    },
    # rc 0 + a loud sentinel: must NEVER run when --check gates it out.
    "apply": {"rc": 0, "out": '{"applied_count": 99}\n', "err": ""},
}

_OK_CHECK = {"rc": 0, "out": '{"ok": true, "set": "hermes", "mode": '
                             '"check", "patches": []}\n', "err": ""}


def test_drift_warn_names_the_patch_and_carries_git_error(tmp_path):
    rc, out, _ = _run(tmp_path, _CHECK_DRIFT)
    assert rc == 0, out  # non-fatal stage: it must not kill the installer
    assert "WARN: patches NOT applicable at" in out
    assert str(tmp_path / "checkout") in out          # names the checkout
    assert "0014-x.patch does not apply against current upstream" in out
    assert "error: patch failed: agent/core.py:12" in out  # git's own text
    assert "re-check by hand" in out
    # the retired either/or must not return, and the applied sibling is innocent
    assert "already patched, or upstream drifted" not in out
    assert "0001-a.patch" not in out
    # and the gated apply never ran
    assert "OK: hermes patches" not in out


def test_fault_warn_says_fault(tmp_path):
    scenarios = {
        "check": {"rc": 1,
                  "out": json.dumps({"ok": False, "set": "hermes",
                                     "error": "cannot read commit history of "
                                              "/x — refusing to judge 'already "
                                              "applied' blind (git log failed)"}),
                  "err": "apply_patches: fault: cannot read commit history of "
                         "/x — refusing to judge 'already applied' blind "
                         "(git log failed)\n"},
        "apply": {"rc": 0, "out": "", "err": ""},
    }
    _, out, _ = _run(tmp_path, scenarios)
    assert "fault: cannot read commit history" in out
    # a fault is not drift: no patch is (or could be) blamed
    assert "does not apply" not in out


def test_silent_check_reports_that_no_reason_was_given(tmp_path):
    """A script that fails with no stdout and no stderr gets an honest
    '(no reason)' line — the warn still never invents 'already patched'."""
    scenarios = {"check": {"rc": 1, "out": "", "err": ""},
                 "apply": {"rc": 0, "out": "", "err": ""}}
    _, out, _ = _run(tmp_path, scenarios)
    assert "WARN: patches NOT applicable at" in out
    assert "named no reason" in out
    assert "already patched" not in out


def test_current_checkout_is_reported_current_not_applied(tmp_path):
    scenarios = {
        "check": _OK_CHECK,
        # RT-6 apply over an already-patched tree: ok, zero NEW commits.
        "apply": {"rc": 0, "out": '{"ok": true, "set": "hermes", "mode": '
                                  '"apply", "applied_count": 0}\n', "err": ""},
    }
    _, out, tmpdir = _run(tmp_path, scenarios)
    assert "OK: hermes patches: none missing, this checkout is current" in out
    assert "OK: hermes patches applied" not in out   # nothing was applied
    assert "WARN" not in out
    assert list(tmpdir.iterdir()) == []             # stage cleaned its temps


def test_new_patches_are_reported_with_their_count(tmp_path):
    scenarios = {
        "check": _OK_CHECK,
        "apply": {"rc": 0, "out": '{"ok": true, "set": "hermes", "mode": '
                                  '"apply", "applied_count": 2}\n', "err": ""},
    }
    _, out, _ = _run(tmp_path, scenarios)
    assert "OK: hermes patches applied (2 new)" in out
    assert "this checkout is current" not in out    # a fresh patch landed —
    assert "none missing" not in out                # NOT the same report


def test_apply_failure_carries_its_reason_and_says_no_success(tmp_path):
    scenarios = {
        "check": _OK_CHECK,
        "apply": {"rc": 1,
                  "out": json.dumps({"ok": False, "mode": "apply",
                                     "applied_count": 0, "failed_on":
                                     "0002-y.patch"}),
                  "err": "apply_patches: 0002-y.patch failed to apply: "
                         "does not match index\n"},
    }
    _, out, _ = _run(tmp_path, scenarios)
    assert "WARN: hermes patch apply FAILED at" in out
    assert "0002-y.patch failed to apply" in out
    assert "does not match index" in out
    assert "OK: hermes patches" not in out


def test_check_call_no_longer_silences_stderr():
    """The 2>/dev/null was problem #1 of the card: it discarded the only
    place apply_patches.py put its reasons."""
    check_line = [ln for ln in _code_lines(STAGE).splitlines()
                  if ln.lstrip().startswith("CHK=")][0]
    assert "--check" in check_line and "--target" in check_line
    assert "2>/dev/null" not in check_line
    assert "2>" in check_line          # stderr is captured, not discarded
    # ...and into a temp the stage removes (test_current_checkout_* proves
    # the happy path leaves the pinned TMPDIR empty).
    assert 'rm -f "$_PCHK_ERR" "$_PAPP_OUT" "$_PAPP_ERR"' in _code_lines(STAGE)
