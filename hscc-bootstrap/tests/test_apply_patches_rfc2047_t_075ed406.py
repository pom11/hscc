"""RFC 2047 Subject headers (t_075ed406 defect 3).

``git format-patch`` encodes a non-ASCII Subject into ``=?UTF-8?q?...?=``
encoded-words — carrier 0020's single em dash was enough. ``git am``
DECODES them when it writes the commit, so the applied history carries the
plain text while ``patch_subject`` returned the raw encoded string: the
prefix match could never hit, the fully-patched tree read as "0020 does
not apply", and 0001–0019 (pure ASCII, unencoded) said "already" next to
it. The fix is the RULE (decode like git am does), applied to every patch.
"""

import subprocess
from pathlib import Path

import apply_patches

REPO = Path(apply_patches.__file__).resolve().parent.parent


def _git(d, *args):
    return subprocess.run(["git", "-C", str(d), *args],
                          capture_output=True, text=True)


def _init_repo(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (d / "f.txt").write_text("line1\n")
    _git(d, "add", "f.txt")
    _git(d, "commit", "-qm", "base")


def test_real_carrier_0020_subject_is_decoded():
    p = next((REPO / "patches" / "hermes").glob("0020-*.patch"))
    subject = apply_patches.patch_subject(p)
    assert "=?" not in subject and "?=" not in subject, \
        "raw RFC 2047 leaked — that string can never prefix-match history"
    assert subject.startswith("fix(kanban): the decomposer skips")
    assert "—" in subject  # the em dash that triggered the encoding


def test_ascii_subjects_pass_through_unchanged():
    p = next((REPO / "patches" / "hermes").glob("0001-*.patch"))
    subject = apply_patches.patch_subject(p)
    assert subject and not subject.startswith("=?")


def test_full_loop_am_then_check_reads_already(tmp_path, monkeypatch):
    """format-patch a non-ASCII subject, `git am` it, then --check: the
    already-applied rule must see it (the exact 0020-on-a-patched-tree
    loop, reproduced with a synthetic patch)."""
    src = tmp_path / "src"
    _init_repo(src)
    (src / "f.txt").write_text("line1\nline2\n")
    _git(src, "commit", "-qam", "fix(x): adds a change — with an em dash")
    pdir = tmp_path / "patches"
    pdir.mkdir()
    _git(src, "format-patch", "-1", "-o", str(pdir))
    patch = next(pdir.glob("*.patch"))
    assert b"=?" in patch.read_bytes(), \
        "fixture must reproduce a format-patch that encodes the Subject"

    target = tmp_path / "target"
    _init_repo(target)
    monkeypatch.setattr(apply_patches, "SETS",
                        {**apply_patches.SETS, "synthetic": pdir})

    res_before = apply_patches.apply_set("synthetic", target, check=True)
    assert res_before["ok"] and not res_before["patches"][0].get("already")

    am = _git(target, "am", str(patch))
    assert am.returncode == 0, am.stderr

    res_after = apply_patches.apply_set("synthetic", target, check=True)
    assert res_after["ok"], \
        f"patched tree must check green: {res_after}"
    assert res_after["patches"][0].get("already") is True
