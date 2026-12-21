"""AUDIT REPROS for docs/audit/2026-12/AUDIT-guards.md (t_ccb2b95c).

CONVENTION (reviewer 18:53): each test asserts the CORRECT behaviour (the
law) and carries @pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c
F<n>: ..."). They are red-by-design against today's code — the fix PR
deletes the marker. Controls and premises that are already correct law
(the commit-msg block firing on a normal PATH, the content half of the
names scan, the ACMRT contrast, git's own -m/whitespace behaviour) stay
asserted, ordered after the inverted bug assertion so --runxfail stops
at the bug.

Safety: every sandbox is a fresh `git init` under tmp_path; the only
processes spawned are git/sh/grep on sandbox paths; the repo checkout is
never mutated. AI-assistant names, LAN addresses and co-author trailers are
assembled at runtime so this tracked file never carries the offence it
demonstrates (same convention as the rest of this suite). The private-name
token is `zeta-fixture-name` — the CI fixture's own invented vocabulary
(address-guard.yml names step), never a real lane name.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ai_guard = _load("scripts/ai_name_guard.py", "ai_name_guard_repro")
addr_guard = _load("scripts/address_guard.py", "address_guard_repro")
install_hooks = _load("hscc-bootstrap/install_hooks.py", "install_hooks_repro")

# ── assembled offenders (never contiguous in this tracked file) ─────────────
AI_NAME = "cl" + "aude"
LAN = "10" + r".0.0.42"
TRAILER = "Co-Aut" + "hored-By: Worker <w@example.invalid>"
TOKEN = "zeta-fixture-name"  # the CI fixture's invented name, safe to spell


def _git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, env=env)


@pytest.fixture()
def sandbox(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _run_script(script: str, *args: str, cwd: Path):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args],
                          cwd=cwd, capture_output=True, text=True)


# ── F-1: commit-msg must fail CLOSED like every sibling guard ───────────────

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F1: commit-msg with "
                   "no PATH-visible python exits 0 — message unscanned, "
                   "trailer unstripped (pre-commit fails closed on the same "
                   "shape)")
def test_f1_commit_msg_must_fail_closed_without_python_on_path(tmp_path):
    def fresh_msg() -> Path:
        m = tmp_path / f"MSG-{os.urandom(4).hex()}"
        m.write_text(f"subject line\n\n{AI_NAME} reviewed this\n\n{TRAILER}\n",
                     encoding="utf-8")
        return m

    hook = str(ROOT / ".githooks" / "commit-msg")

    # Control — the hook as git runs it, normal PATH: the message is refused.
    # Correct law, asserted first.
    normal = subprocess.run(["/bin/sh", hook, str(fresh_msg())], cwd=ROOT,
                            capture_output=True, text=True)
    assert normal.returncode == 1, "control broken: AI name in message must block"

    # LAW: a guard that CANNOT run never silently passes (the repo's stated
    # posture — address-guard.yml:32, and pre-commit's own text). A
    # minimal-PATH launcher must get a non-zero exit, not an unscanned
    # commit; pre-commit resolves its venv by full path precisely so this
    # shape stays covered.
    stub = tmp_path / "stub"
    stub.mkdir()
    os.symlink(shutil.which("git"), stub / "git")
    env = {**os.environ, "PATH": str(stub), "HOME": str(tmp_path / "fakehome")}
    msg = fresh_msg()
    opened = subprocess.run(["/bin/sh", hook, str(msg)], cwd=ROOT,
                            capture_output=True, text=True, env=env)
    assert opened.returncode != 0, (
        "F-1 miss: with no python on PATH the hook exits 0 and the offending "
        f"message commits unscanned (rc={opened.returncode})")


# ── F-2: the tree names scan must read FILE PATHS, as the AI-name class does ─

def _names_mode(repo: Path, tmp_path: Path):
    names = tmp_path / "names.txt"
    names.write_text(TOKEN + "\n", encoding="utf-8")
    return _run_script("address_guard.py", "--tracked", "--repo", str(repo),
                       "--names-file", str(names), cwd=repo)


@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F2: banned name in "
                   "a tracked file PATH passes the tree names scan (rc 0) — "
                   "scan_blob_names reads content lines only")
def test_f2_banned_name_in_file_path_must_be_caught(sandbox, tmp_path):
    (sandbox / "notes.md").write_text("all clear\n", encoding="utf-8")
    _git(sandbox, "add", "notes.md")
    _git(sandbox, "commit", "-q", "-m", "init")

    # Rename ONLY — the banned identity now lives in the tracked path.
    _git(sandbox, "mv", "notes.md", f"{TOKEN}-sandbox.md")
    r = _names_mode(sandbox, tmp_path)
    # LAW: a tracked path is as public as its content (git ls-files,
    # GitHub's tree UI, every clone's dir listing) — the names gate must
    # refuse the banned identity in a path, as ai_name_guard already does.
    assert r.returncode == 1, (
        "F-2 miss: a commit that only renames a file to a banned name is "
        f"green (rc={r.returncode})")

    # Same identity moved into CONTENT is caught — the matcher is fine; the
    # path population is the miss. Correct law, asserted after the inversion.
    (sandbox / f"{TOKEN}-sandbox.md").write_text(f"carried over from {TOKEN}\n",
                                                 encoding="utf-8")
    _git(sandbox, "add", ".")
    r2 = _names_mode(sandbox, tmp_path)
    assert r2.returncode == 1 and "NAMES_FINDINGS=" in r2.stderr


# ── F-3: ai_name_guard --staged must read the same population as the
#          address guard (ACMRT, not ACMR) ───────────────────────────────────

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F3: ai_name_guard "
                   "--staged uses --diff-filter=ACMR, so typechanges the "
                   "address guard's ACMRT scans escape the AI gate")
def test_f3_ai_name_guard_staged_must_see_typechanges(sandbox):
    (sandbox / "target").write_text("base\n", encoding="utf-8")
    os.symlink("target", sandbox / "hook.txt")
    _git(sandbox, "add", ".")
    _git(sandbox, "commit", "-q", "-m", "symlink")
    st = _git(sandbox, "diff", "--cached", "--name-status", "--diff-filter=ACMRT",
              "HEAD")  # nothing staged yet — status stays clean
    assert st.returncode == 0

    # tracked symlink replaced by a REGULAR file carrying both offences
    (sandbox / "hook.txt").unlink()
    (sandbox / "hook.txt").write_text(f"{AI_NAME} + {LAN}\n", encoding="utf-8")
    _git(sandbox, "add", "hook.txt")
    st = _git(sandbox, "diff", "--cached", "--name-status", "--diff-filter=ACMRT",
              "HEAD")
    assert st.stdout.strip() == f"T\thook.txt", (
        "premise (git law): git must grade this change T (typechange); "
        f"got {st.stdout!r}")

    # LAW (two-gates-one-verdict, address_guard.py:16-18): both commit-time
    # gates judge the SAME staged population — a T path with an AI name is
    # an offender the AI gate must list.
    miss = _run_script("ai_name_guard.py", "--staged", cwd=sandbox)
    assert miss.returncode == 1, (
        "F-3 miss: the ACMR filter never lists the typechange — AI name "
        f"staged, gate green (rc={miss.returncode})")

    # Same staged state, the gate with ACMRT sees the address half.
    # Correct law (the contrast), asserted after the inversion.
    hit = _run_script("address_guard.py", "--staged", "--repo", str(sandbox),
                      cwd=sandbox)
    assert hit.returncode == 1, (
        "contrast broken: address_guard --staged must see the T path")


# ── F-4: ai_name_guard --tracked must scan the whole repo, not the cwd ──────

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F4: --tracked "
                   "scans only the cwd subtree — green from a subdir, red "
                   "from the root for one tree")
def test_f4_ai_name_guard_tracked_must_scan_the_whole_repo(sandbox):
    (sandbox / "planted.md").write_text(f"note by {AI_NAME}\n", encoding="utf-8")
    _git(sandbox, "add", ".")
    _git(sandbox, "commit", "-q", "-m", "init")
    (sandbox / "sub").mkdir()

    from_root = _run_script("ai_name_guard.py", "--tracked", cwd=sandbox)
    assert from_root.returncode == 1  # control: from the root it fires

    # LAW: "--tracked" is documented as "every tracked file" — a gate whose
    # population depends on the caller's cwd is the miss the docstring's
    # own audience (human/orchestrator pre-flight) pays for.
    from_sub = _run_script("ai_name_guard.py", "--tracked", cwd=sandbox / "sub")
    assert from_sub.returncode == 1, (
        "F-4 miss: bare ls-files restricts to cwd — the planted offender "
        "one directory up is invisible (rc=0 from the subdir)")


# ── F-5: '#'-prefixed AI names are committed by `git commit -m`, so the
#          message gate must not exempt them ─────────────────────────────────

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F5: _strip_comments "
                   "exempts #-lines from --message though git -m keeps them "
                   "committed (cleanup=whitespace)")
def test_f5_hash_prefixed_ai_name_must_not_escape_the_message_scan(sandbox):
    _git(sandbox, "commit", "-q", "--allow-empty", "-m", "seed")
    _git(sandbox, "commit", "-q", "--allow-empty", "-m",
         f"subject\n\n# reviewed by {AI_NAME}")
    committed = _git(sandbox, "log", "-1", "--format=%B").stdout
    assert f"# reviewed by {AI_NAME}" in committed, (
        "premise (git law): git -m keeps the #-line "
        "(cleanup=whitespace does not strip comments); "
        f"got {committed!r}")

    # LAW: a #-line committed by `git commit -m` is committed history — the
    # message gate must judge it, as address_guard --message-file (raw
    # lines, no strip) already does. One population for both message gates.
    escaped = _run_script("ai_name_guard.py", "--message",
                          f"# reviewed by {AI_NAME}", cwd=sandbox)
    assert escaped.returncode == 1, (
        "F-5 miss: the strip exempts the #-line that git -m just committed "
        f"(rc={escaped.returncode})")

    # Same line without the '#' fires — correct law (the contrast),
    # asserted after the inversion.
    unmasked = _run_script("ai_name_guard.py", "--message",
                           f"reviewed by {AI_NAME}", cwd=sandbox)
    assert unmasked.returncode == 1


# ── F-6: the names scan must honour the binary hatch exactly as scan_blob ───

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F6: scan_blob_names "
                   "skips every NUL blob while scan_blob decodes "
                   "ALLOWED_BINARY_PATHS ones — the hatch bypasses names")
def test_f6_hatch_nul_blob_must_be_name_scanned_too(monkeypatch):
    hatch = "pkg/blob.xbin"
    monkeypatch.setattr(addr_guard, "ALLOWED_BINARY_PATHS", frozenset({hatch}))
    blob = f"\x00noise\ncarried {LAN} from {TOKEN}\n".encode()

    # Premise (correct law of the public class): the hatch path is decoded
    # and public-scanned despite NULs.
    public = addr_guard.scan_blob(hatch, blob)
    assert public and not addr_guard.is_home_offender(public[0]), (
        "premise: the hatch path is decoded and public-scanned despite NULs")

    # LAW (the hatch's own rule — "may be tracked, never may be unread"):
    # a blob the public class reads, the names class must read too.
    patterns = addr_guard.private_name_patterns([TOKEN])
    names = addr_guard.scan_blob_names(hatch, blob, patterns)
    assert names, (
        "F-6 miss: the public gate reads the bytes, the names gate declines "
        f"them (got {names!r})")


# ── F-7: posture()/install_hooks() must interrogate ALL committed hooks ─────

@pytest.mark.xfail(strict=True, reason="AUDIT t_ccb2b95c F7: posture()/"
                   "install_hooks() interrogate only pre-commit — a "
                   "non-executable commit-msg reads 'armed'/'verified'")
def test_f7_install_hooks_must_repair_a_dead_committed_hook(sandbox):
    hooks = sandbox / ".githooks"
    shutil.copytree(ROOT / ".githooks", hooks)
    scripts = sandbox / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/address_guard.py", scripts / "address_guard.py")
    _git(sandbox, "config", "core.hooksPath", ".githooks")

    p0 = install_hooks.posture(sandbox)
    assert p0["state"] == "armed"  # correct law: a healthy tree reads armed

    os.chmod(hooks / "commit-msg", 0o644)  # git will now SKIP it, warning only
    inst = install_hooks.install_hooks(sandbox)
    # LAW: "verified" means "already correct" — a committed hook that lost
    # its exec bit is not, and install_hooks owns the whole committed set
    # (pre-commit, commit-msg, pre-push; all mode 100755 in the tree).
    assert inst["action"] != "verified", (
        f"F-7 miss: install_hooks said {inst['action']!r} over a dead "
        "commit-msg — nothing repaired")
    p1 = install_hooks.posture(sandbox)
    # LAW: a committed hook must not stay dead-while-armed — either the
    # repair happened, or posture must refuse the word "armed" on top of a
    # hook git will skip (posture's own docstring: EXIST and EXECUTABLE).
    assert os.access(hooks / "commit-msg", os.X_OK) or p1["state"] != "armed", (
        f"F-7 miss: commit-msg has no exec bit, yet posture says "
        f"{p1['state']!r} and install_hooks said {inst['action']!r}")
