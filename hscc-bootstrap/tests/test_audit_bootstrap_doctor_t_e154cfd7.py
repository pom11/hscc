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

@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_e154cfd7 BD-1: apply_set fails the documented-empty sparkrun "
    "set as a missing-directory environment fault (apply_patches.py:143-150 "
    "fires; the :152-154 quiet-success branch is unreachable because git "
    "cannot track an empty dir, so no checkout has the directory)"))
def test_bd1_documented_empty_set_applies_as_noop(tmp_path, capsys):
    """LAW (BD-1): a set documented as intentionally empty
    (MANIFEST.md:77-79 — 'sparkrun/ — Empty — all sparkrun patches landed
    upstream') must apply as a quiet no-op, rc 0 — never 'reported
    issues' on every bootstrap of every machine that has ~/sparkrun.

    (Audit evidence that no checkout can hold the dir: `git ls-files
    patches/sparkrun` returns 0 rows — recorded in the audit doc BD-1.)"""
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

@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_e154cfd7 BD-2: bare --check 'all sets' mode can never exit 0 "
    "— both sparkrun branches of apply_patches.py:289-310 are structurally "
    "red (absent -> 'not found'; present -> BD-1's missing-dir fault)"))
def test_bd2_bare_check_exits_zero_on_a_healthy_machine(tmp_path, monkeypatch,
                                                        capsys):
    """LAW (BD-2): the advertised bare `--check` 'dry-run all sets' mode
    (apply_patches.py:9) must exit 0 on a healthy machine — a
    documented-empty set never turns the fleet-wide dry-run red, whether
    ~/sparkrun is absent (an optional checkout of an empty set is not a
    fault) or present (BD-1's no-op law).

    The hermes leg is stubbed GREEN so the rc under test is the sparkrun
    leg + the aggregate only."""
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

@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_e154cfd7 BD-3: a re-apply that applies nothing returns the "
    "same ok:true an ok-fresh-apply returns, and bootstrap.sh:813-814 "
    "renders ok from the exit code alone — printing 'hermes patches "
    "applied' over a zero-apply run"))
def test_bd3_zero_apply_must_report_already_applied(tmp_path, monkeypatch):
    """LAW (BD-3): an apply run that applied nothing stays a success but
    must REPORT itself as 'already applied (skipped)' — a distinguishable
    status — so no caller can render it 'applied'. A re-install that
    applies nothing printing 'applied' erases the only visible signal that
    the carrier was ALREADY there (the 0014 incident's hiding place)."""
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

@pytest.mark.xfail(strict=True, reason=(
    "AUDIT t_e154cfd7 BD-4: doctor_hermes_runtime.py:174 accepts any tag "
    "that string-prefixes the pin (described.startswith(tag)) — "
    "v1.0.20-3-g1234567 satisfies pin v1.0.2 as a green row"))
def test_bd4_longer_colliding_tag_must_not_satisfy_the_pin(tmp_path):
    """LAW (BD-4): the row's whole meaning is 'the runtime sits ON the
    pinned tag' — the matcher must be a TAG match, not a string prefix.
    A checkout describing v1.0.20-3-g1234567 against pin v1.0.2 must
    render as drifted (ok False). Fully stubbed: nothing execs; the test
    asserts the exact argvs the stub received."""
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

    # Stub-call proof: only the two git reads were attempted, both aimed at
    # the fake root — no argv reached a binary.
    assert [c[-3:] for c in calls] == [
        ["describe", "--tags", "HEAD"], ["log", "v1.0.2..HEAD", "--format=%s"]]
    assert res["ok"] is False, res       # LAW: drifted tag = drifted runtime
