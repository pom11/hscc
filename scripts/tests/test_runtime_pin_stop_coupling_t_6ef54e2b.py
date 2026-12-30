"""Pin the release gate's stop patterns to the product's own RED details.

``scripts/release_check.py`` row 6 decides whether a bootstrap run CLEARLY
stopped the operator by grepping its log for
``RUNTIME_PIN_STOP_PATTERNS`` — wording that belongs to the product, not to
that script: it is what
``hscc-bootstrap/doctor_hermes_runtime.check_runtime_pin`` prints. t_782a7562
renamed that row's behind-face message and hand-copied the result into the
tuple, verified by reading — and no test was left behind, so the NEXT rename
on the product side makes row 6 blind to the stop exactly the way the first
one nearly did.

This file closes the coupling so it bites whichever side drifts:

  * every RED detail ``check_runtime_pin`` produces (built by calling the
    product over a real throwaway git checkout — never a hand-written
    string) contains at least one stop pattern;
  * NO green detail contains one — a gate that reads a healthy row as a
    clear stop is the same bug inverted. This half bit while this file was
    authored: the green line "carries all N carrier patch(es) above <tag>"
    contained the loose ``"carrier patch"`` pattern, so a HEALTHY doctor row
    counted to row 6 as a stop line.

The load is cross-leg by design and the leg rules make it safe: one pytest
process runs with ``scripts/tests`` as its dir, ``release_check.py`` has
always been path-loaded here (``test_release_check.py``), and the
hscc-bootstrap side is path-loaded too — its two sibling names
(``doctor_rows``, ``apply_patches``; the second only imported at CALL time)
are pre-registered under exactly those bare names via ``sys.modules``. No
``hscc-bootstrap`` dir ever enters ``sys.path``, so no bootstrap-side name
shadows anything this leg imports, and neither bare name is loaded by any
other file in this leg or shadows a ``scripts/`` module (checked at
t_6ef54e2b).
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BOOT = REPO / "hscc-bootstrap"

#: The pin a fabricated runtime-versions.json declares. Any real release tag
#: shape works — check_runtime_pin never version-compares, only resolves.
PIN = "v2.25.0"

#: One carrier-patch fixture subject. ``git commit -m`` and
#: ``patch_subject`` (the product's own parser over the .patch text below)
#: both derive this exact string, which is the point: the fixture history is
#: a REAL git history, so the product decides green/red on real git output.
CARRIER = "fix(kanban): fixture carrier"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_doctor():
    # Pre-register the TWO bare names check_runtime_pin resolves, nothing
    # else (docstring above).
    for bare in ("doctor_rows", "apply_patches"):
        if bare not in sys.modules:
            _load(BOOT / f"{bare}.py", bare)
    return _load(BOOT / "doctor_hermes_runtime.py",
                 "doctor_hermes_runtime_stop_coupling")


release_check = _load(REPO / "scripts" / "release_check.py",
                      "release_check_stop_coupling")
doctor = _load_doctor()
apply_patches = sys.modules["apply_patches"]


def _runner(argv):
    """The real subprocess runner, as ``_default`` but without the
    under_pytest refusal — every git call here hits a throwaway tmp_path."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=60)


def _git_ok(repo: Path, *args: str) -> None:
    r = _runner(["git", "-C", str(repo), *args])
    assert r.returncode == 0, f"git {' '.join(args)} failed: {r.stderr}"


def _make_checkout(where: Path) -> Path:
    repo = where / "agent"
    repo.mkdir(parents=True)
    _git_ok(repo, "init", "-q", "-b", "main")
    _git_ok(repo, "config", "user.email", "fixture@example.invalid")
    _git_ok(repo, "config", "user.name", "fixture")
    return repo


def _commit(repo: Path, subject: str, nth: int) -> None:
    (repo / f"c{nth}.txt").write_text(f"commit {nth}\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", subject)


def _pin_file(where: Path) -> Path:
    rv = where / "runtime-versions.json"
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"tag": PIN}}}))
    return rv


def _patches_dir(where: Path, subjects: list) -> Path:
    """Real format-patch-shaped files through the product's OWN parser:
    ``check_runtime_pin`` derives its manifest via
    ``apply_patches.patch_subjects``, so the fixture is only honest if a
    Subject: line with a [PATCH n/N] prefix is what it reads."""
    pdir = where / "patches"
    pdir.mkdir()
    for i, s in enumerate(subjects):
        (pdir / f"{i:04d}-fixture.patch").write_text(
            f"Subject: [PATCH {i + 1}/{len(subjects)}] {s}\n\nfixture body\n",
            encoding="utf-8")
    return pdir


def _check(repo: Path, where: Path, pdir: Path = None) -> dict:
    return doctor.check_runtime_pin(
        hermes_root=repo, _runner=_runner,
        runtime_versions=_pin_file(where),
        # A missing/empty dir is the manifest_missing face (the installed
        # payload ships no patches/, t_4d99f345).
        patches_dir=pdir if pdir is not None else where / "no-patches")


# ── the five RED faces of check_runtime_pin ─────────────────────────────────

def _red_cannot_read(where: Path) -> dict:
    # The 'behind' arm of row 6's fixture has this shape: the pin tag was
    # never fetched, so the merge-base argv dies on an unresolvable revision
    # (git rc 128), not the not-ancestor rc 1.
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    return _check(repo, where, _patches_dir(where, [CARRIER]))


def _red_behind(where: Path) -> dict:
    # The face a user WITH fetched tags actually gets: the pin tag resolves,
    # HEAD sits under it — rc 1, a real not-ancestor.
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _commit(repo, "release commit above the pin", 1)
    _git_ok(repo, "tag", PIN, "HEAD")
    _git_ok(repo, "checkout", "-q", "--detach", "HEAD~1")
    return _check(repo, where, _patches_dir(where, [CARRIER]))


def _red_carrier_missing(where: Path) -> dict:
    # On the pin, but none of the carrier's subjects are in the history.
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _git_ok(repo, "tag", PIN)
    return _check(repo, where, _patches_dir(where, [CARRIER]))


def _red_foreign(where: Path) -> dict:
    # The carrier is there and a commit that is NOT a carrier rides above the
    # pin — the drift the ancestry rewrite moved BD-4 into (t_e154cfd7).
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _commit(repo, CARRIER, 1)
    _commit(repo, "operator commit above the pin", 2)
    _git_ok(repo, "tag", PIN, "HEAD~2")
    return _check(repo, where, _patches_dir(where, [CARRIER]))


def _red_unreadable_manifest(where: Path) -> dict:
    # The installed payload has a manifest that cannot be read (mode 000).
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _commit(repo, CARRIER, 1)
    _git_ok(repo, "tag", PIN, "HEAD~1")
    pdir = where / "patches"
    pdir.mkdir()
    manifest = pdir / apply_patches.CARRIER_SUBJECTS_MANIFEST
    manifest.write_text(CARRIER + "\n")
    manifest.chmod(0)
    try:
        return _check(repo, where, pdir)
    finally:
        manifest.chmod(0o600)


# ── the two GREEN details row 6 must NOT read as a stop ─────────────────────

def _green_carried(where: Path) -> dict:
    # Healthy checkout-side row: pin under HEAD, exactly the carrier above.
    # Its detail names the carrier count — see RUNTIME_PIN_STOP_PATTERNS on
    # why "carrier patch" was not a safe pattern.
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _commit(repo, CARRIER, 1)
    _git_ok(repo, "tag", PIN, "HEAD~1")
    return _check(repo, where, _patches_dir(where, [CARRIER]))


def _green_manifest_missing(where: Path) -> dict:
    # The installed-payload shape (t_4d99f345): no patches/ ships, so only
    # the named 0021 carrier is provable and the row greens UNVERIFIED.
    repo = _make_checkout(where)
    _commit(repo, "base", 0)
    _commit(repo, apply_patches.CARRIER_0021_SUBJECT, 1)
    _git_ok(repo, "tag", PIN, "HEAD~1")
    return _check(repo, where)


RED_FACES = [_red_cannot_read, _red_behind, _red_carrier_missing,
             _red_foreign, _red_unreadable_manifest]
GREEN_FACES = [_green_carried, _green_manifest_missing]


@pytest.mark.parametrize("face", RED_FACES,
                         ids=[f.__name__[4:] for f in RED_FACES])
def test_every_red_detail_matches_a_stop_pattern(face, tmp_path):
    res = face(tmp_path)
    assert res["ok"] is False, (
        f"the fixture for {face.__name__} went GREEN — the face stopped "
        "existing and this file cannot pin a string the product no longer "
        "prints")
    assert any(pat in res["detail"]
               for pat in release_check.RUNTIME_PIN_STOP_PATTERNS), (
        f"row 6 would call this REAL stop 'never happened' — no "
        "RUNTIME_PIN_STOP_PATTERNS entry matches the product's detail: "
        f"{res['detail']!r}")


@pytest.mark.parametrize("face", GREEN_FACES,
                         ids=[f.__name__[4:] for f in GREEN_FACES])
def test_no_green_detail_matches_a_stop_pattern(face, tmp_path):
    res = face(tmp_path)
    assert res["ok"] is True, (
        f"the fixture for {face.__name__} went RED: {res['detail']!r}")
    for pat in release_check.RUNTIME_PIN_STOP_PATTERNS:
        assert pat not in res["detail"], (
            f"healthy detail {res['detail']!r} contains the stop pattern "
            f"{pat!r} — row 6 would read a HEALTHY doctor row as a clear "
            "stop")


def test_no_pattern_is_dead(tmp_path):
    """Every pattern must fire on some real red detail.

    The green test keeps the patterns from over-matching; this keeps them
    from being padded: a pattern no product detail ever produces makes a
    rename LOOK covered while the face it supposedly matches is blind."""
    details = [face(tmp_path / f"face{i}")["detail"]
               for i, face in enumerate(RED_FACES)]
    for pat in release_check.RUNTIME_PIN_STOP_PATTERNS:
        assert any(pat in d for d in details), (
            f"dead stop pattern {pat!r}: no red detail of "
            "check_runtime_pin contains it")
