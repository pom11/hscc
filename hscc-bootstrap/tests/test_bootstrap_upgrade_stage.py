"""The `Upgrading (report only)` bootstrap stage — wiring only
(t_cc341c35; t_076869d2 — 13c: the stage can never end the run).

Static-only by necessity, and that posture is the point (same as
test_bootstrap_notifier_stage.py): a REAL run of bootstrap.sh resolves the
real Hermes venv and reads the operator's live runtime checkout, so
executing this stage's live path from the suite would read the operator's
machine. The report logic itself is covered dynamically — with injected
probes — in test_upgrade_report_t_cc341c35.py.

13b shipped a STOP branch: rc 2 printed "bootstrap stopped before any
write" and exited 0. On the reviewer's healthy machine that branch froze
every install. 13c's law is the opposite, and THESE are the pins that make
it stick:

  * the stage exists, sits AFTER Stage 3 and BEFORE every Stage-4 write,
    and is terminated by the next header (placement is still its contract);
  * it delegates to the deployed module — bootstrap must not grow a second
    git implementation (one-derivation law, as the doctor rows follow);
  * NO exit and NO die anywhere in the stage body: the only way out of the
    block is falling through into Stage 4. A run that installs nothing must
    never be green — the module (test_exit_ok_is_zero + the parametrisation
    in the dynamic file) and this pin together leave no exit-0 path here;
  * a non-zero rc from the module is a WARN line naming the re-run, and the
    run continues — a fault inside the report must not kill an install that
    works today;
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
    """Placement is still a contract: a REPORT-ONLY stage that runs after
    the first write reports nothing anyone can act on."""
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


def test_the_stage_can_never_end_the_run():
    """13c's core pin, read off the shipped text: no `exit`, no `die` in
    the stage — no branch out of here skips Stage 4, so the 13b shape
    (install nothing, exit 0, look green) has no spelling left."""
    body = _stage_body()
    code = "\n".join(
        ln for ln in body.splitlines() if not ln.strip().startswith("#")
    )
    assert not re.search(r"\bexit\b", code), "no exit statement may live in the stage"
    assert not re.search(r"\bdie\b", code), "no die may live in the stage"
    assert "UP_RC" in code, "the rc is still read — to WARN, the only verdict left"


def test_report_fault_is_a_warn_and_the_run_continues():
    """The rc guard must WARN-and-continue: name the module's re-run as the
    fix, and stay on the `say` side of the WARN/die line."""
    body = _stage_body()
    m = re.search(r'\[ "\$UP_RC" -eq 0 \] \|\| (\w+) "WARN — upgrade report failed',
                  body)
    assert m, (
        'the rc guard must be `[ "$UP_RC" -eq 0 ] || say "WARN — '
        'upgrade report failed'
    )
    assert m.group(1) == "say", "a report fault is a WARN line, never a death"
    assert "the run continues" in body


def test_module_offers_no_stop_code_to_branch_on():
    """The shell can only branch on a code the module returns; the module
    now has exactly one — 0. (The dynamic file pins that every path, and
    every fault, returns it.)"""
    assert upgrade_report.EXIT_OK == 0
    assert not hasattr(upgrade_report, "EXIT_STOP")
    body = _stage_body()
    assert "-eq 2" not in body, "no STOP code may be compared anywhere here"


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
