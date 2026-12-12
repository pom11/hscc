"""The PR-state prohibition in every worker SOUL (t_dd1aa267, task t_3bb67ae0;
verb scrub + mechanized --draft + identity rule from t_757de8fa).

Incident trail: hscc #920 was readied, merge-queued and merged at
01:35-01:40 by its OWN worker — a backend-engineer, an ordinary
implementation role — whose log quoted its card's HANDOFF line as
authorization; #923 was readied the same way at 02:01. The rule from #914
lived only in roles/reviewer.yaml's identity text, so no other worker role
carried it. Then 2026-12-11/12 (reviewer's 3rd warning): worker PRs
#945/#947/#948/#950/#952 opened NOT-draft despite HANDOFFs saying 'open
DRAFT', and a worker comment signed '(reviewer)' self-approved #947 minutes
before a queue action merged it. Diagnosis: the prohibition's own recital of
`gh pr ready` / `gh pr merge` / `hscc merge-queue add` handed workers the
command vocabulary they used. Fix: scrub it.

The block lives ONCE in ``generator._PR_STATE_PROHIBITION`` and is appended
to ``generator._WORKER_OPS``, so every non-orchestrator role's SOUL carries
it verbatim — the same single-source pattern as ``_PRE_CREATE_GUARD_SCAN``.
These tests pin: the BANNED command strings absent from EVERY composed
worker SOUL (the shipped identity text of roles/*.yaml included), the
no-reviewing-seat-signature rule, the sanctioned `gh pr create --draft`
step with its REQUIRED flag, presence exactly once in every tracked worker
spec's composed SOUL, absence from the orchestrator-named specs, and the
placeholder-safety that ``compose_soul``'s ``.format`` requires (the
``.format`` calls below ARE that check).
"""
from pathlib import Path

import rolelib
import generator

HEADING = "## Never change a PR's state"

# What the block MUST say (cards t_dd1aa267 + t_757de8fa): the ONE sanctioned
# PR command spelled mechanically with its REQUIRED --draft flag, the seat
# rule, the ping-the-reviewer exit, the identity rule, and who moves PRs.
# Each marker sits whole inside ONE source literal by design. The verb scrub
# (t_757de8fa) REMOVED the old forbidden-verb markers: a rule that recites
# `gh pr ready` / `gh pr merge` / `hscc merge-queue add` hands the worker the
# command vocabulary it must never hold — workers used exactly those strings.
# BANNED below is the scan list; see BANNED for the incident trail.
BLOCK_MARKERS = (
    "`gh pr create --draft`",
    "--draft flag is REQUIRED",
    "the human reviewer's alone",
    "Ping the reviewer on your card and stop",
    "never authorization",
    "human reviewer moves PRs forward",
)

# The forbidden command vocabulary. NOTHING a worker role composes may carry
# these strings — not even to forbid them. Trail: #945/#947/#948/#950/#952
# opened NOT-draft and a worker comment signed '(reviewer)' to self-approve
# #947 minutes before a queue action merged it (2026-12-11/12, reviewer's 3rd
# warning). Ready/queue/merge is the human reviewer's ONLY.
BANNED = (
    "gh pr ready",
    "gh pr merge",
    "gh pr review",
    "hscc merge-queue",
    "merge-queue add",
    "merge-queue remove",
    "update-branch",
)

# Signatures that impersonate the reviewing seat (t_757de8fa item 3): a worker
# comment must never read like it came from, or was approved by, a reviewer.
FAKE_SEAT_SIGS = (
    "(reviewer)",
    "(maintainer)",
    "approved by",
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


def _worker_specs():
    return [s for s in _tracked_specs() if not _is_orchestrator_name(s["name"])]


def test_worker_souls_carry_no_forbidden_pr_vocabulary():
    """THE scrub: no composed worker SOUL names a ready/queue/merge/review
    command at all — the old prohibition's own verb list was the leak."""
    checked = 0
    for spec in _worker_specs():
        soul = generator.compose_soul(spec, base_identity="BASE")
        for verb in BANNED:
            assert verb not in soul, f"{spec['name']}: banned verb {verb!r}"
        checked += 1
    # A silently-empty loop would pass every assertion above.
    assert checked >= 20, f"only {checked} worker specs found — roles dir?"


def test_worker_souls_do_not_sign_the_reviewing_seat():
    """Identity rule (t_757de8fa item 3): the shipped worker text itself must
    never carry a '(reviewer)' / '(maintainer)' sig or an 'approved by' line
    — the #947 self-approval read exactly like that."""
    for spec in _worker_specs():
        soul = generator.compose_soul(spec, base_identity="BASE")
        for sig in FAKE_SEAT_SIGS:
            assert sig.lower() not in soul.lower(), (
                f"{spec['name']}: worker SOUL carries reviewing-seat "
                f"signature {sig!r}")


def test_scrub_scan_is_live_positive_control():
    """A scan that cannot fire is decoration: prove the BANNED predicate
    catches a restated prohibition."""
    poisoned = "Before merging, run gh pr merge --squash."
    assert any(v in poisoned for v in BANNED), (
        "the banned-verb scan is vacuous — it must catch a plain "
        "'gh pr merge' sentence")
    poisoned_seat = "LGTM, ship it. (reviewer)"
    assert any(s.lower() in poisoned_seat.lower() for s in FAKE_SEAT_SIGS), (
        "the fake-seat-signature scan is vacuous")


def test_draft_flag_is_the_spelled_mechanical_step():
    """--draft as a REQUIRED flag, not prose, on the sanctioned command."""
    block = generator._WORKER_OPS.format(name="coder")
    assert "`gh pr create --draft`" in block
    assert "the human reviewer moves PRs forward" in block


# The card-body boilerplate is the HANDOFF template orchestrators stamp into
# every card body (install/hscc-skills/devops/kanban-orchestrator/SKILL.md,
# 'Card-body boilerplate'). Workers obey the card, so the template is the
# surface that must carry the mechanical step.
_BOILER_FILE = (Path(__file__).resolve().parents[2]
                / "install" / "hscc-skills" / "devops"
                / "kanban-orchestrator" / "SKILL.md")


def _handoff_boilerplate():
    text = _BOILER_FILE.read_text()
    start = text.index("Card-body boilerplate")
    end = text.index("\nIf the task graph", start)
    return text[start:end]


def test_handoff_template_carries_the_draft_flag_and_the_seat_rule():
    """The HANDOFF template spells `gh pr create --draft` and states the
    human reviewer moves the PR — prose 'open DRAFT' is what failed
    #945/#947/#948/#950/#952."""
    boiler = _handoff_boilerplate()
    assert "`gh pr create --draft" in boiler
    assert "REQUIRED flag, never prose" in boiler
    assert "the human reviewer moves the PR" in boiler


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
