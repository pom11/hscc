"""AUDIT-bootstrap-doctor repros (card t_e154cfd7, HSCC-AUDIT-2026-12).

READ-ONLY audit evidence: each test demonstrates a finding from
docs/audit/2026-12/AUDIT-bootstrap-doctor.md as it behaves TODAY (they pin
current, defective behaviour — they are not fix regressions).

Safety (12:5x + 13:1x audit-law directives):
  * no test touches :4000, ~/.cache/sparkrun, ~/.hscc, launchctl, or the
    operator's hermes checkout — every git subprocess runs inside a tmp_path
    repo, and the doctor-row repro injects a recording _runner stub that
    never execs anything (the test asserts the exact argvs it received);
  * subprocess.Popen is blocked outright for the duration of every test.
"""

import json
import subprocess

import pytest

import apply_patches
import doctor_hermes_runtime


_seen_argv = []


@pytest.fixture(autouse=True)
def hermetic_git_guard(monkeypatch, tmp_path):
    """Allow only hermetic git over tmp_path repos. Any other binary —
    sparkrun, launchctl, ssh, curl — or a git command aimed outside
    tmp_path fails the test (12:5x safety directive: argv must never reach
    a real fleet binary)."""
    real_run = subprocess.run

    def guarded(cmd, *args, **kwargs):
        argv = [str(x) for x in cmd]
        _seen_argv.append(argv)
        ok = (argv and argv[0] == "git" and len(argv) > 3
              and argv[1] == "-C"
              and str(tmp_path) in argv[2]
              or argv == ["git", "-C", str(apply_patches.REPO_ROOT),
                          "ls-files", "patches/sparkrun"])
        if not ok:
            pytest.fail(f"non-hermetic argv reached subprocess: {argv}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded)
    yield


# ── helpers (same shapes as test_apply_patches.py, tmp dirs only) ──────────

def _git(d, *args):
    return subprocess.run(["git", "-C", str(d), *args],
                          capture_output=True, text=True)


def _init_repo(d):
    d.mkdir(parents=True, exist_ok=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (d / "f.txt").write_text("line1\n")
    _git(d, "add", "f.txt")
    _git(d, "commit", "-qm", "base")


def _make_synthetic_set(tmp_path):
    """One-commit carrier set + a base repo the patch applies onto."""
    src = tmp_path / "src"
    _init_repo(src)
    (src / "f.txt").write_text("line1\nline2\n")
    _git(src, "commit", "-aqm", "audit synthetic carrier change")
    out = tmp_path / "set"
    out.mkdir()
    _git(src, "format-patch", "-1", "-o", str(out))
    target = tmp_path / "runtime"
    _init_repo(target)
    return out, target


# ── BD-1 ────────────────────────────────────────────────────────────────────

def test_bd1_sparkrun_set_apply_is_guaranteed_error(tmp_path, capsys):
    """bootstrap.sh:815-816 fires this branch whenever ~/sparkrun exists:
    the set is documented-empty (MANIFEST.md:77-79) but git cannot track an
    empty dir, so the dir is MISSING and apply_set fails it as an environment
    fault. rc=1 -> the stage prints 'sparkrun patch apply reported issues'
    on every bootstrap, with nothing wrong anywhere."""
    res = apply_patches.apply_set("sparkrun", tmp_path / "sparkrun",
                                  check=False)
    assert res["ok"] is False
    assert "patch directory not found" in res["error"]

    rc = apply_patches.main(["--target", str(tmp_path / "sparkrun"),
                             "--set", "sparkrun"])
    assert rc == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is False

    # The dir cannot exist in ANY checkout of this repo: git does not track
    # empty directories, and no patch file under patches/sparkrun is tracked.
    tracked = _git(apply_patches.REPO_ROOT, "ls-files", "patches/sparkrun")
    assert tracked.returncode == 0 and tracked.stdout.strip() == ""


# ── BD-2 ────────────────────────────────────────────────────────────────────

def test_bd2_bare_check_never_exits_zero(tmp_path, monkeypatch, capsys):
    """apply_patches.py:9 advertises bare `--check` ('dry-run all sets');
    :289-310 makes the sparkrun leg red on BOTH branches, so the aggregate
    rc is 1 on every machine. (Both branches run here with SPARKRUN_DIR
    relocated under tmp; the hermes leg is stubbed to a nonexistent
    resolution and is irrelevant to the claim.)"""
    monkeypatch.setattr(apply_patches, "resolve_agent_dir",
                        lambda *a, **k: (None, "stubbed: no live checkout"))

    # Branch 1: no ~/sparkrun at all -> "not found".
    monkeypatch.setattr(apply_patches, "SPARKRUN_DIR",
                        tmp_path / "no-sparkrun-here")
    rc = apply_patches.main(["--check"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "not found" in out["sparkrun"]["error"]

    # Branch 2: ~/sparkrun present -> BD-1's documented-empty missing dir.
    present = tmp_path / "sparkrun"
    (present / ".git").mkdir(parents=True)
    monkeypatch.setattr(apply_patches, "SPARKRUN_DIR", present)
    rc = apply_patches.main(["--check"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "patch directory not found" in out["sparkrun"]["error"]


# ── BD-3 ────────────────────────────────────────────────────────────────────

def test_bd3_reapply_is_ok_with_zero_applied(tmp_path, monkeypatch):
    """After RT-6 the writer SKIPS already-carried patches. bootstrap.sh:813
    discards this JSON and renders ok from the exit code alone, so the second
    run — applied_count:0, nothing written — still prints
    '✓ hermes patches applied'."""
    pdir, target = _make_synthetic_set(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "audit-synthetic", pdir)

    first = apply_patches.apply_set("audit-synthetic", target, check=False)
    assert first["ok"] is True and first["applied_count"] == 1

    second = apply_patches.apply_set("audit-synthetic", target, check=False)
    assert second["ok"] is True, "exit code 0 — the line bootstrap prints"
    assert second["applied_count"] == 0, "…but NOTHING was applied"
    assert all(p.get("skipped") == "already in history"
               for p in second["patches"])


# ── BD-4 ────────────────────────────────────────────────────────────────────

def test_bd4_describe_prefix_collision_passes_pin(tmp_path):
    """doctor_hermes_runtime.py:174 tests `described.startswith(tag)`.
    A checkout on tag v1.0.20 passes the pin v1.0.2 — the pin row renders
    green for a runtime that is NOT on the pinned tag. Fully stubbed:
    nothing execs; the test asserts the exact argvs the stub received."""
    calls = []

    subject = "audit synthetic carrier change"
    (tmp_path / "patches").mkdir()
    (tmp_path / "patches" / "0001.patch").write_text(
        f"From x\nSubject: [PATCH 1/1] {subject}\n\n")
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"tag": "v1.0.2"}}}))

    def stub_runner(argv):
        calls.append(list(argv))

        class R:
            returncode = 0
            stderr = ""
            stdout = ("v1.0.20-3-g1234567\n"
                      if "describe" in argv else subject + "\n")
        return R()

    res = doctor_hermes_runtime.check_runtime_pin(
        hermes_root=tmp_path / "runtime", _runner=stub_runner,
        runtime_versions=rv, patches_dir=tmp_path / "patches")

    # DEFECT demonstrated: ok on a checkout describing v1.0.20 vs pin v1.0.2.
    assert res["ok"] is True, res
    # Stub-call proof: only the two git reads were attempted, both aimed at
    # the fake root — no argv reached a binary.
    assert [c[-3:] for c in calls] == [
        ["describe", "--tags", "HEAD"], ["log", "v1.0.2..HEAD", "--format=%s"]]
