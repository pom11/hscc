"""Tests for .github/scripts/scan_pr_messages.py (t_8354ff9e).

FIXTURES SCRUBBED-GENERIC: every banned-name fixture here (`zephania`,
`quiltworks`, `marnora`) is invented, assembled at runtime like the address
fixtures — a real reviewer/profile/project name may not appear even in a
test that refuses it.

What is pinned, by execution:

  * clean PR json + commits -> rc 0, silent;
  * a public AI name in the BODY (via the guard's delegation to
    scripts/ai_name_guard.py, the one AI-name authority), a private name in a
    COMMIT message, and an attribution trailer -> rc 1 with per-source scopes
    (`pr:N`, `commit <sha>:N`);
  * NO refused value appears anywhere in stdout+stderr (the job log is
    public — this driver is its only echo of this class);
  * a missing --names-file and a garbage JSON are CANNOT-RUN (rc 2), never
    a name-less pass, and the cannot-run text never carries file contents.
"""

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CI_SCRIPTS = HERE.parent
REPO = CI_SCRIPTS.parents[1]
DRIVER = CI_SCRIPTS / "scan_pr_messages.py"

AIASB = "cl" + "aude"           # the ONE name the delegated authority knows;
                                # assembled — no literal anywhere in the repo.
ZEPH = "zeph" + "ania"          # invented personal name
QUILT = "quilt" + "works"       # invented private project stem
MARN = "marn" + "ora"           # invented persona name
SHA = "0123456789abcdef0123456789abcdef01234567"


def _run(tmp_path, pr, commits, names=(ZEPH, QUILT + "-lead", MARN),
         omit_names=False, write_names=True):
    prf = tmp_path / "pr.json"
    cf = tmp_path / "commits.json"
    prf.write_text(json.dumps(pr), encoding="utf-8")
    cf.write_text(json.dumps(commits), encoding="utf-8")
    cmd = [sys.executable, str(DRIVER), "--pr-json", str(prf),
           "--commits-json", str(cf)]
    if not omit_names:
        nf = tmp_path / "names.txt"
        if write_names:
            nf.write_text("\n".join(names) + "\n", encoding="utf-8")
        cmd += ["--names-file", str(nf)]
    return subprocess.run(cmd, capture_output=True)


CLEAN_PR = {"title": "guard: refuse banned names in PR text",
            "body": "the reviewer gate; worker-a fixtures. No names here."}
CLEAN_COMMITS = [{"sha": SHA, "commit": {
    "message": "guard: message mode\n\nrefuses banned identity; reviewed by the reviewer."}}]


def test_clean_pr_exits_zero_and_silent(tmp_path):
    r = _run(tmp_path, CLEAN_PR, CLEAN_COMMITS)
    assert r.returncode == 0, r.stderr.decode()
    assert r.stdout == b"" and r.stderr == b""


def test_empty_names_file_is_a_pass_for_clean_and_still_scans_public(tmp_path):
    # an EMPTY (present) names file is legal — the public classes still run
    (tmp_path / "names.txt").write_text("", encoding="utf-8")
    prf = tmp_path / "pr.json"
    cf = tmp_path / "commits.json"
    prf.write_text(json.dumps(CLEAN_PR), encoding="utf-8")
    cf.write_text(json.dumps(CLEAN_COMMITS), encoding="utf-8")
    base = [sys.executable, str(DRIVER), "--pr-json", str(prf),
            "--commits-json", str(cf), "--names-file", str(tmp_path / "names.txt")]

    r = subprocess.run(base, capture_output=True)
    assert r.returncode == 0, r.stderr.decode()

    prf.write_text(json.dumps({"title": f"then {AIASB.capitalize()} merged it", "body": ""}),
                   encoding="utf-8")
    r2 = subprocess.run(base, capture_output=True)
    assert r2.returncode == 1
    assert "public AI name" in r2.stderr.decode()


def test_dirty_pr_commit_and_trailer_are_refused_with_scopes(tmp_path):
    pr = {"title": CLEAN_PR["title"], "body": f"then {ZEPH} approved the fold"}
    sha_b, sha_c = "beef0000" + "0" * 34, "feed0000" + "0" * 34
    commits = [
        CLEAN_COMMITS[0],
        {"sha": sha_b, "commit": {
            "message": f"feat: wire {QUILT}-lead parity\n\nbody clean"}},
        {"sha": sha_c, "commit": {
            "message": "fix: fold\n\nCo-Authored-By: Marnora Smith "
                       f"<{MARN.lower()}.smith@example.invalid>"}}]
    r = _run(tmp_path, pr, commits)
    err = r.stderr.decode()
    assert r.returncode == 1, err
    # per-source scopes: the body offender is `pr:2` (title is line 1), the
    # second commit is named by ITS short sha, the third carries the trailer.
    assert "pr:2: private name" in err, err
    assert f"commit {sha_b[:10]}:1: private name" in err, err
    assert err.count("commit ") >= 2 and "attribution trailer" in err, err
    # ...and NO value anywhere, stdout or stderr.
    printed = r.stdout.decode() + err
    for banned in (ZEPH, QUILT, MARN, "Marnora Smith"):
        assert banned not in printed, f"the driver echoed {banned!r}"


def test_missing_names_file_is_cannot_run_never_a_clean_pass(tmp_path):
    r = _run(tmp_path, CLEAN_PR, CLEAN_COMMITS, write_names=False)
    assert r.returncode == 2
    assert b"CANNOT RUN" in r.stderr
    # the CI-shape case: a secret that failed to materialise
    assert str(tmp_path).encode() not in r.stderr   # dir not echoed


def test_no_names_file_argument_still_scans_public_classes(tmp_path):
    r = _run(tmp_path, {"title": f"{AIASB.upper()}-generated was the claim", "body": ""},
             CLEAN_COMMITS, omit_names=True)
    assert r.returncode == 1
    assert "public AI name" in r.stderr.decode()


def test_garbage_json_is_cannot_run_without_leaking_content(tmp_path):
    cf = tmp_path / "commits.json"
    cf.write_text("{not json at all zephania", encoding="utf-8")
    prf = tmp_path / "pr.json"
    prf.write_text(json.dumps(CLEAN_PR), encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(DRIVER), "--pr-json", str(prf),
         "--commits-json", str(cf), "--names-file", str(tmp_path / "names.txt")],
        capture_output=True)
    assert r.returncode == 2
    assert b"CANNOT RUN" in r.stderr
    assert b"zephania" not in r.stdout + r.stderr   # no source excerpt
