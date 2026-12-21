"""AUDIT REPROS for docs/audit/2026-12/AUDIT-guards.md (t_ccb2b95c) — EVIDENCE,
NOT PINS.

Each test asserts that a CURRENT MISS exists as-found by the audit. If a
follow-up card FIXES a miss, its repro here must be DELETED or INVERTED (it
will fail otherwise) — these are not behaviour guarantees for the miss.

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


# ── F-1: commit-msg hook fails OPEN without a PATH-visible python ──────────

def test_f1_commit_msg_fails_open_without_python_on_path(tmp_path):
    def fresh_msg() -> Path:
        m = tmp_path / f"MSG-{os.urandom(4).hex()}"
        m.write_text(f"subject line\n\n{AI_NAME} reviewed this\n\n{TRAILER}\n",
                     encoding="utf-8")
        return m

    hook = str(ROOT / ".githooks" / "commit-msg")

    # Control — the hook as git runs it, normal PATH: the message is refused.
    normal = subprocess.run(["/bin/sh", hook, str(fresh_msg())], cwd=ROOT,
                            capture_output=True, text=True)
    assert normal.returncode == 1, "control broken: AI name in message must block"

    # Repro — PATH stripped of every python (minimal-PATH launcher shape;
    # pre-commit would still find $HOME/.hermes/.../venv/bin/python by full
    # path, commit-msg's `command -v python3 || command -v python` does not).
    stub = tmp_path / "stub"
    stub.mkdir()
    os.symlink(shutil.which("git"), stub / "git")
    env = {**os.environ, "PATH": str(stub), "HOME": str(tmp_path / "fakehome")}
    msg = fresh_msg()
    opened = subprocess.run(["/bin/sh", hook, str(msg)], cwd=ROOT,
                            capture_output=True, text=True, env=env)
    assert opened.returncode == 0, (
        "F-1 premise moved: the hook now fails closed without python — "
        f"got rc={opened.returncode}")
    # Nothing blocked, nothing stripped: the message survives exactly as
    # authored (fresh file — the control's strip proves the strip block DOES
    # work when python-adjacent tools are visible; this one had neither).
    text = msg.read_text(encoding="utf-8")
    assert AI_NAME in text
    assert "hored-By" in text  # trailer NOT stripped


# ── F-2: tree names scan is blind to banned names in FILE PATHS ────────────

def _names_mode(repo: Path, tmp_path: Path):
    names = tmp_path / "names.txt"
    names.write_text(TOKEN + "\n", encoding="utf-8")
    return _run_script("address_guard.py", "--tracked", "--repo", str(repo),
                       "--names-file", str(names), cwd=repo)


def test_f2_banned_name_in_file_path_passes_tree_names_scan(sandbox, tmp_path):
    (sandbox / "notes.md").write_text("all clear\n", encoding="utf-8")
    _git(sandbox, "add", "notes.md")
    _git(sandbox, "commit", "-q", "-m", "init")

    # Rename ONLY — the banned identity now lives in the tracked path.
    _git(sandbox, "mv", "notes.md", f"{TOKEN}-sandbox.md")
    r = _names_mode(sandbox, tmp_path)
    assert r.returncode == 0, (
        "F-2 premise moved: the tree names scan now reads paths — "
        f"rc={r.returncode} err={r.stderr[:200]}")

    # Same identity moved into CONTENT is caught — the matcher is fine; the
    # path population is the miss.
    (sandbox / f"{TOKEN}-sandbox.md").write_text(f"carried over from {TOKEN}\n",
                                                 encoding="utf-8")
    _git(sandbox, "add", ".")
    r2 = _names_mode(sandbox, tmp_path)
    assert r2.returncode == 1 and "NAMES_FINDINGS=" in r2.stderr


# ── F-3: ai_name_guard --staged omits typechanges (ACMR vs ACMRT) ──────────

def test_f3_ai_name_guard_staged_skips_typechange(sandbox):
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
        "repro premise: git must grade this change T (typechange); "
        f"got {st.stdout!r}")

    miss = _run_script("ai_name_guard.py", "--staged", cwd=sandbox)
    assert miss.returncode == 0, (
        "F-3 premise moved: ai_name_guard now lists typechanges "
        f"(rc={miss.returncode} err={miss.stderr[:200]})")

    # Same staged state, the gate with ACMRT sees the address half.
    hit = _run_script("address_guard.py", "--staged", "--repo", str(sandbox),
                      cwd=sandbox)
    assert hit.returncode == 1, (
        "contrast broken: address_guard --staged must see the T path")


# ── F-4: ai_name_guard --tracked is cwd-scoped ─────────────────────────────

def test_f4_ai_name_guard_tracked_is_cwd_scoped(sandbox):
    (sandbox / "planted.md").write_text(f"note by {AI_NAME}\n", encoding="utf-8")
    _git(sandbox, "add", ".")
    _git(sandbox, "commit", "-q", "-m", "init")
    (sandbox / "sub").mkdir()

    from_root = _run_script("ai_name_guard.py", "--tracked", cwd=sandbox)
    assert from_root.returncode == 1  # control: from the root it fires

    from_sub = _run_script("ai_name_guard.py", "--tracked", cwd=sandbox / "sub")
    assert from_sub.returncode == 0, (
        "F-4 premise moved: --tracked now scans the whole repo regardless of cwd")


# ── F-5: '#'-prefixed AI name survives `git commit -m` and the strip ──────

def test_f5_hash_prefixed_ai_name_survives_minus_m_and_escapes_message_scan(
        sandbox):
    _git(sandbox, "commit", "-q", "--allow-empty", "-m", "seed")
    _git(sandbox, "commit", "-q", "--allow-empty", "-m",
         f"subject\n\n# reviewed by {AI_NAME}")
    committed = _git(sandbox, "log", "-1", "--format=%B").stdout
    assert f"# reviewed by {AI_NAME}" in committed, (
        "F-5 premise: git -m must keep the #-line (cleanup=whitespace does "
        f"not strip comments); got {committed!r}")

    escaped = _run_script("ai_name_guard.py", "--message",
                          f"# reviewed by {AI_NAME}", cwd=sandbox)
    assert escaped.returncode == 0, (
        "F-5 premise moved: --message no longer strips #-lines "
        f"(rc={escaped.returncode})")
    unmasked = _run_script("ai_name_guard.py", "--message",
                           f"reviewed by {AI_NAME}", cwd=sandbox)
    assert unmasked.returncode == 1  # same line without the '#' fires — it is the # that exempts


# ── F-6: the binary hatch is scanned by the public class, blind to names ───

def test_f6_hatch_nul_blob_read_by_public_class_only(monkeypatch):
    hatch = "pkg/blob.xbin"
    monkeypatch.setattr(addr_guard, "ALLOWED_BINARY_PATHS", frozenset({hatch}))
    blob = f"\x00noise\ncarried {LAN} from {TOKEN}\n".encode()

    public = addr_guard.scan_blob(hatch, blob)
    assert public and not addr_guard.is_home_offender(public[0]), (
        "premise: the hatch path is decoded and public-scanned despite NULs")

    patterns = addr_guard.private_name_patterns([TOKEN])
    names = addr_guard.scan_blob_names(hatch, blob, patterns)
    assert names == [], (
        "F-6 premise moved: the names scan now honours the hatch tier — "
        f"got {names!r}")


# ── F-7: posture()/install_hooks() only ever interrogate pre-commit ────────

def test_f7_posture_arms_with_a_dead_commit_msg_hook(sandbox):
    hooks = sandbox / ".githooks"
    shutil.copytree(ROOT / ".githooks", hooks)
    scripts = sandbox / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/address_guard.py", scripts / "address_guard.py")
    _git(sandbox, "config", "core.hooksPath", ".githooks")

    p0 = install_hooks.posture(sandbox)
    assert p0["state"] == "armed"

    os.chmod(hooks / "commit-msg", 0o644)  # git will now SKIP it, warning only
    inst = install_hooks.install_hooks(sandbox)
    assert inst["action"] == "verified"      # "already correct" — nothing repaired
    p1 = install_hooks.posture(sandbox)
    assert p1["state"] == "armed", (
        "F-7 premise moved: posture now surfaces the dead commit-msg hook")
    assert not os.access(hooks / "commit-msg", os.X_OK)
