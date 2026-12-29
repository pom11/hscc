"""Repo hygiene: no real operator address may be committed.

pom11/hscc is a PUBLIC repository. During the 2026-08-30 audit an audit report
quoted the live tailnet address and it reached origin before anyone noticed —
the pre-push check that was supposed to catch it grepped the WORKING TREE,
which had already been scrubbed, while the COMMITTED blob still carried the
address.

This test closes that gap for the tracked tree: it scans the files git actually
tracks, so a scrubbed checkout cannot mask a dirty commit. Placeholders are the
documented convention (10.0.0.x for LAN, 100.64.0.1 for tailnet) and are allowed.

The detection lives in ``scripts/address_guard.py``, NOT here, because a second
trigger now has to agree on what counts as a leak: ``.githooks/pre-commit`` runs
the same detector over the STAGED tree at commit time. That hook exists because
this pytest gate only fires when somebody runs the suite — and the 2026-10-08
leak (a ledger tick recording a verbatim ``mount_nfs`` command) was a docs-only
commit that never ran it. The hook's behaviour is exercised in
``test_precommit_address_hook.py``.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# scripts/ is not an importable package (repo dirs here deploy standalone); put
# it on sys.path and import it bare, same as scripts/tests/*.py do.
_SCRIPTS = REPO / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import address_guard  # noqa: E402


def test_no_real_operator_address_in_tracked_files():
    """The gate's verdict: the BLOCKING subset of everything git tracks.

    `blocking()` is the one predicate that decides fail-vs-report for both gates
    and the CI job, and this assertion asks it rather than the raw scan — that is
    what keeps the hook, this suite and the CI backstop from disagreeing about the
    same tree. The subset is addresses + build artefacts + home paths
    (``HOME_PATHS_ENFORCE``, flipped by t_34de41c3) + the operator's own name
    (``OPERATOR_IDENTITIES_ENFORCE``, flipped by t_d42e6d48 on a measured
    zero-finding baseline — see the identity section of
    docs/audits/operator-identity-decision_t_25f7a806.md). That last one is why this
    line is worth reading before you add a file: the name it catches is the one this
    host derives, so a log or transcript committed from here can fail the queue.
    """
    offenders = address_guard.scan_tracked(REPO)

    assert not address_guard.blocking(offenders), (
        "Real operator addresses found in tracked files — this repo is PUBLIC.\n"
        "Use the documented placeholders (10.0.0.x for LAN, 100.64.0.1 for tailnet,"
        f" {address_guard.HOME_PLACEHOLDER} for a home path).\n"
        + "\n".join(offenders[:20])
    )


# ── the home-path class is judged by THIS gate too (t_3480956c) ──────────────
# PR #724 reached origin carrying an interpreter path in changelog.d/t_b0bcc49c.md
# and docs/testing/loadstress-leg.md because this gate had no home-path concept at
# all: a scan for addresses cannot see /Users/<real-user>, and neither could a
# reviewer grepping for addresses. These two tests are anti-vacuity in both
# directions — a planted concrete path must appear in the gate's OWN scan, and the
# shapes the scrub will replace it with must not.
#
# The names are assembled at runtime for the same reason the addresses in
# scripts/tests/test_address_guard.py are: this file is tracked, so the gate scans
# it, and a contiguous real-shaped path here would be the offence it tests for.

_HOME_TRIP = "/Users/" + "hscc-realuser"
_HOME_FIXTURE = "/Users/" + address_guard.FIXTURE_HOME_USER
_HOME_PLACEHOLDER = "/Users/<operator>"


def test_this_gate_reports_a_planted_home_path(tmp_path):
    """The gate is no longer blind: a concrete home path shows up in its scan."""
    (tmp_path / "docs").mkdir()
    leaky = tmp_path / "docs" / "leak.md"

    leaky.write_text(f"venv: {_HOME_TRIP}/.hermes/venv/bin/python\n", encoding="utf-8")
    offenders = address_guard.scan_paths(tmp_path, ["docs/leak.md"])
    assert offenders and address_guard.is_home_offender(offenders[0]), (
        "a planted absolute home path was invisible to the gate — the PR #724 "
        f"class is uncaught again: {offenders!r}")
    assert f"docs/leak.md:1: {_HOME_TRIP}" in offenders[0]

    # ...and both documented replacements stay clean, or the scrub has nowhere
    # to scrub TO and every fix becomes a new finding.
    for clean in (_HOME_PLACEHOLDER, _HOME_FIXTURE, "/home" + "/<operator>/x"):
        leaky.write_text(f"venv: {clean}/.hermes/venv/bin/python\n", encoding="utf-8")
        assert address_guard.scan_paths(tmp_path, ["docs/leak.md"]) == [], (
            f"the documented replacement {clean!r} was itself flagged")


def test_home_class_is_advisory_now_and_blocking_when_enforced(monkeypatch):
    """The advisory knob is the only thing between report and block — pin both.

    Advisory by default is not a weakening: it is the merge queue running this
    very suite with 180 tracked files still carrying concrete home paths. What
    must never regress is that enforcement actually bites when asked, because an
    advisory rule that cannot be turned on is just a detector with extra steps.
    """
    (found,) = address_guard.scan_blob(
        "docs/x.md", f"run {_HOME_TRIP}/bin/python\n".encode())
    assert address_guard.is_home_offender(found)

    monkeypatch.setattr(address_guard, "HOME_PATHS_ENFORCE", False)
    assert address_guard.advisory([found]) == [found]
    assert address_guard.blocking([found]) == [], (
        "the home class blocked while advisory — the suite would have gone red on "
        "the existing baseline, which is the thing this posture exists to avoid")

    monkeypatch.setattr(address_guard, "HOME_PATHS_ENFORCE", True)
    assert address_guard.blocking([found]) == [found], (
        "HOME_PATHS_ENFORCE=True did not block: the rule can never be turned on")
    assert address_guard.advisory([found]) == []



def test_this_gate_reports_a_planted_machine_hostname(tmp_path):
    """t_68ccc902: a concrete macOS LocalHostName must reach this gate's verdict.

    The name is assembled at runtime and rides a reserved `.invalid` TLD: the
    shape trips the rule, the bytes never name a real machine, and this tracked
    file cannot become its own finding.
    """
    trip = "Alices-" + "Mac-Studio.invalid"
    (tmp_path / "docs").mkdir()
    leaky = tmp_path / "docs" / "audit.md"

    leaky.write_text(f"host: {trip} (macOS)\n", encoding="utf-8")
    offenders = address_guard.scan_paths(tmp_path, ["docs/audit.md"])
    assert offenders and address_guard.is_hostname_offender(offenders[0]), (
        f"a planted machine hostname was invisible to the gate: {offenders!r}")
    assert address_guard.blocking(offenders) == offenders, (
        "the hostname class landed advisory although its baseline is clean")

    for clean in ("<host>.local", "host: macOS"):
        leaky.write_text(f"{clean}\n", encoding="utf-8")
        assert address_guard.scan_paths(tmp_path, ["docs/audit.md"]) == [], (
            f"the documented replacement {clean!r} was itself flagged")


# ── single-implementation guarantees ─────────────────────────────────────────
# The card's core requirement: test and hook share ONE detector. These assert it
# structurally, so a future edit cannot quietly fork the pattern again.

# Literal fragments of BOTH live-LAN branches of the regex, assembled so this
# file (which must not itself look like a second implementation) stays clean.
_LAN_BRANCH_LITERALS = (
    "192" + r"\.168" + r"\.88" + r"\.\d",   # the old LAN
    "10" + r"\.0\.0\." + r"\d",              # the current LAN (missed before this card)
)


def test_forbidden_pattern_is_defined_in_exactly_one_tracked_file():
    """No competing implementation of the detector may exist in the repo.

    Scans tracked files PLUS the detector itself, so the assertion is meaningful
    both before and after this card's files land. Both live-LAN branches are
    checked: the current one had been missed by the guard until this card.
    """
    detector = "scripts/address_guard.py"
    candidates = set(address_guard.tracked_paths(REPO)) | {detector}
    for literal in _LAN_BRANCH_LITERALS:
        holders = sorted(
            rel
            for rel in candidates
            if rel.endswith((".py", ".sh", ".ts", ".js", ".swift"))
            and literal in (REPO / rel).read_text(errors="ignore")
        )
        assert holders == [detector], (
            "the forbidden-address regex must live in exactly one place, found in: "
            + ", ".join(holders)
        )


def test_hook_delegates_detection_instead_of_reimplementing_it():
    """The hook is plumbing: it may not carry an address pattern of its own."""
    hook = REPO / ".githooks" / "pre-commit"
    assert hook.is_file(), ".githooks/pre-commit must be committed (plain .git/hooks is not cloned)"
    text = hook.read_text()
    assert "address_guard.py" in text, "hook must call the shared detector"
    assert "--staged" in text, "hook must scan the STAGED tree, not the working tree"
    for digits in ("192", "10.0.0", "100.64", "100.6"):
        assert digits not in text, (
            f"hook carries its own address pattern ({digits}) — use the shared detector"
        )
    assert hook.stat().st_mode & 0o111, "a non-executable hook is silently never run"


def test_hooks_path_is_configured():
    """A committed hook dir does nothing unless core.hooksPath points at it.

    An UNSET value is a skip, not a failure: ``core.hooksPath`` is machine state
    that bootstrap (or ``install_hooks.py``) writes, so a fresh clone that has
    not been bootstrapped has nothing wrong with its *contents*. A WRONG value is
    a hard failure — that is the signature of a bypass (e.g. pointing at
    ``.git/hooks`` so the guard is never found), which is exactly what must not
    pass quietly on the fleet's own checkouts.
    """
    got = subprocess.run(["git", "-C", str(REPO), "config", "--get", "core.hooksPath"],
                         capture_output=True, text=True)
    value = got.stdout.strip()
    if not value:
        pytest.skip(
            "commit-time address guard is NOT ARMED on this checkout — run "
            "`python3 hscc-bootstrap/install_hooks.py` (bootstrap does it automatically)"
        )
    assert value == ".githooks", (
        f"core.hooksPath is {value!r}, not '.githooks' — the committed guard would "
        "never run. Fix: python3 hscc-bootstrap/install_hooks.py"
    )
