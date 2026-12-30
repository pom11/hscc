"""AUDIT-bootstrap-doctor repros (card t_e154cfd7, HSCC-AUDIT-2026-12).

Reviewer 18:5x convention: each repro asserts the CORRECT behaviour of its
finding from docs/audit/2026-12/AUDIT-bootstrap-doctor.md and carries
``@pytest.mark.xfail(strict=True, reason="AUDIT t_e154cfd7 BD-<n>: ...")`` —
the finding is live, so the correct-law assertion fails today and pytest
reports it xfailed. The fix PR removes the marker (and may adjust the
assertion to the exact shape it ships).

Safety (12:5x + 13:1x audit-law directives):
  * no test touches :4000, ~/.cache/sparkrun, ~/.hscc, launchctl, or the
    operator's hermes checkout — every git subprocess runs inside a tmp_path
    repo, and the doctor-row repro injects a recording _runner stub that
    never execs anything (the test asserts the exact argvs it received);
  * subprocess.run is guarded so a non-hermetic argv fails the test.
"""

import json
import subprocess

import pytest

import apply_patches
import doctor_hermes_runtime


@pytest.fixture(autouse=True)
def hermetic_git_guard(monkeypatch, tmp_path):
    """Allow only hermetic git over tmp_path repos. Any other binary —
    sparkrun, launchctl, ssh, curl — fails the test (12:5x safety
    directive: argv must never reach a real fleet binary)."""
    real_run = subprocess.run

    def guarded(cmd, *args, **kwargs):
        argv = [str(x) for x in cmd]
        ok = (argv and argv[0] == "git" and len(argv) > 3
              and argv[1] == "-C"
              and str(tmp_path) in argv[2])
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

def test_bd1_documented_empty_set_applies_as_noop(tmp_path, capsys):
    """LAW (BD-1): a set documented as intentionally empty
    (MANIFEST.md:77-79 — 'sparkrun/ — Empty — all sparkrun patches landed
    upstream') applies as a quiet no-op, rc 0 — never 'reported
    issues' on every bootstrap of every machine that has ~/sparkrun.

    Fixed by tracking `patches/sparkrun/.gitkeep`: git cannot record an
    empty directory, so an un-tracked one presented as a MISSING patch set
    and tripped the missing-directory environment fault. The marker file is
    the pin — delete it and this test goes red on
    `patch directory not found`, which is the every-bootstrap WARN returning.
    """
    res = apply_patches.apply_set("sparkrun", tmp_path / "sparkrun",
                                  check=False)
    assert res["ok"] is True, res        # no-op success, not an env fault
    assert "error" not in res, res

    rc = apply_patches.main(["--target", str(tmp_path / "sparkrun"),
                             "--set", "sparkrun"])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True


# ── BD-2 ────────────────────────────────────────────────────────────────────

def test_bd2_bare_check_exits_zero_on_a_healthy_machine(tmp_path, monkeypatch,
                                                        capsys):
    """LAW (BD-2): the advertised bare `--check` 'dry-run all sets' mode
    (apply_patches.py:9) exits 0 on a healthy machine — a documented-empty
    set never turns the fleet-wide dry-run red, whether ~/sparkrun is
    absent (an optional checkout of an empty set is not a fault —
    OPTIONAL_CHECK_TARGETS) or present (BD-1's no-op law).

    The hermes leg is stubbed GREEN so the rc under test is the sparkrun
    leg + the aggregate only. A NON-optional set keeps its absent-target
    fault: see test_apply_patches_hermes_dir.py's candidate-listing pin.
    """
    monkeypatch.setattr(apply_patches, "resolve_agent_dir",
                        lambda *a, **k: (str(tmp_path / "hermes"), "stubbed"))
    (tmp_path / "hermes").mkdir()
    real_apply = apply_patches.apply_set

    def stub_hermes_leg(name, target, **kw):
        if name == "hermes":
            return {"ok": True, "set": name, "mode": "check", "patches": []}
        return real_apply(name, target, **kw)

    monkeypatch.setattr(apply_patches, "apply_set", stub_hermes_leg)

    # Branch 1: no ~/sparkrun at all.
    monkeypatch.setattr(apply_patches, "SPARKRUN_DIR",
                        tmp_path / "no-sparkrun-here")
    rc = apply_patches.main(["--check"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["sparkrun"]["ok"] is True, out["sparkrun"]

    # Branch 2: ~/sparkrun present (a .git dir — a real checkout shape).
    present = tmp_path / "sparkrun"
    (present / ".git").mkdir(parents=True)
    monkeypatch.setattr(apply_patches, "SPARKRUN_DIR", present)
    rc = apply_patches.main(["--check"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["sparkrun"]["ok"] is True, out["sparkrun"]


# ── BD-3 ────────────────────────────────────────────────────────────────────

def test_bd3_zero_apply_must_report_already_applied(tmp_path, monkeypatch):
    """LAW (BD-3): an apply run that applied nothing stays a success but
    REPORTS itself as 'already applied (skipped)' — a distinguishable
    status — so no caller can render it 'applied'. A re-install that
    applies nothing printing 'applied' erases the only visible signal that
    the carrier was ALREADY there (the 0014 incident's hiding place).

    Shipped: apply_set's apply-mode dict carries `status`, and
    bootstrap.sh's patch stage renders THAT string instead of an
    exit-code 'applied' (same commit's sibling hunk)."""
    pdir, target = _make_synthetic_set(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "audit-synthetic", pdir)

    first = apply_patches.apply_set("audit-synthetic", target, check=False)
    assert first["ok"] is True and first["applied_count"] == 1

    second = apply_patches.apply_set("audit-synthetic", target, check=False)
    assert second["ok"] is True, "idempotent re-apply stays a success"
    assert second["applied_count"] == 0, "…and nothing was applied"
    assert all(p.get("skipped") == "already in history"
               for p in second["patches"])
    # The no-op must be REPORTED, not merely inferable from a count a
    # discard-the-JSON caller never reads:
    assert second.get("status") == "already applied (skipped)", second


# ── BD-4 ────────────────────────────────────────────────────────────────────

def test_bd4_longer_colliding_tag_must_not_satisfy_the_pin(tmp_path):
    """LAW (BD-4): a checkout on v1.0.20 does NOT satisfy a v1.0.2 pin.

    t_782a7562 re-derives HOW the row gets there. The old matcher read
    `git describe --tags HEAD` and required the name to be the pin — a
    name-shape check. A name is not a verdict: upstream cuts a canary tag on
    the very commit it releases, and describe picks between them by its own
    precedence, which is how a healthy v1.1.1-plus-carrier runtime was
    reported off-pin. The verdict is now the pinned tag's ANCESTRY plus the
    commit SET above it: v1.0.2 IS an ancestor of a v1.0.20 checkout, so the
    upstream commits riding above the pin are what call it drifted. Fully
    stubbed: nothing execs; the test asserts the exact argvs the stub
    received."""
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
            stdout = ""

        r = R()
        if "describe" in argv:
            r.stdout = "v1.0.20-3-g1234567\n"
        elif "merge-base" in argv:
            pass                        # 0: v1.0.2 IS an ancestor of HEAD
        elif "log" in argv:
            # v1.0.2..HEAD: two upstream commits that shipped in 1.0.20,
            # then the carrier. Only the last one is a carrier patch.
            r.stdout = (subject + "\n"
                        "upstream: a fix that shipped in 1.0.20\n"
                        "upstream: another 1.0.20 fix\n")
        return r

    res = doctor_hermes_runtime.check_runtime_pin(
        hermes_root=tmp_path / "runtime", _runner=stub_runner,
        runtime_versions=rv, patches_dir=tmp_path / "patches")

    # Stub-call proof: the ancestry read first, the commit set second, and the
    # NAME last and only once the verdict was already red — no argv reached a
    # binary, and no argv is an unfiltered describe.
    assert [c[3:] for c in calls] == [
        ["merge-base", "--is-ancestor", "v1.0.2", "HEAD"],
        ["log", "v1.0.2..HEAD", "--format=%s"],
        ["describe", "--tags", "--match", "v*", "HEAD"]]
    assert res["ok"] is False, res       # LAW: drifted tag = drifted runtime
    assert "not carrier" in res["detail"]
    assert "upstream: a fix that shipped in 1.0.20" in res["detail"]
    assert "v1.0.2" in res["detail"]
    # The name still SHOWN on the red row is the v-matched one, for the
    # operator's eye only.
    assert "v1.0.20-3-g1234567" in res["detail"]
