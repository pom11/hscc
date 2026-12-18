"""The PR-message scan step's shape in address-guard.yml (t_8354ff9e).

Stdlib-only text pins, the sibling convention (no PyYAML assumption in this
leg). What must not regress silently:

  * the step exists, runs ONLY on pull_request (main's own history is out
    of scope by construction — and a push-triggered run has no PR context);
  * it consumes the SHARED materialised names file (t_68aeb8b7 moved the
    GUARD_BANNED_NAMES recipe into its own step, consumed here and by the
    tree step — the secret-reading and unset-secret warning pins live in
    test_names_guard_workflow.py now);
  * it fails CLOSED: rc=1 and rc>=2 both exit non-zero, nothing maps an
    error to a green;
  * the driver is invoked with an explicit --names-file (missing-file
    fail-closed is the driver's pinned contract, and an omitted flag would
    silently scan private-name-blind).
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
WF = REPO / ".github" / "workflows" / "address-guard.yml"


def _step() -> str:
    text = WF.read_text(encoding="utf-8")
    m = re.search(
        r"- name: Scan PR title/body \+ commit messages.*?(?=\n      - name:|\Z)",
        text, re.DOTALL)
    assert m, "the PR-message scan step must exist in address-guard.yml"
    return m.group(0)


def test_step_pr_only_and_wired():
    step = _step()
    assert "if: github.event_name == 'pull_request'" in step
    # the shared materialised file, not a re-improvised recipe (one GUARD_
    # BANNED_NAMES consumer-recipe lives in the materialise step — pinned
    # over in test_names_guard_workflow.py):
    assert 'names="$RUNNER_TEMP/guard-banned-names.txt"' in step
    assert "umask" not in step, "the 0600 recipe must stay in the ONE step"
    assert "scan_pr_messages.py" in step
    assert re.search(r"--names-file\s+\"\$names\"", step)
    # no redactor here: the message report is value-free at the source
    assert "redact_guard_report.py" not in step


def test_step_fails_closed():
    step = _step()
    assert re.search(r"exit 1", step)
    # the catch-all arm exits with the driver's own code — rc=2 cannot green
    assert re.search(r'rc=\$\?', step)
    assert re.search(r'\*\) [\s\S]*exit "\$rc"', step)
