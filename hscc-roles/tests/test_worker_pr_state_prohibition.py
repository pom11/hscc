"""The PR-state prohibition in every worker SOUL (t_dd1aa267, task t_3bb67ae0).

Incident: hscc #920 was readied, merge-queued and merged at 01:35-01:40 by
its OWN worker — a backend-engineer, an ordinary implementation role — whose
log quoted its card's HANDOFF line as authorization; #923 was readied the
same way at 02:01. The rule from #914 lived only in roles/reviewer.yaml's
identity text, so no other worker role carried it.

The block lives ONCE in ``generator._PR_STATE_PROHIBITION`` and is appended
to ``generator._WORKER_OPS``, so every non-orchestrator role's SOUL carries
it verbatim — the same single-source pattern as ``_PRE_CREATE_GUARD_SCAN``.
These tests pin: presence exactly once in every tracked worker spec's
composed SOUL, absence from the orchestrator-named specs, the phrasing
markers on the composed ``_WORKER_OPS`` block, and the placeholder-safety
that ``compose_soul``'s ``.format`` requires (the ``.format`` calls below
ARE that check). ``roles/reviewer.yaml``'s identity carries its own
wording for its role; this block is the SHARED worker-ops half.
"""
from pathlib import Path

import rolelib
import generator

HEADING = "## Never change a PR's state"

# What the block MUST say (card t_dd1aa267): every forbidden verb, the
# no-authorization-from-card rule, and who does move PRs forward. Each
# marker sits on ONE source line of _PR_STATE_PROHIBITION by design.
BLOCK_MARKERS = (
    "no `gh pr ready`",
    "no `gh pr merge`",
    "no `hscc merge-queue add`",
    "no `hscc merge-queue remove`",
    "no close, no label, no comment that moves a PR",
    "is NOT authorization you may act on",
    "the human reviewer moves PRs forward",
)


def _is_orchestrator_name(name):
    return name.endswith("-orch") or name == "orchestrator"


def _tracked_specs():
    """Every tracked role spec, loaded the way the generator loads them."""
    for path in sorted(Path(rolelib.ROLES_DIR).glob("*.yaml")):
        yield rolelib.load_spec(path)


def _worker_soul(name):
    spec = {"name": name, "identity": "You build.\n", "preload_skills": []}
    return generator.compose_soul(spec, base_identity="BASE")


def test_every_tracked_worker_spec_soul_carries_the_block_exactly_once():
    """The prohibition is in EVERY worker role's composed SOUL.

    Iterates the tracked specs (not a hand-copied list): a new worker role
    picked up by `hscc.py generate` is covered the moment its yaml lands.
    Orchestrator-named specs are asserted separately below — they move PRs
    legitimately and must NOT carry the worker prohibition.
    """
    checked = 0
    orch_checked = 0
    for spec in _tracked_specs():
        name = spec["name"]
        soul = generator.compose_soul(spec, base_identity="BASE")
        if _is_orchestrator_name(name):
            assert soul.count(HEADING) == 0, name
            orch_checked += 1
            continue
        assert soul.count(HEADING) == 1, name
        assert soul.count(generator._PR_STATE_PROHIBITION) == 1, name
        checked += 1
    # A silently-empty loop would pass every assertion above.
    assert checked >= 20, f"only {checked} worker specs found — roles dir?"
    assert orch_checked >= 1, "no orchestrator-named spec checked"


def test_worker_ops_block_names_every_forbidden_action():
    # .format(name=...) doubles as the placeholder-safety check: a stray
    # brace in the appended block would raise here for every worker profile.
    block = generator._WORKER_OPS.format(name="coder")
    for marker in BLOCK_MARKERS:
        assert marker in block, marker


def test_orchestrator_blocks_do_not_carry_the_worker_prohibition():
    # Orchestrators move PRs forward; the worker prohibition is not their
    # surface. Same .format placeholder-safety check as above.
    assert HEADING not in generator._PROJECT_ORCH_OPS.format(name="demo-orch")
