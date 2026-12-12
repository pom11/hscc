"""Static gate on the bootstrap.sh gateway-plist stage (t_03933640).

Same method as `test_bootstrap_notifier_stage.py`: bootstrap.sh is driven in
full only by the live operator run, so this asserts the STRUCTURE of the one
stage that calls `ensure_gateway_plist.py` — the posture is the safety
property, and a later edit that quietly makes it write (or makes it fatal) is
exactly what has to fail review.
"""

import os
import re

import pytest

BOOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOTSTRAP = os.path.join(BOOT_DIR, "bootstrap.sh")


@pytest.fixture(scope="module")
def lines():
    with open(BOOTSTRAP) as f:
        return f.read().splitlines()


@pytest.fixture
def stage(lines):
    start = [i for i, ln in enumerate(lines)
             if ln.strip() == 'hdr "Install: gateway launchd plist invariants"']
    assert len(start) == 1, "exactly one gateway-plist stage header expected"
    body = []
    for ln in lines[start[0] + 1:]:
        if ln.startswith("hdr "):
            break
        body.append(ln)
    return body


def test_gate_exists_in_main_body_at_top_level(stage):
    """The structural keywords sit at column 0 — the stage runs in the main
    body, not nested inside another block."""
    assert any(re.match(r"^if \$DRY_RUN; then$", ln) for ln in stage)
    assert any(re.match(r"^elif GP_OUT=", ln) for ln in stage)
    assert any(re.match(r"^else$", ln) for ln in stage)
    assert any(re.match(r"^fi$", ln) for ln in stage)


def test_the_run_branch_never_passes_apply(stage):
    """The stage CHECKS; the repair needs an explicit `--apply` by hand."""
    run_branch = [ln for ln in stage
                  if re.match(r"^elif .*\"\$GP\"|^elif GP_OUT=", ln)]
    assert len(run_branch) == 1, run_branch
    assert "--apply" not in run_branch[0]
    # `--apply` may appear ONLY in a plan/hint string, never as a bare arg.
    for ln in stage:
        if "--apply" in ln and not ln.lstrip().startswith("#"):
            assert ("plan " in ln or "warn " in ln or ln.startswith("GP_HINT=")),\
                f"`--apply` reached argv outside a message: {ln!r}"


def test_warns_and_never_dies(stage):
    joined = " ".join(ln for ln in stage if not ln.lstrip().startswith("#"))
    assert re.search(r"\bdie\b", joined) is None
    assert re.search(r"\bexit [1-9]", joined) is None


def test_both_paths_carry_a_hint_to_the_repair_command(stage):
    warns = [ln for ln in stage if "warn " in ln]
    assert len(warns) == 2, warns                   # drift / could-not-check
    for ln in warns:
        assert re.search(r"\$GP_HINT|\$GP\b", ln), ln


def test_rc_10_is_the_drift_case_and_is_named(stage):
    assert any(re.search(r'^\s+10\)\s+warn', ln) for ln in stage)
    assert any(re.search(r'^\s+\*\)\s+warn', ln) for ln in stage)


def test_no_service_manager_verb_in_the_stage(stage):
    """bootstrap.sh fails its own audit on these; the stage must not add one."""
    joined = " ".join(stage)
    for banned in ("launchctl", "bootout", "systemctl"):
        assert banned not in joined, banned


def test_module_ships_beside_bootstrap_sh():
    assert os.path.isfile(os.path.join(BOOT_DIR, "ensure_gateway_plist.py"))
