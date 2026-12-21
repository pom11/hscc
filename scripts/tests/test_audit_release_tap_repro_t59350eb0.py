"""Audit repros for card t_59350eb0 (AUDIT-release-tap). READ-ONLY by design:
pure functions and a THROWAWAY git repo under tmp_path — no tap, no network,
no live repo tags, no subprocess to any release binary.

R1: bump_formula's pure rewrite accepts a DOWNGRADE pin without refusal.
R2: release_apps.sh:96's tag-selection pipeline picks a legacy tag over the
    actual previous release when the three prefixes coexist.
"""

import subprocess
import sys
from pathlib import Path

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


def test_r1_bump_formula_rewrite_accepts_downgrade():
    """No version-monotonic guard: rewriting a 2.22.0 formula to 2.10.0
    succeeds and returns changes (a real run would commit + push it)."""
    new_text, changes = bf.rewrite_formula(
        FORMULA_2_22, "2.10.0", "b" * 64)
    assert changes, "rewrite applied"
    assert bf.formula_version(new_text) == "2.10.0"


def test_r2_release_apps_prev_tag_sort_picks_legacy_tag(tmp_path):
    """Exactly the selection of scripts/release_apps.sh:96, against a
    throwaway repo carrying the SAME three prefixes the live repo has."""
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
    # Documented intent (RELEASING.md:23-25): the PREVIOUS app release, i.e.
    # apps-v1.5.1. The pipeline returns the legacy tag instead:
    assert first == "macos-widgets-v1.0.0"
    assert first != "apps-v1.5.1"
