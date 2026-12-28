"""Repo hygiene: no personal consumer-mailbox address in tracked files.

t_c921576a. A private gmail address sat in 15 tracked files of the public
repo: 11 carrier patches AND the daemon commit-identity path
(``hscc_daemon/commit_identity.py`` + three tests). The patch headers are
handled upstream (#1150: ``test_carrier_from_headers_carry_public_addresses``
in hscc-bootstrap/tests/test_apply_patches.py), but that guard reads ONLY the
``From:`` line of the carrier set — a leak on any other path stayed invisible.
This gate greps the WHOLE tracked tree (t_c921576a's scope: the daemon path
the header guard cannot see).

Like ``scripts/address_guard.py``, the rule is a CLASS, never the address:
a gate that embedded the private address would re-publish the PII it exists
to protect. The class here: an email address whose domain is a consumer
mailbox provider. Such an address can only be some person's personal mailbox
— every one found so far is exactly that, and the fleet's own identities are
noreply / ``@hscc.local`` / ``example.*`` by policy, so the class has no
legitimate tenant. Fixing a finding means the noreply identity
(60760299+pom11@users.noreply.github.com) or an example.com/.invalid fixture.

Trigger posture, same honesty as the address gate's docstring: this fires
when the suite runs. The pre-commit hook does not yet carry this class —
wiring it into the shared staged-tree detector is the follow-up.
"""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# Consumer mailbox providers. A committed address on one of these domains is
# a private person's mailbox, published — there is no repo identity that
# lives here. Extend on demand; every entry must be a PUBLIC consumer
# provider, never a specific person's address.
CONSUMER_MAIL_DOMAINS = (
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "aol.com",
    "icloud.com",
    "me.com",
    "mac.com",
    "protonmail.com",
    "mail.ru",
    "qq.com",
    "163.com",
)


def _address_ere(domain: str) -> str:
    """POSIX ERE for an address on ``domain``.

    The leading class demands a real local part, so a bare mention of a
    domain (this file's own tuple, prose) never matches — the gate cannot
    become its own finding.
    """
    return r"[A-Za-z0-9._%+-]+@" + re.escape(domain)


def scan_repo(repo=REPO):
    """Every ``path:line:text`` in repo-tracked content carrying one.

    ``git grep`` with no rev walks the tracked tree (binary files skipped),
    so a scrubbed-but-uncommitted checkout cannot mask a dirty blob any more
    than the address gate allows — and -i closes case-variant shapes.
    ``-E`` is load-bearing: without it git greps in BRE, where a bare ``+``
    is a literal and every pattern below silently matches nothing — the
    false-green this gate exists to prevent, reproduced inside its own
    detector (caught by the planted-address anti-vacuity test).
    """
    args = ["git", "-C", str(repo), "grep", "-E", "-n", "-I", "-i", "--no-color"]
    for domain in CONSUMER_MAIL_DOMAINS:
        args += ["-e", _address_ere(domain)]
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode not in (0, 1):  # 1 simply means "no match"
        raise RuntimeError(
            f"git grep failed ({proc.returncode}): {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def test_no_consumer_mailbox_address_in_tracked_files():
    offenders = scan_repo()
    assert not offenders, (
        "Personal consumer-mailbox address in tracked files — this repo is\n"
        "PUBLIC; a private mailbox address is PII. Use the noreply identity\n"
        "(60760299+pom11@users.noreply.github.com) or an example.com/invalid\n"
        "fixture for test identities. Offenders:\n"
        + "\n".join(offenders[:20])
    )


# ── anti-vacuity (mirrors test_no_real_addresses_committed.py) ───────────────
# The gate must actually bite: a planted consumer address in a tracked file
# of a throwaway repo must show up, and the sanctioned replacements must not.
# The trip address is assembled at runtime — this file is itself tracked, and
# a contiguous '<local>@<consumer domain>' in it would be the offence.

def _planted_repo(tmp_path, text):
    repo = tmp_path / "planted"
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "leak.md").write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main", str(repo)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "docs/leak.md"],
                   check=True, capture_output=True)
    return repo


def test_guard_reports_a_planted_consumer_address(tmp_path):
    trip = "someone" + "@" + "gmail" + "." + "com"
    repo = _planted_repo(tmp_path, f"From: {trip}\n")
    offenders = scan_repo(repo)
    assert offenders and "docs/leak.md" in offenders[0], (
        "a planted consumer-domain address was invisible to the gate: "
        f"{offenders!r}")


def test_guard_stays_clean_on_the_sanctioned_identities(tmp_path):
    # Each replacement is what a finding is scrubbed TO; if one of these
    # flagged, the gate would have no legal destination and every fix would
    # become a new finding.
    for clean in ("60760299+pom11@users.noreply.github.com",
                  "someone@example.com",
                  "worker@hscc.local"):
        repo = _planted_repo(tmp_path, f"From: {clean}\n")
        assert scan_repo(repo) == [], (
            f"the sanctioned identity {clean!r} was itself flagged")
