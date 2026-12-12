"""No GENERATED worker instruction may prescribe a gh-api WRITE (t_7d64abba).

Hermes 1.0.2 REFUSES, in unattended turns (kanban workers, cron, wakes):
`gh api` writes with -f / -X POST|PATCH|PUT|DELETE / --method / --input,
`gh pr merge`, releases, and pushes to main. An instruction we generate that
prescribes one of those is not advice — it is a command the worker merely
FAILS on, mid-run, with no human to route around it. So the class is swept
and then kept dead mechanically by this test.

What counts as a WRITE recipe (the patterns below) — exactly the class
Hermes 1.0.2 refuses, i.e. a RAW gh-api write:
  - `gh api` with an explicit verb override: -X / --method POST|PATCH|PUT|DELETE
  - `gh api` piping a body in: `printf ... | gh api ... --input -`

What is deliberately NOT swept:
  - Read-only `gh api ... --jq` GETs — allowed by 1.0.2, must stay.
  - `-f` WITHOUT a verb flag is not flagged either: `gh api -X GET -f q=...`
    is a legal read filter, so a bare -f cannot decide write-ness alone;
    the verb flag (--method / -X) or the piped --input body does.
  - First-class verbs (`gh pr comment`, `gh issue comment`, `gh pr ready`)
    are the card's SANCTIONED replacements — the orchestrator skills lawfully
    prescribe `gh pr merge`/`gh pr close` (its job), and worker SOULs carry
    them only inside the "You never move a PR" prohibition. Banning the
    replacements would flag the guard text itself; out by design.
  - Human-invoked release tooling (`scripts/bump_cask.py --push`,
    `ios-app/scripts/publish_pages.sh`) and operator runbook text in
    `.github/workflows/*.yml` headers are NOT generated worker instructions.
    They run interactively with a human who owns the release; sweeping them
    would break the release path, not compliance. Out of scope by design,
    pinned by test_release_tooling_is_out_of_scope below.

Scan surfaces (everything THIS repo GENERATES or INSTRUCTS workers with):
  1. Every composed SOUL from the tracked role specs — the same way
     test_pr_pre_create_guard.py loads them (all 31 specs, workers AND
     orchestrators: no profile is a place a refused command should live).
  2. Every skill template we install under install/hscc-skills/ (*.md) —
     these are force-loaded into dispatched workers and orch workers.
"""
import re
from pathlib import Path

import rolelib
import generator

SKILLS_DIR = (
    Path(generator.__file__).resolve().parent.parent
    / "install" / "hscc-skills"
)

# Each entry: (compiled pattern, human name for the failure message).
WRITE_PATTERNS = (
    (re.compile(r"gh\s+api\b[^\n|;]*?(?:-X|--method)\s+(?:POST|PATCH|PUT|DELETE)\b"),
     "gh api verb override (-X/--method)"),
    (re.compile(r"gh\s+api\b[^\n]*--input\b"),
     "gh api --input (piped body)"),
    (re.compile(r"\|\s*gh\s+api\b[^\n]*?(?:--method|-X)\s+(?:POST|PATCH|PUT|DELETE)\b"),
     "piped body into gh api write"),
)


def _violations(text, label):
    bad = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for pat, name in WRITE_PATTERNS:
            if pat.search(line):
                bad.append(f"{label}:{lineno}: {name}: {line.strip()[:120]}")
    return bad


def _tracked_souls():
    """(name, composed SOUL) for EVERY tracked spec — workers and orchs."""
    for path in sorted(Path(rolelib.ROLES_DIR).glob("*.yaml")):
        spec = rolelib.load_spec(path)
        yield spec["name"], generator.compose_soul(spec, base_identity="BASE")


def test_a_write_pattern_is_genuinely_detected():
    """The patterns bite: known write strings redden, known reads stay clean."""
    assert _violations('gh api -X POST "repos/x/actions/runs/1/rerun-failed-jobs"', "t")
    assert _violations("gh api --method PUT repos/x/pages --input -", "t")
    assert _violations("printf '{}' | gh api repos/x/issues/1/comments --input -", "t")
    assert _violations("printf '{\"v\":\"off\"}' | gh api repos/x/actions/variables/Y -X PATCH --input -", "t")
    # Reads — allowed, and the guard must NOT sweep them:
    assert not _violations(
        'gh api "repos/x/commits/SHA/check-runs" --jq \'.check_runs[] | .id\'', "t")
    assert not _violations("gh api -X GET repos/x/actions/variables -f per_page=100", "t")
    assert not _violations("gh pr view 42 --json state", "t")
    # The sanctioned replacements must not be flagged either — they are what
    # the sweep SWITCHES TO, and the worker SOUL's own prohibition names
    # `gh pr merge`/`gh pr ready` in negative space.
    assert not _violations("gh pr comment 42 --repo o/r --body 'done'", "t")
    assert not _violations("gh issue comment 7 --repo o/r --body 'triaged'", "t")
    assert not _violations("You never move a PR: no `gh pr ready`, no `gh pr merge`.", "t")


def test_no_generated_worker_soul_carries_a_refused_write():
    checked = 0
    bad = []
    for name, soul in _tracked_souls():
        bad += _violations(soul, f"soul:{name}")
        checked += 1
    assert checked >= 30, f"only {checked} specs — roles dir wrong?"
    assert not bad, "generated SOUL(s) prescribe gh-api/remote writes Hermes refuses:\n" + "\n".join(bad)


def test_no_installed_skill_instructs_a_refused_write():
    assert SKILLS_DIR.is_dir(), SKILLS_DIR
    files = sorted(SKILLS_DIR.rglob("*.md"))
    assert len(files) >= 20, f"only {len(files)} skill files — wrong dir?"
    bad = []
    for path in files:
        bad += _violations(path.read_text(encoding="utf-8"), str(path.relative_to(SKILLS_DIR.parent.parent)))
    assert not bad, ("installed skill instructs a gh-api/remote write — switch to the "
                     "first-class equivalent or drop the step (unattended runs cannot "
                     "execute it):\n" + "\n".join(bad))


def test_the_rerun_recipe_is_first_class():
    """The one swept site stays swept: the flake-rerun recipe is `gh run
    rerun --failed`, and the only gh-api line left in that block is a GET."""
    ref = SKILLS_DIR / "devops" / "kanban-orchestrator" / "references" / "reviewing-queue-gated-prs.md"
    text = ref.read_text(encoding="utf-8")
    assert "gh run rerun" in text
    for line in text.splitlines():
        if "rerun" in line and "gh api" in line:
            assert "--jq" in line, f"raw rerun write back in the recipe: {line.strip()[:120]}"


def test_release_tooling_is_out_of_scope():
    """Pin the deliberate gap: human-invoked release scripts DO hold gh-api
    writes and this guard does NOT scan them. If one of these files is ever
    wired INTO a generated instruction surface, that is the moment they must
    be swept — this test documents the boundary, it does not excuse a leak."""
    for rel in ("scripts/bump_cask.py", "ios-app/scripts/publish_pages.sh"):
        src = (SKILLS_DIR.parent.parent / rel).read_text(encoding="utf-8")
        assert "gh api" in src, f"{rel} — release door gone? re-check the boundary"
