"""The PR-state prohibition in every worker SOUL (t_dd1aa267, task t_3bb67ae0;
verb scrub + mechanized --draft + identity rule from t_757de8fa).

Incident trail (the original, provable one): hscc #920 was readied,
merge-queued and merged at 01:35-01:40 by its OWN worker — a
backend-engineer, an ordinary implementation role — whose log quoted its
card's HANDOFF line as authorization; #923 was readied the same way at
02:01. The rule from #914 lived only in roles/reviewer.yaml's identity text,
so no other worker role carried it. The 2026-12-12 verb scrub (t_757de8fa)
is preventive hardening with NO incident claim: a rule that recites the
forbidden commands hands a worker the command vocabulary it must never
hold, so the block names no command at all and these tests scan for the
vocabulary instead.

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
# these strings — not even to forbid them: a rule naming the commands hands
# a worker the command vocabulary it must never hold (t_757de8fa, preventive
# scrub — no incident claim). Ready/queue/merge is the human reviewer's ONLY.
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
    — only the human's own words carry that seat."""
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
    human reviewer moves the PR — the --draft flag is spelled mechanically,
    never left to prose."""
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


# ── ban scope: base-branch change is banned, resolve-sense rebase is not ────
# #966 review fixup (t_cddb30da). The forbidden-action enumeration is what a
# worker obeys word-for-word; it once named 'rebase a PR onto another branch',
# which reads as banning the merge-queue resolve step — a step that explicitly
# tells a worker to `git rebase origin/main` and push its OWN card branch.
# The enumeration bans CHANGING A PR'S BASE BRANCH and nothing rebase-shaped.
FORBIDDEN_ENUM_HEAD = "No other PR action is yours. "
FORBIDDEN_ENUM_TAIL = " are the human reviewer's alone."


def _forbidden_actions(block):
    """The exact forbidden-action enumeration, sliced out of the block."""
    enum = block.split(FORBIDDEN_ENUM_HEAD, 1)[1]
    return enum.split(FORBIDDEN_ENUM_TAIL, 1)[0]


def test_forbidden_enumeration_bans_base_change_never_rebase():
    """Pin the guard's SCOPE: 'change a PR's base branch' is in the list,
    'rebase' is nowhere in it — a resolve card's rebase instruction must not
    be caught by the ban."""
    block = generator._WORKER_OPS.format(name="coder")
    actions = _forbidden_actions(block)
    # the ban names the base-branch change, whole and verbatim,
    assert "change a PR's base branch" in actions
    # and never a rebase — in any casing, in any phrasing.
    assert "rebase" not in actions.lower(), actions
    # the old catch-all phrasing may never come back.
    assert "onto another branch" not in block


def test_block_states_resolve_rebase_is_allowed():
    """The worker-facing text says the allowed thing OUT LOUD: rebasing
    your own card branch onto origin/main when a resolve card asks is
    ordinary card work, not a PR-state move."""
    block = generator._WORKER_OPS.format(name="coder")
    assert "Rebasing your own card branch onto origin/main when a resolve " \
           "card asks for it is not one of those and stays allowed" in block


def test_scope_predicate_is_live_positive_control():
    """A predicate that cannot fire is decoration: each action of the
    block's OWN enumeration is tested as a substring detector — a
    base-branch-change sentence must trip it, a resolve-step rebase
    instruction must trip nothing."""
    actions = _forbidden_actions(generator._WORKER_OPS.format(name="coder"))
    detectors = [a.strip().removeprefix("or ").strip().lower()
                 for a in actions.split(",")]

    def trips(sentence):
        low = sentence.lower()
        return [d for d in detectors if d in low]

    base_change = "Repoint the PR to the release line — change a PR's base " \
                  "branch onto release."
    assert "change a pr's base branch" in trips(base_change)
    resolve_step = "Resolve the conflict: git rebase origin/main, then push " \
                   "your own card branch."
    assert trips(resolve_step) == [], trips(resolve_step)


def test_orchestrator_blocks_do_not_carry_the_worker_prohibition():
    # Orchestrators move PRs forward; the worker prohibition is not their
    # surface. Same .format placeholder-safety check as above.
    assert HEADING not in generator._PROJECT_ORCH_OPS.format(name="demo-orch")
