"""The `Install: memori SDK in Hermes environments` stage (card t_20a3273d).

The outage this pins was a SILENT green: ensure_memori_sdk.py resolved
environments=[], exited 0, and the stage reported the SDK present "in every
Hermes environment" — vacuously. So the stage's contract is now split by
failure class:

  * 0 resolved environments = a named hard fail (bootstrap dies, exit
    non-zero) — an empty sweep means the install layout is wrong or nothing
    is reachable, and warning about it reproduces the silent outage;
  * a per-environment install failure = the old degrade-to-warn posture:
    memory is degraded somewhere, the rest of the install is not.

Static-only, like test_bootstrap_notifier_stage.py for its sibling stage: a
real run of bootstrap.sh resolves the live Hermes venv and would install
into live managed environments. The ensure() behaviour behind the stage is
covered hermetically in test_ensure_memori_sdk.py.
"""

import re
from pathlib import Path

import ensure_memori_sdk as ems

REPO = Path(__file__).resolve().parent.parent.parent
BOOTSTRAP = REPO / "hscc-bootstrap" / "bootstrap.sh"
SRC = BOOTSTRAP.read_text()

STAGE = "Install: memori SDK in Hermes environments (memory provider)"
NEXT = 'hdr "Install: hscc CLI entry point'


def _stage_body():
    m = re.search(rf'hdr "{re.escape(STAGE)}.*?\n({re.escape(NEXT)})', SRC, re.S)
    assert m, "the memori SDK stage is absent or not terminated by the CLI-header stage"
    return m.group(0)


def test_stage_delegates_to_the_module():
    """One implementation: the stage invokes ensure_memori_sdk.py --apply;
    it does not re-implement the sweep or the install."""
    body = _stage_body()
    assert "ensure_memori_sdk.py --apply" in body
    executable = [ln for ln in body.splitlines()
                  if not ln.lstrip().startswith(("#", "plan "))]
    assert not any("pip install" in ln for ln in executable), \
        "the stage must not hand-roll the uv/pip install — the module owns it " \
        "(a dry-run plan line may describe it, an executable line may not run it)"


def test_zero_environments_is_a_named_hard_fail():
    """The exact token the module raises must appear in the stage's die —
    a drift between the two silently restores the warn-only outage."""
    body = _stage_body()
    assert ems.NO_ENVS_ERROR in body, \
        "the stage must match the module's named empty-sweep error"
    die_calls = [ln for ln in body.splitlines() if re.search(r"\bdie\b", ln)]
    assert die_calls and all(ems.NO_ENVS_ERROR in ln for ln in die_calls), \
        "die may fire ONLY on the zero-environments class"


def test_per_env_install_failure_still_warns_not_dies():
    body = _stage_body()
    warn_calls = [ln for ln in body.splitlines() if re.search(r"\bwarn\b", ln)]
    assert warn_calls, "a per-environment install failure must stay non-fatal"
    assert any("memory provider" in ln for ln in warn_calls)


def test_unmanaged_hermes_is_a_named_warn_with_guidance_not_a_die():
    """t_5618ce8a: an older/hand-made Hermes has no managed launcher at all;
    that user runs bootstrap to UPDATE hscc. The stage must match the
    module's second name, warn (memory off + how to get managed), and never
    die on it — a die here kills every later stage for a user whose install
    was never pm-managed to begin with."""
    body = _stage_body()
    assert ems.NOT_MANAGED_ERROR in body, \
        "the stage must match the module's named unmanaged-install error"
    die_calls = [ln for ln in body.splitlines() if re.search(r"\bdie\b", ln)]
    assert all(ems.NOT_MANAGED_ERROR not in ln for ln in die_calls), \
        "die may fire ONLY on the managed-but-unresolvable class"
    warn_calls = [ln for ln in body.splitlines() if re.search(r"\bwarn\b", ln)]
    named = [ln for ln in warn_calls if ems.NOT_MANAGED_ERROR in ln]
    assert named, "the unmanaged class must be a WARN naming the token"
    joined = "\n".join(named).lower()
    assert "memory" in joined, "the warning must say memory is off"
    assert "install.sh" in joined, \
        "the warning must name the move-to-managed command (quick-install)"


def test_dry_run_branch_only_plans():
    body = _stage_body()
    dry = re.search(r"if \$DRY_RUN; then\n(.*?)\nelif", body, re.S)
    assert dry, "no dry-run branch in the stage"
    assert "plan " in dry.group(1)
    assert "ensure_memori_sdk.py" in dry.group(1)
    assert '"$PYBIN"' not in dry.group(1), \
        "dry-run must not EXECUTE the module at all"
