"""t_782a7562 — the runtime-pin row over REAL temporary git repositories.

The sibling suite (t_ca46414d) scripts a fake git runner, which is exactly how
the defect slipped through: the fake answered `git describe` with one
convenient name, while a real upstream release commit answers with TWO —
upstream cuts its canary tag on the very commit it releases, and
`git describe` breaks that tie by its own precedence. Measured on a healthy
2.25.0 install (pin v1.1.1 + the 15 carrier commits), the row read

    runtime describes 'canary.20261224T205128Z-v1.1.1-15-g<sha>', not the
    pinned v1.1.1

and told the operator to check out a new branch and re-apply the carrier —
rebuilding a good install.

So every case here builds a throwaway repo with real commits and real tags and
runs the row's own git reads against it (`_runner=dhr._run`, the module's real
runner — never the operator's checkout, which stays out of reach because every
path here is a tmp_path). The verdict must come from the pinned tag's
ANCESTRY plus the commit SET above it; a name may only ever be displayed.
"""

import json
import subprocess

import doctor_hermes_runtime as dhr

TAG = "v9.9.9"
#: The shipped trap: upstream's canary name for the SAME commit as the release
#: tag, created first (which is the order a canary precedes a release).
CANARY = "canary.20261224T205128Z-v9.9.9"
CARRIER = ["fix(kanban): alpha", "feat(kanban): beta"]


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"git {' '.join(args)}: {r.stderr.strip()}"
    return r.stdout.strip()


def _make_repo(tmp_path, name="checkout"):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    # Hermetic identity + no signing: the suite must commit the same way on a
    # machine whose user config signs commits or names someone else.
    _git(repo, "config", "user.email", "suite@example.invalid")
    _git(repo, "config", "user.name", "suite")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit(repo, subject):
    with (repo / "f.txt").open("a") as f:
        f.write(subject + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def _pin_files(tmp_path, subjects=CARRIER, tag=TAG, manifest=True):
    """The two repo-side facts: the pin, and the carrier manifest.

    manifest=False reproduces the INSTALLED payload (the ~/.hermes/plugins
    fan-out ships an empty/absent patches/hermes), where only the named 0021
    carrier is checkable.
    """
    rv = tmp_path / "runtime-versions.json"
    rv.parent.mkdir(parents=True, exist_ok=True)
    rv.write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"repo": "x/y", "tag": tag}}}))
    pdir = tmp_path / "patches" / "hermes"
    pdir.mkdir(parents=True)
    for i, s in enumerate(subjects if manifest else []):
        (pdir / f"{i:04d}-x.patch").write_text(
            f"From 000\nSubject: [PATCH] {s}\n\nbody\n")
    return rv, pdir


def _check(repo, rv, pdir):
    return dhr.check_runtime_pin(repo, _runner=dhr._run,
                                 runtime_versions=rv, patches_dir=pdir)


def _carrier_on_top(repo, subjects=CARRIER):
    for s in subjects:
        _commit(repo, s)


# ── the defect: two tags, one commit ────────────────────────────────────────

def test_two_tags_on_one_commit_do_not_redden_the_row(tmp_path):
    """RED on main: the pin + canary on one commit, carrier on top.

    The old matcher read `git describe --tags HEAD` as the verdict, and
    describe answered with the canary name, so a runtime that IS the pinned
    tag plus the carrier was reported off-pin. Now the verdict is
    ancestry + commit set, and the canary name may not even appear.
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", CANARY)
    _git(repo, "tag", TAG)
    _carrier_on_top(repo)
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is True, res
    assert TAG in res["detail"], res
    assert CANARY not in res["detail"], \
        "the canary name must never reach the report — the row shows a " \
        "`--match 'v*'` name at most"


def test_verdict_survives_a_describe_that_names_nothing(tmp_path):
    """No version name at all must not redden a checkout the pin sits under.

    The carrier commits are tagged with a NON-version name only, so a
    `--match 'v*'` describe still names the pin (v9.9.9-2-g…). The point is
    the dependency direction: a name is read AFTER the verdict and never
    gates it — a describe that fails entirely still cannot flip ok.
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _carrier_on_top(repo)
    rv, pdir = _pin_files(tmp_path)
    assert _check(repo, rv, pdir)["ok"] is True

    # Now aim the same checkout at a pin whose tag was never fetched: the
    # row goes red on the ANCESTRY read, not on any name.
    rv2, pdir2 = _pin_files(tmp_path / "other", tag="v8.8.8")
    res = _check(repo, rv2, pdir2)
    assert res["ok"] is False and "fetch --tags" in res["fix"], res


# ── a checkout that is really off the pin stays red ─────────────────────────

def test_behind_the_pin_stays_red(tmp_path):
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: older commit")
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _git(repo, "checkout", "-q", "--detach", base)      # HEAD under the pin
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "not at or above" in res["detail"] and TAG in res["detail"]
    assert "checkout -b" in res["fix"] and "apply_patches" in res["fix"]


def test_diverged_from_the_pin_stays_red(tmp_path):
    """A sibling branch that never descends from the pin: ancestry rc 1."""
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: common base")
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _git(repo, "checkout", "-q", "-b", "somewhere-else", "HEAD~1")
    _commit(repo, CARRIER[0])
    _commit(repo, CARRIER[1])
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "not at or above" in res["detail"]


def test_foreign_commit_above_the_pin_is_red(tmp_path):
    """The other half of 'the commits after the pin are the carrier'.

    A commit between the pin and HEAD that is not a carrier patch means this
    is not the carrier branch — something was committed by hand, or upstream
    was pulled in.
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _commit(repo, "chore: hand edit on the runtime box")
    _carrier_on_top(repo)
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "not carrier" in res["detail"]
    assert "chore: hand edit" in res["detail"]
    assert "drifted off the carrier branch" in res["fix"]


def test_carrier_missing_still_red(tmp_path):
    """Half a carrier above the pin is red, as before."""
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _commit(repo, CARRIER[0])                           # 0002 never applied
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "missing" in res["detail"] and "beta" in res["detail"]
    assert "apply_patches" in res["fix"]


def test_upstream_pulled_in_above_the_pin_is_red(tmp_path):
    """BD-4's law, re-expressed without a name.

    Pin v1.0.2, runtime on v1.0.20 + the carrier: the pin IS an ancestor, so
    ancestry alone would pass. The upstream commits riding above the pin are
    what make this red — the class the old name-shape matcher covered, now
    caught by the commit set (a name can be wrong, a commit set cannot).
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: v1.0.2")
    _git(repo, "tag", "v1.0.2")
    _commit(repo, "upstream: a fix that shipped in 1.0.20")
    _commit(repo, "upstream: another 1.0.20 fix")
    _git(repo, "tag", "v1.0.20")
    _carrier_on_top(repo)
    rv, pdir = _pin_files(tmp_path, tag="v1.0.2")

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "not carrier" in res["detail"]
    assert "upstream: a fix that shipped in 1.0.20" in res["detail"]
    assert "v1.0.2" in res["detail"]


def test_pinned_tag_never_fetched_is_red(tmp_path):
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: some other commit")
    _carrier_on_top(repo)
    rv, pdir = _pin_files(tmp_path)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "cannot read the pinned tag" in res["detail"]
    assert "fetch --tags" in res["fix"]


# ── the production face: installed payload, no carrier manifest ─────────────

def test_installed_payload_with_two_tags_stays_green(tmp_path):
    """The path the live 2.25.0 report came through, with the tag trap set.

    The installed payload ships no patches/hermes, so only the named 0021
    carrier is checkable — and the checkout still carries it. The row must be
    green and must say how much it could not attribute.
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", CANARY)
    _git(repo, "tag", TAG)
    import apply_patches
    _commit(repo, apply_patches.CARRIER_0021_SUBJECT + " — the veto hook "
                                                      "before claim")
    _carrier_on_top(repo, ["feat(kanban): later carrier"])
    rv, pdir = _pin_files(tmp_path, manifest=False)

    res = _check(repo, rv, pdir)
    assert res["ok"] is True, res
    assert "UNVERIFIED" in res["detail"]
    assert TAG in res["detail"]
    assert CANARY not in res["detail"]


def test_installed_payload_still_red_without_the_gate(tmp_path):
    repo = _make_repo(tmp_path)
    _commit(repo, "upstream: the release commit")
    _git(repo, "tag", TAG)
    _commit(repo, "feat(kanban): something else")
    rv, pdir = _pin_files(tmp_path, manifest=False)

    res = _check(repo, rv, pdir)
    assert res["ok"] is False, res
    assert "missing" in res["detail"]
