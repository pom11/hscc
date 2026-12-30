"""t_82412340 — the installed payload must carry the carrier MANIFEST.

The runtime-pin row (``doctor_hermes_runtime.check_runtime_pin``) decides
green from the pinned tag's ANCESTRY plus the commit SET above it
(t_782a7562). The SET needs the carrier manifest — the derived ``Subject:``
of every ``patches/hermes/*.patch`` — and the deployed tree shipped none:
``runtime-versions.json`` rides inside ``hscc-bootstrap`` so the deployed row
HAS the pin, while ``patches/`` is not in ``DEFAULT_PAYLOAD`` so it has no
manifest. With one known subject (`CARRIER_0021_SUBJECT`) the row cannot tell
a carrier commit from a foreign one, so PR #1208's foreign-commit face was
skipped there and a runtime that had quietly pulled upstream above the pin
stayed GREEN, reporting only how much it could not attribute.

So the install pass now emits the manifest next to the payload —
``<plugins>/patches/hermes/subjects.txt`` — derived by the same
``apply_patches.patch_subjects`` the row reads. These cases own four things:

* the emission is the DERIVATION, never a hand-written list (the
  2.5-cutover class of bug is a manifest that drifts from its series);
* a payload with no readable source series emits NOTHING rather than an
  empty manifest — an empty one would read as "zero carriers" and green a
  row that is actually blind, while an absent one keeps today's honest
  green-with-count;
* the sidecar never invents drift against itself, because the repo does not
  ship the file it generates;
* a manifest that EXISTS but cannot be READ is the reader's raise (never a
  silent ``[]``) and the row's honest FAIL — a doctor row converts the
  fault, it does not raise out of the run (review r1).

The row's own logic is deliberately NOT re-decided here: a manifest genuinely
absent must still report UNVERIFIED (see
``test_missing_manifest_still_reports_unverified``), and a payload that has
one must go RED on a foreign commit above the pin — the posture that was
unreachable before this fix.
"""

import importlib
import json
import os
import subprocess

import pytest

import apply_patches
import install_payload as ip

import test_runtime_pin_tag_identity_t_782a7562 as tag_identity

TAG = tag_identity.TAG
CARRIER = tag_identity.CARRIER


def _repo(tmp_path, subjects=CARRIER):
    """A fake SOURCE repo: a payload entry + a carrier patch series."""
    repo = tmp_path / "repo"
    boot = repo / "hscc-bootstrap"
    boot.mkdir(parents=True)
    (boot / "doctor_hermes_runtime.py").write_text("x = 1\n")
    (boot / "runtime-versions.json").write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"repo": "x/y", "tag": TAG}}}))
    pdir = repo / "patches" / "hermes"
    pdir.mkdir(parents=True)
    for i, s in enumerate(subjects):
        (pdir / f"{i:04d}-x.patch").write_text(
            f"From 000\nSubject: [PATCH] {s}\n\nbody\n")
    return repo


def _manifest(plugins):
    return apply_patches.emitted_manifest_path(
        plugins / ip.CARRIER_MANIFEST_DIR)


# ── the emission ────────────────────────────────────────────────────────────

def test_install_emits_the_derived_manifest(tmp_path):
    """The payload gets a manifest, so the row's own default path resolves."""
    repo, plugins = _repo(tmp_path), tmp_path / "plugins"
    res = ip.install_payload(repo, plugins, ["hscc-bootstrap"])

    assert res["installed"] == ["hscc-bootstrap"], res
    man = _manifest(plugins)
    assert man.is_file(), "the deployed tree must carry the carrier manifest"
    assert man.read_text().splitlines() == CARRIER, \
        "the manifest is the derived subject list, one subject per line"
    # The row's default manifest path is <deployed root>/patches/hermes — the
    # directory the emission creates, which is why no new path convention is
    # needed between the writer and the reader.
    assert man.parent == plugins / "patches" / "hermes"
    assert res["carrier_manifest"]["subjects"] == len(CARRIER), res


def test_emitted_manifest_equals_the_repo_s_own_derivation(tmp_path):
    """The DERIVATION PIN: emission == ``patch_subjects(patches/hermes)``.

    For the repo's OWN 15-patch series, not just a fixture: a
    ``subjects.txt`` that drifts from the ``.patch`` files is precisely the
    bug class a hand-maintained copy would introduce, and it would green the
    runtime-pin row against commits that are not the carrier.
    """
    repo_root = ip.Path(__file__).resolve().parents[2]
    source = repo_root / "patches" / "hermes"
    expected = apply_patches.patch_subjects(source)
    assert len(expected) >= 15, \
        f"{source} should carry the shipped carrier series, got {len(expected)}"

    plugins = tmp_path / "plugins"
    ip.install_payload(repo_root, plugins, ["hscc-bootstrap"])
    written = _manifest(plugins).read_text().splitlines()
    assert written == expected, \
        "the emitted manifest must be patch_subjects() output verbatim"


def test_a_source_without_patches_emits_nothing(tmp_path):
    """Never fabricate a manifest — an empty one would GREEN a blind row.

    The payload re-installing from a deployed tree (no ``patches/`` on the
    source side) is the shape that must leave the manifest ABSENT: the row
    then keeps today's honest green-with-count instead of reading "zero
    carriers, nothing foreign above the pin" and passing.
    """
    repo = _repo(tmp_path)
    pdir = repo / "patches" / "hermes"
    for f in pdir.iterdir():
        f.unlink()
    plugins = tmp_path / "plugins"

    res = ip.install_payload(repo, plugins, ["hscc-bootstrap"])
    assert not _manifest(plugins).exists(), \
        "an empty manifest would read as a verified zero-carrier series"
    assert res["carrier_manifest"]["subjects"] == 0, res


# ── the sidecar must not fight the drift guard / the fixed point ────────────

def test_reinstall_reports_neither_drift_nor_a_second_write(tmp_path):
    """Convergence (t_76bb199c) and the drift guard (GAP-E-1) both apply to a
    DERIVED file the repo itself does not ship.

    Without the sidecar carve-out the deployed ``subjects.txt`` would have no
    counterpart on the source side, every bootstrap would flag its own
    derived file as operator drift, and the entry would never reach the
    byte-identical fixed point.
    """
    repo, plugins = _repo(tmp_path), tmp_path / "plugins"
    ip.install_payload(repo, plugins, ["hscc-bootstrap"], ts="A")
    man = _manifest(plugins)
    stamp_a = man.stat().st_mtime_ns

    res = ip.install_payload(repo, plugins, ["hscc-bootstrap"], ts="B")
    assert res["drifted"] == [] and res["drift_detected"] is False, res
    assert res["installed"] == [], \
        "an unchanged deployed entry must stay a no-op, manifest included"
    assert man.stat().st_mtime_ns == stamp_a, \
        "the manifest is written only when it actually changes"


def test_a_stale_deployed_manifest_is_refreshed_without_drift(tmp_path):
    """An old payload's manifest must not survive into the new series."""
    repo, plugins = _repo(tmp_path), tmp_path / "plugins"
    man = _manifest(plugins)
    man.parent.mkdir(parents=True)
    man.write_text("fix(kanban): a subject nobody shipped\n")

    res = ip.install_payload(repo, plugins, ["hscc-bootstrap"])
    assert man.read_text().splitlines() == CARRIER, \
        "a stale manifest left in place would verify the wrong series"
    assert res["drifted"] == [] and res["drift_detected"] is False, res


def test_a_deployed_manifest_survives_a_sourceless_reinstall(tmp_path):
    """A source that cannot derive anything must leave the existing manifest
    alone (and must not call it drift).

    This is the payload-installing-payload case: clearing or redding the
    manifest here would blind the row on a machine that currently reads it.
    """
    repo, plugins = _repo(tmp_path), tmp_path / "plugins"
    ip.install_payload(repo, plugins, ["hscc-bootstrap"], ts="A")
    for f in (repo / "patches" / "hermes").iterdir():
        f.unlink()

    res = ip.install_payload(repo, plugins, ["hscc-bootstrap"], ts="B")
    assert man_ok(plugins), "the emitted manifest must survive a sourceless pass"
    assert res["drifted"] == [] and res["drift_detected"] is False, res


def man_ok(plugins):
    return _manifest(plugins).read_text().splitlines() == CARRIER


def test_write_reports_a_failed_manifest_honestly(tmp_path):
    """A manifest that cannot be written is a REPORTED failure, never a
    success — and it still raises nothing, so a derived sidecar can never
    abort an install."""
    if os.geteuid() == 0:
        pytest.skip("root ignores directory modes — nothing to block here")
    repo, plugins = _repo(tmp_path), tmp_path / "plugins"
    blocked = plugins / "patches"
    blocked.mkdir(parents=True)
    blocked.chmod(0o500)                        # readable, not writable
    try:
        res = ip.write_carrier_manifest(repo, plugins)
    finally:
        blocked.chmod(0o700)
    # The derivation DID succeed — it is the WRITE that could not. Both facts
    # must be in the record: an install that reports `subjects: 2` with no
    # error would tell the operator the deployed row can now see the carrier
    # when it cannot.
    assert res["subjects"] == len(CARRIER) and res["error"], res
    assert not _manifest(plugins).exists(), res


# ── the shared reader: one function, both surfaces ─────────────────────────

def test_the_reader_resolves_both_surfaces(tmp_path):
    """``patch_subjects`` is the row's ONE predicate, so it must answer for a
    directory of patch BODIES and for a directory holding only the emitted
    manifest — and answer ``[]``, not raise, for a directory with neither.

    The payload was blind precisely because the reader only understood the
    first shape. It must not grow a second reader on the payload side: a
    second derivation is how a manifest drifts from its series.
    """
    bodies = tmp_path / "checkout-side"
    bodies.mkdir()
    for i, s in enumerate(CARRIER):
        (bodies / f"{i:04d}-x.patch").write_text(
            f"From 000\nSubject: [PATCH] {s}\n\nbody\n")
    assert apply_patches.patch_subjects(bodies) == CARRIER

    emitted = tmp_path / "payload-side"
    emitted.mkdir()
    apply_patches.emitted_manifest_path(emitted).write_text(
        "\n".join(CARRIER) + "\n")
    assert apply_patches.patch_subjects(emitted) == CARRIER, \
        "the deployed row reads through this same function"

    assert apply_patches.patch_subjects(tmp_path / "nothing") == []


def test_a_deployed_tree_cannot_re_emit_its_own_manifest(tmp_path):
    """The writer seeds from patch BODIES only.

    A pass whose SOURCE is a deployed tree (``patches/hermes`` holding just
    the subjects a previous pass emitted) must emit nothing. Re-emitting a
    read-back would make the manifest self-perpetuating — it would survive a
    changed carrier series forever, which is the drift this file's
    derivation pin exists to catch.
    """
    payload = tmp_path / "plugins"
    _repo(tmp_path)
    ip.install_payload(tmp_path / "repo", payload, ["hscc-bootstrap"])
    _manifest(payload).write_text("fix(kanban): a subject nobody shipped\n")

    res = ip.write_carrier_manifest(payload, tmp_path / "second")
    assert res == {"subjects": 0, "path": None, "error": None}, res
    assert not _manifest(tmp_path / "second").exists(), res


# ── the row over a real git repo: the posture that was unreachable ─────────

def _deployed_tree(tmp_path, manifest=True):
    """The two facts as an INSTALLED payload sees them (deployed root =
    ``tmp_path``: the pin rides in ``hscc-bootstrap``, the manifest at
    ``patches/hermes/subjects.txt``)."""
    rv, pdir = tag_identity._pin_files(tmp_path, manifest=False)
    if manifest:
        pdir.mkdir(parents=True, exist_ok=True)
        apply_patches.emitted_manifest_path(pdir).write_text(
            "\n".join(CARRIER) + "\n")
    else:
        pdir.rmdir()                             # the fan-out with NO manifest
    return rv, pdir


def _row(repo, rv, pdir):
    import doctor_hermes_runtime as dhr
    return dhr.check_runtime_pin(repo, _runner=dhr._run,
                                 runtime_versions=rv, patches_dir=pdir)


def test_installed_payload_with_manifest_goes_red_on_a_foreign_commit(tmp_path):
    """RED-FIRST, and the point of the whole card.

    Before the emission the installed payload had no manifest, so a foreign
    commit above the pin was UNVERIFIED — reported, and green. With the
    manifest shipped, the same checkout is the same fault the repo-side row
    already reddened (``test_foreign_commit_above_the_pin_is_red``).
    """
    repo = tag_identity._make_repo(tmp_path)
    tag_identity._commit(repo, "upstream: the release commit")
    tag_identity._git(repo, "tag", TAG)
    tag_identity._commit(repo, "chore: hand edit on the runtime box")
    tag_identity._carrier_on_top(repo)
    rv, pdir = _deployed_tree(tmp_path)

    res = _row(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "not carrier" in res["detail"]
    assert "chore: hand edit" in res["detail"]
    assert "UNVERIFIED" not in res["detail"], \
        "a payload that can see the manifest has nothing left unverified"


def test_installed_payload_with_manifest_stays_green(tmp_path):
    """The healthy installed machine: pin + exactly the carrier → green, and
    it names the surface it read (the manifest path is already in the
    vocabulary of this row's detail)."""
    repo = tag_identity._make_repo(tmp_path)
    tag_identity._commit(repo, "upstream: the release commit")
    tag_identity._git(repo, "tag", TAG)
    tag_identity._carrier_on_top(repo)
    rv, pdir = _deployed_tree(tmp_path)

    res = _row(repo, rv, pdir)
    assert res["ok"] is True, res
    assert f"all {len(CARRIER)} carrier" in res["detail"], res
    assert TAG in res["detail"]


def test_missing_manifest_still_reports_unverified(tmp_path):
    """The branch must NOT disappear into a silent pass.

    A payload installed before this fix (or from a source with no series) has
    no manifest at all. It keeps today's honest green-with-count and the
    named 0021 carrier — never a pass that pretends the series was verified.
    """
    repo = tag_identity._make_repo(tmp_path)
    tag_identity._commit(repo, "upstream: the release commit")
    tag_identity._git(repo, "tag", TAG)
    tag_identity._commit(repo, apply_patches.CARRIER_0021_SUBJECT)
    tag_identity._commit(repo, "upstream: a fix that shipped later")
    rv, pdir = _deployed_tree(tmp_path, manifest=False)
    assert not pdir.exists()

    res = _row(repo, rv, pdir)
    assert res["ok"] is True, res
    assert "UNVERIFIED" in res["detail"] and "1 other commit" in res["detail"], res
    assert str(pdir) in res["detail"], \
        "the row must name the surface it read — the manifest path it could not"


def test_an_unreadable_manifest_file_raises_from_the_reader(tmp_path):
    """The RAISE ARM, exercised — with a fault injected identically on
    every OS (review r1, items 1+2).

    The shape this file first shipped chmod'd the DIRECTORY, and the two
    platforms disagree on it: macOS answers ``is_file()`` False and takes
    the absent-manifest arm (a false green that never reached the raise),
    while Linux's ``stat`` propagates the EACCES and the case dies. A
    mode-000 FILE is the deterministic shape: ``is_file()`` is a stat
    through a readable parent, so it says True everywhere, and the READ
    then raises everywhere (for any non-root user — root ignores modes).

    What must not happen is the fault collapsing into ``[]``: an empty
    list is the VERIFIED zero-carrier answer, and a row reading one
    greens a checkout whose carrier it cannot enumerate.
    """
    if os.geteuid() == 0:
        pytest.skip("root reads mode-000 files — no fault to inject")
    pdir = tmp_path / "payload-side"
    pdir.mkdir()
    man = apply_patches.emitted_manifest_path(pdir)
    man.write_text("\n".join(CARRIER) + "\n")
    man.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            apply_patches.read_emitted_subjects(pdir)
        with pytest.raises(PermissionError):
            apply_patches.patch_subjects(pdir)
    finally:
        man.chmod(0o644)
    # The mode was the fault, not the fixture: the same call now resolves.
    assert apply_patches.patch_subjects(pdir) == CARRIER


def test_an_unreadable_manifest_fails_the_row_without_raising_out(tmp_path):
    """A doctor row may be RED, may be UNVERIFIED — it may not be a
    traceback (review r1, item 2).

    End-to-end at the reviewed head, the reader's raise escaped
    ``check_runtime_pin`` and killed the whole doctor run, printing no
    rows at all. The row must convert that fault into an honest NON-PASS:
    fail, naming the surface and the OS error.

    This is deliberately NOT the absent-manifest posture above:
    green-with-count is reserved for a manifest that was never there.
    One that is present and locked away is a fault the operator fixes,
    not a state to certify.
    """
    if os.geteuid() == 0:
        pytest.skip("root reads mode-000 files — no fault to inject")
    repo = tag_identity._make_repo(tmp_path)
    tag_identity._commit(repo, "upstream: the release commit")
    tag_identity._git(repo, "tag", TAG)
    tag_identity._commit(repo, apply_patches.CARRIER_0021_SUBJECT)
    tag_identity._commit(repo, "upstream: a fix that shipped later")
    rv, pdir = _deployed_tree(tmp_path)
    man = apply_patches.emitted_manifest_path(pdir)
    man.chmod(0o000)
    try:
        res = _row(repo, rv, pdir)                 # pre-fix: PermissionError escapes
    finally:
        man.chmod(0o644)
    assert isinstance(res, dict) and res["ok"] is False, res
    assert str(pdir) in res["detail"], \
        "the row must name the surface it read — the manifest it could not"
    assert "carrier patch" in res["detail"], res
