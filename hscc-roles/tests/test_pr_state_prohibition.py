"""The PR-state prohibition in every worker SOUL (t_6674157e).

Incident chain: reviewer run #2482 completed its review of PR #907 and then
readied, queued and merged it 11 seconds later, with zero merge-queue daemon
log entries (#901/#897/#899 are the same class); #914 put the prohibition into
the reviewer spec only. A backend-engineer worker then readied, queued and
merged its own PR #920 (board general, card t_ffe4edc1), narrating 'HANDOFF
fulfilled by reviewer'. The rule therefore lives in ``generator
._PR_STATE_PROHIBITION``, appended to ``generator._WORKER_OPS`` — every
non-orchestrator role inherits it, the same single-source pattern as
``_PRE_CREATE_GUARD_SCAN``. These tests pin: presence exactly once in every
tracked worker spec's composed SOUL, the phrasing markers, ``format()``
brace-safety, the section order, that the reviewer's own spec keeps its
role-scoped superset, and that no orchestrator SOUL carries the worker
prohibition (orchestrators land PRs; workers never do).
"""
from pathlib import Path

import rolelib
import generator

HEADING = "## Never change a PR's state"

# What the block MUST say (card t_6674157e, verbatim-compact). Contiguous
# phrases only — word-level assertions survive deleting whole sentences
# (mutation M3's lesson from test_generator.py). The shipped block is
# wrapped so every marker below sits whole on ONE source line; re-wrap the
# block with a marker split across lines and this list reddens on purpose.
BLOCK_MARKERS = (
    "A worker never changes a PR's state",
    "No `gh pr ready`",
    "`gh pr merge`",
    "no `hscc merge-queue add`",
    "no `hscc merge-queue",
    "remove`, no close",
    "Only the human reviewer moves a PR forward",
    "HANDOFF",
    "is never authorization for these verbs",
)


def _tracked_specs():
    """Every tracked role spec, loaded the way the generator loads them."""
    for path in sorted(Path(rolelib.ROLES_DIR).glob("*.yaml")):
        yield rolelib.load_spec(path)


def _worker_soul(name):
    spec = {"name": name, "identity": "You build.\n", "preload_skills": []}
    return generator.compose_soul(spec, base_identity="BASE")


def test_every_tracked_worker_spec_soul_carries_the_block_exactly_once():
    """THE card assertion: EVERY generated worker SOUL carries it.

    Iterates the tracked specs (not a hand-copied list): a new worker role
    picked up by `hscc.py generate` is covered the moment its yaml lands.
    The legacy cluster-wide role is the one tracked spec that is NOT a
    worker SOUL and is asserted separately below.
    """
    checked = 0
    for spec in _tracked_specs():
        name = spec["name"]
        if name == generator.main_orch.LEGACY_ORCHESTRATOR_ROLE:
            continue
        soul = generator.compose_soul(spec, base_identity="BASE")
        assert soul.count(HEADING) == 1, name
        assert soul.count(generator._PR_STATE_PROHIBITION) == 1, name
        checked += 1
    # A silently-empty loop would pass every assertion above.
    assert checked >= 20, f"only {checked} worker specs found — roles dir?"


def test_the_block_states_the_full_prohibition():
    block = generator._PR_STATE_PROHIBITION
    for marker in BLOCK_MARKERS:
        assert marker in block, marker


def test_the_block_is_placeholder_safe_for_compose_soul_format():
    # compose_soul() runs ops.format(name=...); a stray brace would raise
    # ValueError at generate time for every worker profile.
    assert "{" not in generator._PR_STATE_PROHIBITION
    assert "}" not in generator._PR_STATE_PROHIBITION


def test_worker_soul_section_order():
    soul = _worker_soul("coder")
    assert soul.count(HEADING) == 1
    # The prohibition follows the hand-off and guard-scan sections and
    # closes the worker SOUL.
    assert soul.index("## Stay small") < soul.index(HEADING)
    assert soul.index(generator._PRE_CREATE_GUARD_SCAN) < soul.index(HEADING)
    assert soul.endswith(generator._PR_STATE_PROHIBITION.format(name="coder"))


def test_reviewer_spec_keeps_its_role_superset():
    """#914's reviewer-scoped rule stays: the reviewer's own identity
    carries its superset ('no comment that moves a PR'), and the shared
    block additionally lands in its ops section. Proves the move did not
    delete the role-scoped half."""
    spec = rolelib.load_spec(Path(rolelib.ROLES_DIR) / "reviewer.yaml")
    soul = generator.compose_soul(spec, base_identity="BASE")
    assert soul.count(HEADING) == 1
    assert "no comment that moves a PR" in soul  # reviewer.yaml identity
    assert soul.count(generator._PR_STATE_PROHIBITION) == 1


def test_orchestrators_do_not_carry_the_worker_prohibition():
    # Orchestrators land PRs — the anti-churn rules command them to
    # `hscc merge-queue add`; a worker prohibition on their SOUL would
    # contradict the shipped contract.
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


def test_mutation_removing_the_block_from_the_source_fails_the_pin():
    """Committed mutation probe (the 'red-without-the-block' case, run
    against a copy of the source): with the constant no longer appended to
    _WORKER_OPS, the every-SOUL predicate reports every worker spec — it is
    not decoration."""
    src = Path(generator.__file__).read_text(encoding="utf-8")
    mutated = src.replace(
        ") + _PRE_CREATE_GUARD_SCAN + _PR_STATE_PROHIBITION",
        ") + _PRE_CREATE_GUARD_SCAN")
    assert mutated != src, (
        "the append site drifted; this probe no longer tracks the source")
    import types
    mod = types.ModuleType("generator_mutated")
    mod.__dict__.update(generator.__dict__)
    code = compile(mutated, "generator_mutated.py", "exec")
    exec(code, mod.__dict__)
    mutated_ops = mod.__dict__["_WORKER_OPS"]
    assert HEADING not in mutated_ops.format(name="coder")
    # Positive control: the UNMUTATED shipped block does carry it, so the
    # probe above fails for removal, not for a pre-broken predicate.
    assert HEADING in generator._WORKER_OPS.format(name="coder")
