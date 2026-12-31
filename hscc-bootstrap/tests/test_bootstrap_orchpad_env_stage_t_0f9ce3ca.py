"""The `Install: orchpad package in Hermes environments` stage (card t_0f9ce3ca).

The defect was a SILENT GREEN line: after a pin bump the sweep updated (or
missed) environments and the stage still printed "orchpad package present in
every Hermes environment" — measured 2026-12-31 on a real 2.26.1 install,
where the managed environments the gateway loads sat on 0.3.1 under a 0.3.2
pin while the line claimed coverage. The stage's contract is therefore
pinned here STATICALLY (a real run resolves the live Hermes venv and would
install into live managed environments — same posture as
test_bootstrap_memori_stage.py):

  * one implementation: the stage delegates to ensure_orchpad.py --apply;
  * the old unconditional claim is GONE — the stage summarises the sweep
    report, consuming the `updated_from` key the module emits (a drift
    between the two silently restores the green lie);
  * an update prints the gateway-restart fact; an unreadable environment is
    warned about, never hidden;
  * the sweep's report itself unparseable is a warn naming the fix command;
  * nothing in the stage dies — every orchpad-package failure class stays
    a warn.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
SRC = (REPO / "hscc-bootstrap" / "bootstrap.sh").read_text()

STAGE = "Install: orchpad package in Hermes environments (orchestrator REPLs)"
NEXT = 'hdr "Install: orchpad (orchestrator pads)"'


def _stage_body():
    m = re.search(rf'hdr "{re.escape(STAGE)}.*?\n({re.escape(NEXT)})', SRC, re.S)
    assert m, "the orchpad package stage is absent or not terminated by the pads stage"
    return m.group(0)


def _executable(body):
    return [ln for ln in body.splitlines()
            if not ln.lstrip().startswith(("#", "plan ", "  #"))]


def test_stage_delegates_to_the_module():
    body = _stage_body()
    assert "ensure_orchpad.py" in body and "--apply" in body
    assert not any("pip install" in ln for ln in _executable(body)), \
        "the stage must not hand-roll the uv/pip install — the module owns it"


def test_the_unconditional_claim_is_gone():
    """The exact old string must not come back: it printed while the
    environments were stale, which IS the defect."""
    assert "orchpad package present in every Hermes environment" not in SRC, \
        "the stage may never again claim coverage without saying what the "\
        "sweep did (t_0f9ce3ca)"


def test_line_summarises_updated_from_the_module_key():
    """The stage's summariser must consume the `updated_from` key
    ensure_orchpad.py emits, so a rename on either side fails here, not
    silently prints a countless line."""
    body = _stage_body()
    assert "updated_from" in body
    assert "current" in body


def test_an_update_prints_the_gateway_restart_fact():
    body = _stage_body()
    assert "next gateway restart" in body, \
        "after an update the user must be told when the chats pick the new "\
        "version up"
    # ...and the stage itself must not restart anything.
    assert not re.search(r"\b(restart_gateway|launchctl|systemctl)\b",
                         "\n".join(_executable(body))), \
        "the stage reports the restart fact; it never performs one"


def test_unreadable_environments_are_surfaced_not_hidden():
    body = _stage_body()
    assert "UNREADABLE" in body


def test_unparseable_report_warns_with_the_fix_command():
    body = _stage_body()
    fix = [ln for ln in _executable(body)
           if "could not be read" in ln]
    assert fix and any("ensure_orchpad.py --apply" in ln for ln in fix), \
        "a lost report must name the exact command to re-run"


def test_no_failure_class_dies():
    body = _stage_body()
    assert not re.search(r"\bdie\b", body), \
        "every orchpad-package failure is a warn — bootstrap continues (card: "\
        "a failed install = warn, bootstrap goes on)"


def test_plan_line_names_the_version_semantics():
    body = _stage_body()
    plan = [ln for ln in body.splitlines() if ln.lstrip().startswith("plan ")]
    assert plan and any("older than the pin" in ln for ln in plan), \
        "the dry-run plan must say old environments are upgraded, not just "\
        "missing ones filled"
