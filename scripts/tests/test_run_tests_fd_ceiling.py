"""``scripts/run_tests.sh`` must raise the fd soft ceiling toward the hard one (t_09d7936c).

THE DEFECT. The merge queue's gate is spawned by the hscc daemon, which
inherits launchd's soft ``RLIMIT_NOFILE`` — ``launchctl limit maxfiles`` is
256/unlimited on a stock macOS — while a worker's interactive shell carries
4096. The ``hscc_daemon`` leg is fd-heavy (~5.9k spawn-heavy cases in ONE
pytest process), so the same tree goes green from a worker shell and dies
EMFILE inside the queue's 256: 1 F, a ~200-case ``E`` cascade, and pytest
itself crashing at ``pytest_sessionfinish`` inside
``_pytest/tmpdir.py::cleanup_dead_symlinks`` with ``OSError: [Errno 24] Too
many open files`` — an rc=1 whose short summary never printed, i.e. a red
gate with no ``FAILED`` line for the digest to anchor on. Raw evidence kept
at ``.gate-tails/hscc/pr1116-attempt1-20261226T034650.txt``.

Same three-claim shape as ``test_run_tests_fastembed_cache.py``:

  1. the shipped file carries the block (text check on the sentinels);
  2. the block, EXECUTED under bash from a deliberately LOW soft limit,
     raises it to min(hard, 10240) and prints its one honest line —
     the thing under test is what the shell ENDS UP ALLOWED to open, not
     what the file says;
  3. a soft already at/above the target is left alone and says nothing
     (a banner that fires on no-op is how a log starts lying).

Lowering ONLY the soft limit inside a child bash is always permitted
(``ulimit -Sn 64``), which is what synthesizes the queue posture hermetically.
Bare ``ulimit -n V`` is NOT usable here: on this bash it sets soft AND hard,
and a lowered hard can never be raised again (measured 2026-12-26: a
4096/unlimited shell that runs ``ulimit -n 256`` is stuck at 256/256 even to
the original unlimited). Same rule the block itself follows.
"""
import re
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
RUNNER = SCRIPTS / "run_tests.sh"

BLOCK_START = "# ━━━ raise the fd soft ceiling toward the hard one (t_09d7936c)"
BLOCK_END = "# fd-ceiling block end"
GOAL = 10240


def _block() -> str:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index(BLOCK_START)
    end = text.index(BLOCK_END, start)
    return text[start:end]


def _run(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=60,
    )


def _limits_after(setup: str) -> tuple[int, str]:
    """Run SETUP + the shipped block; return (final soft, combined output)."""
    proc = _run(f"{setup}\n{_block()}\nprintf '%s' \"$(ulimit -Sn)\"")
    assert proc.returncode == 0, proc.stderr
    # last line = the probe number (the block may print its banner above it)
    return int(proc.stdout.strip().splitlines()[-1]), proc.stdout + proc.stderr


# ── 1. the shipped text ───────────────────────────────────────────────────────


def test_runner_carries_the_block():
    text = RUNNER.read_text(encoding="utf-8")
    assert BLOCK_START in text, "the fd-ceiling banner must exist in the shipped runner"
    assert text.index(BLOCK_START) < text.index(BLOCK_END)
    assert text.index(BLOCK_END) < text.index(
        "# ━━━ roster-wide HOME seal for every leg (t_2b2a6c3b)"
    ), "the raise must precede every leg spawn (and the HOME-seal banner follows it)"


# ── 2. the block, executed from a low posture ─────────────────────────────────


def test_low_soft_limit_is_raised_and_announced():
    # 64 is a soft any shell may set for itself; the whole queue-posture
    # defect fits inside it.
    soft, out = _limits_after("ulimit -Sn 64")
    proc = _run("ulimit -Hn")
    hard = proc.stdout.strip()
    want = GOAL if not re.fullmatch(r"\d+", hard) else min(GOAL, int(hard))
    assert soft == want, f"soft must land at min(hard={hard}, {GOAL}), got {soft}\n{out}"
    assert out.count("fd ceiling:") == 1, f"exactly one honest line expected:\n{out}"
    assert "-> " in out and "64" in out, f"the line must name before -> after:\n{out}"


def test_raise_reaches_a_child_process():
    """The raised ceiling is INHERITED, which is what a leg actually needs."""
    script = (
        "ulimit -Sn 64\n"
        f"{_block()}\n"
        "bash -c 'ulimit -Sn'"
    )
    proc = _run(script)
    assert proc.returncode == 0, proc.stderr
    # stdout = the block's one banner line, then the child's number: take the
    # LAST line, which is the only bare-numeric one.
    child_soft = int(proc.stdout.strip().splitlines()[-1])
    assert child_soft > 64, f"child still capped at the parent's old {child_soft}"


# ── 3. no-op postures stay silent ─────────────────────────────────────────────


def test_soft_at_or_above_the_target_is_left_alone_and_silent():
    # Raise to a value >= the target where the host allows, else to hard, and
    # assert the block neither moves the limit nor prints its banner.
    proc = _run("ulimit -Hn")
    hard = proc.stdout.strip()
    if re.fullmatch(r"\d+", hard) and int(hard) < GOAL:
        pytest_setup = f"ulimit -Sn {hard}"
        expected = int(hard)
    else:
        pytest_setup = f"ulimit -Sn {GOAL}"
        expected = GOAL
    soft, out = _limits_after(pytest_setup)
    assert soft == expected, f"no-op posture moved the limit: {soft}\n{out}"
    assert "fd ceiling:" not in out, f"a no-op must not print the banner:\n{out}"


def test_unparseable_soft_shape_is_left_alone():
    """`unlimited` soft parses as non-numeric — the block must not touch it."""
    # Cannot synthesize an unlimited soft (raising soft to unlimited needs
    # the hard to allow it), so pin the guard's TEXT instead: the numeric
    # case-pattern is the whole defence, and it is what a rewrite drops first.
    block = _block()
    assert "''|*[!0-9]*)" in block, (
        "soft must be guarded to pure-numeric before any arithmetic — "
        "an 'unlimited' read by -gt/-lt aborts the runner under set -u")
