"""The pre-create PR guard scan in every worker SOUL (t_ffe4edc1).

Incident: a PR's FIRST body carried a private name and a home path; the CI
guard reddened only AFTER creation, so the original revision survives in
GitHub's public edit history forever (the operator had to ask for deletion).
The fix is procedural: every role that opens PRs must run the CI scans over
the title and body BEFORE `gh pr create`, and again after any `gh pr edit`.

The block lives ONCE in ``generator._PRE_CREATE_GUARD_SCAN`` and is appended
to ``generator._WORKER_OPS``, so every non-orchestrator role's SOUL carries
it verbatim — the same single-source pattern as ``_ANTI_CHURN_RULES``. These
tests pin: presence exactly once in every tracked worker spec's composed
SOUL, the phrasing markers, the placeholder-safety that ``compose_soul``'s
``.format`` requires, exclusion of the orchestrator souls, and that the
commands the block prescribes are flags both guard scripts actually accept.
"""
from pathlib import Path

import rolelib
import generator

REPO = Path(__file__).resolve().parent.parent.parent
HEADING = "## Guard-scan a PR title and body before you create or edit them"

# What the block MUST say (card t_ffe4edc1): both CI detectors, the file-only
# message mode, temp files outside the repo, deletion after the scan, the
# before-create and after-edit scan points, and the exit-0 rule.
BLOCK_MARKERS = (
    "scripts/ai_name_guard.py --message-file",
    "scripts/address_guard.py --message-file",
    "`gh pr create`",
    "`gh pr edit`",
    "AGAIN",
    "OUTSIDE the repo",
    "rm -rf",
    "exit 0",
)


def _tracked_specs():
    """Every tracked role spec, loaded the way the generator loads them."""
    for path in sorted(Path(rolelib.ROLES_DIR).glob("*.yaml")):
        yield rolelib.load_spec(path)


def _worker_soul(name):
    spec = {"name": name, "identity": "You build.\n", "preload_skills": []}
    return generator.compose_soul(spec, base_identity="BASE")


def test_every_tracked_worker_spec_soul_carries_the_block_exactly_once():
    """The PR-flow step is in EVERY PR-creating role's composed SOUL.

    Iterates the tracked specs (not a hand-copied list): a new worker role
    picked up by `hscc.py generate` is covered the moment its yaml lands.
    The legacy cluster-wide role is the one tracked spec that is NOT a
    worker SOUL and is asserted separately.
    """
    checked = 0
    for spec in _tracked_specs():
        name = spec["name"]
        if name == generator.main_orch.LEGACY_ORCHESTRATOR_ROLE:
            continue
        soul = generator.compose_soul(spec, base_identity="BASE")
        assert soul.count(HEADING) == 1, name
        assert soul.count(generator._PRE_CREATE_GUARD_SCAN) == 1, name
        checked += 1
    # A silently-empty loop would pass every assertion above.
    assert checked >= 20, f"only {checked} worker specs found — roles dir?"


def test_the_block_names_both_ci_detectors_and_the_full_protocol():
    block = generator._PRE_CREATE_GUARD_SCAN
    for marker in BLOCK_MARKERS:
        assert marker in block, marker


def test_the_block_is_placeholder_safe_for_compose_soul_format():
    # compose_soul() runs ops.format(name=...); a stray brace would raise
    # ValueError at generate time for every worker profile.
    assert "{" not in generator._PRE_CREATE_GUARD_SCAN
    assert "}" not in generator._PRE_CREATE_GUARD_SCAN


def test_worker_soul_keeps_the_block_a_single_source():
    soul = _worker_soul("coder")
    assert soul.count(HEADING) == 1
    # The block follows the hand-off section and closes the worker SOUL.
    assert soul.index("## Stay small") < soul.index(HEADING)


def test_orchestrators_do_not_carry_the_worker_block():
    # Orchestrators merge and queue; the worker PR flow is not their surface.
    orch = generator.compose_soul(
        {"name": "demo-orch", "identity": "You orchestrate demo.\n",
         "preload_skills": []},
        base_identity="BASE")
    assert HEADING not in orch
    retired = generator.compose_soul(
        {"name": generator.main_orch.LEGACY_ORCHESTRATOR_ROLE,
         "identity": "You used to orchestrate.\n", "preload_skills": []},
        base_identity="BASE")
    assert HEADING not in retired


def test_the_prescribed_flags_exist_on_both_guard_clis():
    """The block commands a file mode; pin that both guards still accept it.

    Message-file is the only mode BOTH guards share as a file form
    (address_guard has no `--message TEXT` string mode) — the mode gap is
    why the block prescribes temp files. If a guard renames or drops the
    flag, this reddens instead of the SOUL prescribing a dead command.
    """
    for script in ("scripts/ai_name_guard.py", "scripts/address_guard.py"):
        src = (REPO / script).read_text(encoding="utf-8")
        assert '"--message-file"' in src, script
    # And the gap stays real: address_guard must NOT advertise a bare-string
    # --message mode, or a future reader would wonder why files are used.
    addr = (REPO / "scripts" / "address_guard.py").read_text(encoding="utf-8")
    assert '"--message"' not in addr
