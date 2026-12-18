"""The names-guard steps' shape in address-guard.yml (t_68aeb8b7).

Stdlib-only text pins, the sibling convention (no PyYAML assumption in this
leg). What must not regress silently:

  * the materialise step is the ONE GUARD_BANNED_NAMES -> RUNNER_TEMP
    recipe (0600 via umask 077), and the unset-secret ::warning:: posture
    lives there — the tree step and the PR-message step both consume it;
  * the tree step has NO trigger filter (both push:[main] and
    pull_request): a name committed inside a tracked file reaches main
    through push runs too — that is the incident class;
  * it fails CLOSED on rc=2, and its advisory-vs-hard decision rides a NEW
    variable (NAMES_GUARD_ENFORCE — never ADDRESS_GUARD_ENFORCE, so a name
    false-positive can never mute the address class, or the reverse) with
    the same truthiness normalisation (a capitalised value cannot fail OPEN);
  * NO redactor runs in either names step — the names-mode report is
    value-free at the source;
  * the fixture self-check plants INVENTED tokens only (zeta-fixture-name),
    inside RUNNER_TEMP — never into this repo, never a real lane name.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
WF = REPO / ".github" / "workflows" / "address-guard.yml"


def _wf() -> str:
    return WF.read_text(encoding="utf-8")


def _step(name: str) -> str:
    m = re.search(
        r"- name: " + re.escape(name) + r"\n.*?(?=\n      - name:|\Z)",
        _wf(), re.DOTALL)
    assert m, f"step '{name}' must exist in address-guard.yml"
    return m.group(0)


def test_materialise_step_is_the_one_recipe():
    step = _step("Materialise the banned-names list")
    assert "secrets.GUARD_BANNED_NAMES" in step
    assert "umask 077" in step
    # the unset-secret path is a WARNING, not a silent narrow scan
    assert "::warning::GUARD_BANNED_NAMES" in step
    # ONE recipe: the secret is read nowhere else in the workflow
    assert _wf().count("secrets.GUARD_BANNED_NAMES") == 1


def test_tree_step_both_triggers_and_wired():
    step = _step("Scan committed tree for private names")
    assert "if: github.event_name" not in step, \
        "the tree names step must NOT gain a pull_request filter — the " \
        "incident class reaches main through push too"
    assert "--tracked" in step
    assert '--names-file "$RUNNER_TEMP/guard-banned-names.txt"' in step
    # its OWN knob, normalised exactly like ADDRESS_GUARD_ENFORCE
    assert "ENFORCE: ${{ vars.NAMES_GUARD_ENFORCE }}" in step
    assert "tr '[:upper:]' '[:lower:]'" in step
    assert re.search(r"true\|1\|yes", step)


def test_tree_step_fail_closed_on_cannot_run_and_advisory_otherwise():
    step = _step("Scan committed tree for private names")
    assert re.search(r'\[ "\$rc" -eq 2 \]', step)
    assert re.search(r'failing closed even in advisory mode"\s*\n\s*exit 2', step)
    # a NAME-driven rc=1 is the marker's job — never re-parsing the report text
    assert "grep -q '^address_guard: NAMES_FINDINGS='" in step
    # advisory is the SHIPPED default: warning + green
    assert ("::warning::private name in the committed tree (advisory: "
            "NAMES_GUARD_ENFORCE is not set to true)") in step
    assert "exit 1" in step                       # hard ONLY under the var
    # value-free at the source: no redactor runs here
    assert "redact_guard_report.py" not in step


def test_fixture_self_check_plants_invented_tokens_only():
    step = _step("Private-names guard — fixture self-check")
    assert 'smoke="$RUNNER_TEMP/names-smoke"' in step   # never plants into this repo
    assert "zeta-fixture-name" in step                  # the invented token
    assert "NAMES_FINDINGS=" in step                    # marker contract
    assert "names-smoke.err" in step                    # value-free grep target
    assert "::warning::names-guard advisory path proven" in step
    assert "redact" not in step


def test_shipped_default_is_advisory():
    """No repo variable may ship flipped here — enforcement needs a MEASURED
    rc=0 of the names scan over main (the card's out-of-scope note). The
    workflow can only ever reference the variable, never set a default."""
    assert "vars.NAMES_GUARD_ENFORCE" in _wf()
    assert not re.search(r"NAMES_GUARD_ENFORCE:\s*['\"]?(true|True|1|yes)",
                         _wf())
