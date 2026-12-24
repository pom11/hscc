"""Worker-hygiene lint: the wildcard sweep stays absent from shipped code (t_2ae3ae18).

On 2026-12-24 a queue gate died rc=143 mid-run because a worker session issued
a wildcard-shaped kill sweep — a command that kills by argv pattern and cannot
distinguish one card's processes from another's. The prose ban has existed
since 2026-10-06 (kanban-worker skill, run_tests.sh's traps); prose did not
hold. This is the mechanical half: no shipped code may reach a shell with a
name-swept kill, and the worker-facing ban stays where the workers read it.

Two rules, deliberately narrow and zero-tolerance:

  1. SHELL surface — any ``pkill``/``killall`` token in a non-comment line of
     a shipped ``*.sh``. In shell every token position is a call position, so
     the whole token is the violation. Sanctioned kills in this repo are
     per-pid with identity verification (scripts/leg_kill.sh,
     scripts/pid_identity.py) — a pattern never needs to appear.
  2. PYTHON surface — a command *string* (tokenize STRING token) containing
     ``pkill``/``killall`` followed by an argument. Command-shaped strings are
     what reaches a shell via os.system/subprocess; the quoted bare token in
     an allow-list ("pkill" as a NAME nobody serves) and COMMENT tokens
     ("never a broad pkill") are prose, not calls, and stay legal.

Scan scope is the SHIPPED surface: the leg roster parsed from
run_tests.sh's own ``DIRS`` (single source — a new leg package is scanned the
day it joins the roster), plus top-level files, all ``*.sh``. Directories
named ``tests`` are excluded — incident-shaped probes are legitimate test
fixtures (the repo has shipped such fixtures before) and this file itself
carries the forbidden shapes; the shipped surface has none, and never may.

The third guard is the other half of the fix: the worker guidance — ban +
explicit-pid rule + pointer to the gate's lifecycle publication — stays
present in the deployed kanban-worker skill, so "the rule existed" is checkable
rather than remembered.
"""

import re
import tokenize
import io
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "scripts" / "run_tests.sh"
WORKER_SKILL = REPO / "install" / "hscc-skills" / "devops" / "kanban-worker" / "SKILL.md"

_DIRS_RE = re.compile(r"^DIRS=\(([^)]*)\)", re.M)
_SHELL_KILL_RE = re.compile(r"\b(pkill|killall)\b")
_SHELL_COMMENT_RE = re.compile(r"^\s*#")
# A command string: the token preceded by a boundary (string-open quote
# included — tokenize hands back the RAW token, delimiters and all) and
# followed by an argument. `"pkill"` alone (a name in an allow-list) does
# not match — it carries no sweep; `"pkill -f ..."` does — it is a sweep
# waiting to run.
_PY_KILL_RE = re.compile(r"""(?:^|[\s;&|(`"'])(pkill|killall)\s+\S""")


def _leg_roster() -> list[str]:
    """The runner's own DIRS array — the shipped top-level surfaces."""
    m = _DIRS_RE.search(RUNNER.read_text(encoding="utf-8"))
    assert m, "scripts/run_tests.sh no longer declares the DIRS roster this lint parses"
    return m.group(1).split()


def _shipped_files() -> list[Path]:
    files: list[Path] = []
    for name in _leg_roster():
        root = REPO / name
        assert root.is_dir(), f"leg roster names {name!r}, but the dir is gone"
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(REPO).parts
            if "tests" in rel_parts or p.name.startswith("test_"):
                continue  # incident-shaped probes are legitimate test fixtures
            files.append(p)
    for p in sorted(REPO.iterdir()):
        if p.is_file() and p.suffix in (".py", ".sh"):
            files.append(p)
    return files


def _violations(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    out: list[str] = []
    if path.suffix == ".sh":
        for i, line in enumerate(text.splitlines(), 1):
            if _SHELL_COMMENT_RE.match(line):
                continue
            if _SHELL_KILL_RE.search(line):
                out.append(f"{path}:{i}: name-swept kill in shell surface: {line.strip()}")
    elif path.suffix == ".py":
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type != tokenize.STRING:
                continue
            if _PY_KILL_RE.search(tok.string):
                out.append(f"{path}:{tok.start[0]}: command-shaped kill string: {tok.string[:60]}")
    return out


def test_the_shipped_surface_carries_no_wildcard_kill():
    """Zero-tolerance: shipped code never reaches for a name-swept kill."""
    files = _shipped_files()
    assert len(files) > 20, f"scan surface collapsed to {len(files)} files — the lint is guarding nothing"
    # The surface must include the runner itself — the file a future sweep
    # would most plausibly be added to.
    assert RUNNER in files
    bad: list[str] = []
    for p in files:
        if p.suffix in (".sh", ".py"):
            bad.extend(_violations(p))
    assert not bad, "forbidden wildcard-shaped kill reached the shipped surface:\n" + "\n".join(bad)


def test_the_lint_bites(tmp_path):
    """A guard that never fails is decoration. Synthetic probes, tmp paths."""
    shell_probe = tmp_path / "probe.sh"
    shell_probe.write_text(
        "#!/bin/bash\n"
        '# a comment may mention it: pkill -f "foo*"\n'
        'pkill -f "sweep-*"\n',
        encoding="utf-8")
    py_call = tmp_path / "probe_call.py"
    py_call.write_text(
        "import os\n"
        "def sweep():\n"
        '    os.system("pkill -f gate-*")\n',
        encoding="utf-8")
    py_prose = tmp_path / "probe_prose.py"
    py_prose.write_text(
        '# never issue pkill -f against a generic name (comment: allowed)\n'
        'NOT_A_SERVER = {"sh", "pkill"}\n'
        'RULE = "never a broad pkill"\n',
        encoding="utf-8")
    v_shell = _violations(shell_probe)
    assert len(v_shell) == 1, f"shell probe: expected 1 violation (the call line only), got {v_shell}"

    v_call = _violations(py_call)
    assert len(v_call) == 1, f"python command probe: expected 1, got {v_call}"

    v_prose = _violations(py_prose)
    assert v_prose == [], f"python prose/false positives: {v_prose}"


def test_the_worker_facing_ban_stays_present():
    """The deployed guidance keeps the ban AND the mechanical rule.

    Prose was the only defence twice now; the pin is cheap insurance that it
    never silently regresses again. Pinned strings: the name-pattern ban, the
    explicit-pid rule, and the lifecycle publication a kill candidate is
    checked against first (gate_lifecycle.sh writes it; the gate publishes at
    every leg start/finish, so a stale reader still sees who was last live).
    """
    text = WORKER_SKILL.read_text(encoding="utf-8")
    assert re.search(r"Kill a test suite by name pattern", text), \
        "the kanban-worker skill lost the name-pattern kill ban"
    assert ".gate-lifecycle" in text, \
        "the kanban-worker skill no longer points at the gate lifecycle publication"
    assert "explicit" in text and "pid" in text, \
        "the kanban-worker skill lost the explicit-pid kill rule"
