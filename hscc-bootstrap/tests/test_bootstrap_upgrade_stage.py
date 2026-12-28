"""The `Upgrading (report only)` bootstrap stage — wiring only (t_cc341c35).

Static-only by necessity, and that posture is the point (same as
test_bootstrap_notifier_stage.py): a REAL run of bootstrap.sh resolves the
real Hermes venv and reads the operator's live runtime checkout, so
executing this stage's live path from the suite would read the operator's
machine. The report logic itself is covered dynamically — with injected
probes — in test_upgrade_report_t_cc341c35.py.

Pinned here, because each of these is a way the stage could be silently
wrong:

  * the stage exists, sits AFTER Stage 3 and BEFORE every Stage-4 write, and
    is terminated by the next header (a botched insertion could splice it
    into a neighbouring stage's chain — or after the first write, which
    inverts its whole contract);
  * it delegates to the deployed module — bootstrap must not grow a second
    git implementation ("Rely on..." the same one-derivation law the doctor
    rows follow);
  * the STOP path is a stop, not a death: rc 2 exits 0 with the closing
    line, and the exit-0 is only reachable from the stop branch — a real
    fault still dies;
  * the module's EXIT_STOP and the stage's compared literal are the SAME
    number (a drift means a STOP sails through into the write stages);
  * dry-run PLANS and executes no interpreter at all.
"""

import re
from pathlib import Path

import upgrade_report

REPO = Path(__file__).resolve().parent.parent.parent
BOOTSTRAP = REPO / "hscc-bootstrap" / "bootstrap.sh"
SRC = BOOTSTRAP.read_text()

STAGE = "Upgrading (report only — nothing written yet)"


def _stage_body():
    m = re.search(
        rf'hdr "{re.escape(STAGE)}.*?\n(hdr "Install: plugin files")', SRC, re.S
    )
    assert m, (
        "the Upgrading stage is absent or not terminated by 'Install: plugin files'"
    )
    return m.group(0)


def test_stage_exists_and_sits_before_every_stage4_write():
    """Placement is the contract: a REPORT-ONLY stage that runs after the
    first write reports nothing anyone can act on."""
    _stage_body()
    i_config = SRC.index('hdr "Configuration"')
    i_upgrading = SRC.index(f'hdr "{STAGE}')
    i_install = SRC.index('hdr "Install: plugin files"')
    assert i_config < i_upgrading < i_install


def test_stage_delegates_to_the_deployed_module():
    """One implementation: bootstrap calls upgrade_report.py; it does not
    re-derive git facts, and it composes no git command of its own."""
    body = _stage_body()
    assert '"$PYBIN" "$BOOT_DIR/upgrade_report.py"' in body
    assert not re.search(r"(^|[\n;(&|]|\$\(\s*)git ", body), (
        "bootstrap must not INVOKE git — upgrade_report.py owns it "
        "(prose in a plan/comment line may name the word)"
    )
    assert "eval" not in body


def test_stop_path_is_exit_zero_and_says_nothing_was_modified():
    """STOP, not die: the design sentence — "it stops with instructions",
    and nothing has been written yet, so the run ends clean, not red."""
    body = _stage_body()
    assert re.search(
        r'-eq 2 \]; then\n\s+say "bootstrap stopped before any '
        r'write — nothing was modified\."\n\s+exit 0',
        body,
    ), "the STOP branch must print the nothing-was-modified line and exit 0"


def test_stop_literal_and_module_constant_cannot_drift():
    """The shell compares a literal; the module returns the constant. One
    number, two files — pinned at `is`-strength by equality."""
    body = _stage_body()
    m = re.search(r'\[ "\$UP_RC" -eq (\d+) \]', body)
    assert m, "the stage must compare the module's exit code against a literal"
    assert int(m.group(1)) == upgrade_report.EXIT_STOP, (
        "a drifted STOP code lets a STOP sail through into the write stages"
    )


def test_a_real_fault_still_dies():
    """Only rc 2 stops clean; anything else non-zero is a genuine fault and
    must never be swallowed into a green run."""
    body = _stage_body()
    assert re.search(r'\[ "\$UP_RC" -eq 0 \] \|\| die ', body), (
        "a non-zero, non-STOP rc must die, not continue"
    )


def test_dry_run_branch_only_plans():
    body = _stage_body()
    dry = re.search(r"if \$DRY_RUN; then\n(.*?)\nelse", body, re.S)
    assert dry, "no dry-run branch in the stage"
    assert "upgrade_report.py" in dry.group(1)
    assert "$PYBIN" not in dry.group(1), (
        "dry-run must not EXECUTE the module (it would git-read a live tree)"
    )
    assert "NOTHING" in dry.group(1), (
        "the plan line must say plainly that it writes nothing"
    )
