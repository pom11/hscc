"""Audit repros for card t_59350eb0 (AUDIT-release-tap). READ-ONLY by design:
pure functions and a THROWAWAY git repo under tmp_path — no tap, no network,
no live repo tags, no subprocess to any release binary.

Convention (reviewer 18:53): each test asserts the CORRECT behaviour and is
marked xfail(strict) — the fix PR deletes the marker.

R1 (AUDIT F3): bump_formula's rewrite must refuse a DOWNGRADE pin.
R2 (AUDIT F1): release_apps.sh:96's tag-selection pipeline must pick the
    actual previous app release when the three prefixes coexist.
"""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bump_formula as bf  # noqa: E402

FORMULA_2_22 = (
    'class Hscc < Formula\n'
    '  desc "x"\n'
    '  homepage "https://github.com/pom11/hscc"\n'
    '  url "https://github.com/pom11/hscc/archive/refs/tags/v2.22.0.tar.gz"\n'
    '  sha256 "' + "a" * 64 + '"\n'
    '  def install\n'
    '  end\n'
    'end\n'
)


@pytest.mark.xfail(
    strict=True,
    reason="AUDIT t_59350eb0 F3: rewrite_formula has no monotonicity guard — "
           "a stale/older tag silently downgrades the public formula")
def test_r1_bump_formula_rewrite_must_refuse_downgrade():
    """Correct law: a downgrade pin (2.22.0 formula -> 2.10.0) is REFUSED —
    no changes applied and the pinned version never regresses."""
    new_text, changes = bf.rewrite_formula(
        FORMULA_2_22, "2.10.0", "b" * 64)
    assert not changes, "downgrade must not be applied"
    assert bf.formula_version(new_text) == "2.22.0"


@pytest.mark.xfail(
    strict=True,
    reason="AUDIT t_59350eb0 F1: release_apps.sh:96 --sort=-v:refname ranks "
           "legacy ios-/macos-widgets- tags above every apps-v* tag")
def test_r2_release_apps_prev_tag_must_select_previous_app_release(tmp_path):
    """Correct law: the documented PREV_TAG selection (RELEASING.md:23-25)
    against a throwaway repo carrying the SAME three prefixes the live repo
    has must return the previous app release, apps-v1.5.1."""
    repo = tmp_path / "taptags"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["init", "-q"], check=True, capture_output=True)
    (repo / "f").write_text("x\n")
    subprocess.run(git + ["add", "f"], check=True, capture_output=True)
    subprocess.run(git + ["-c", "user.email=a@b", "-c", "user.name=a", "commit",
                          "-qm", "c"], check=True, capture_output=True)
    for tag in ("apps-v1.5.1", "ios-v1.0.0", "macos-widgets-v1.0.0"):
        subprocess.run(git + ["tag", tag], check=True, capture_output=True)
    out = subprocess.run(
        git + ["tag", "-l", "--sort=-v:refname", "apps-v*", "ios-v*",
               "macos-widgets-v*"],
        capture_output=True, text=True, check=True)
    first = out.stdout.splitlines()[0]
    # Documented intent (RELEASING.md:23-25): the PREVIOUS app release:
    assert first == "apps-v1.5.1"
