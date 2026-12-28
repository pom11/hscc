"""Pytest gate for scripts/ai_name_guard.py: the tracked tree carries no
AI-assistant name, and the detector catches every casing.

t_72da91e1 pins the CLI surface: ``--message TEXT`` scans the STRING (it is
the message, never a path), ``--message-file FILE`` is the file mode the
commit-msg hook uses, ``--stdin`` takes no argument and reads stdin.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ai_name_guard", ROOT / "scripts" / "ai_name_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

NAME = "cl" + "aude"  # never literal in the repo


def _run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "scripts/ai_name_guard.py", *args],
                          cwd=ROOT, capture_output=True, text=True, input=stdin)


def test_tracked_tree_is_clean():
    r = subprocess.run([sys.executable, "scripts/ai_name_guard.py", "--tracked"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_every_casing_is_caught():
    for word in (NAME, NAME.upper(), NAME.capitalize(), f"{NAME.capitalize()}'s review",
                 f"Generated with {NAME.capitalize()} Code", f"{NAME}-3.5"):
        assert guard.find(f"ok\n{word}\n") == [2], word


def test_clean_text_passes():
    assert guard.find("the reviewer's render pass\nStays DRAFT for the reviewer.") == []


def test_message_flag_scans_the_string_not_a_path(tmp_path):
    """t_72da91e1: a real multi-line message must be SCANNED, never opened.

    Before the fix, ``--message "$(printf 'subject\\nbody line')\"`` opened its
    argument as a path and died rc=2 'cannot run' — the check silently never
    ran for any message with a newline (the CLI mode humans/orchestrators use
    pre-push, so the fail-open 'cannot run' path must be unreachable from a
    real message).
    """
    r = _run("--message", f"subject\nbody line\ncwd {tmp_path}")
    assert r.returncode == 0, r.stderr
    assert "cannot run" not in r.stderr

    # a banned name inside the string is REFUSED, non-zero.
    r = _run("--message", f"fix: a thing\n\nper {NAME.capitalize()}'s review")
    assert r.returncode == 1
    assert "commit message:3" in r.stderr

    # a single-token string that is not a path is scanned too (was rc=2).
    r = _run("--message", "definitely-not-a-path")
    assert r.returncode == 0
    assert "cannot run" not in r.stderr


def test_message_flag_empty_string_does_not_read_stdin():
    """An empty message is clean, not a fall-through to a stdin read."""
    assert guard.main(["--message", ""]) == 0


def test_message_file_mode_still_scans_a_path(tmp_path):
    """The hook's file mode keeps working — same content, via a temp FILE."""
    msg = tmp_path / "MSG"
    msg.write_text(f"fix: a thing\n\nper {NAME.capitalize()}'s review\n")
    assert guard.main(["--message-file", str(msg)]) == 1
    msg.write_text(f"fix: a thing\n\nthe reviewer signed off\n")
    assert guard.main(["--message-file", str(msg)]) == 0


def test_message_file_missing_fails_closed(tmp_path):
    """rc=2 stays reachable for a file mode that genuinely cannot read."""
    assert guard.main(["--message-file", str(tmp_path / "nope")]) == 2


def test_stdin_flag_takes_no_argument():
    """``--stdin`` reads STDIN with no argument; the old LABEL form fails
    LOUD at argparse (rc=2) rather than silently mislabelling."""
    r = _run("--stdin", stdin=f"subject\n{NAME} in the body\n")
    assert r.returncode == 1
    assert "stdin:2" in r.stderr

    r = _run("--stdin", stdin="subject\nthe reviewer signed off\n")
    assert r.returncode == 0

    r = _run("--stdin", "PR title/body", stdin="x")
    assert r.returncode == 2
    assert "unrecognized arguments" in r.stderr


def test_commit_message_hash_lines_are_judged(tmp_path):
    """#-lines are NOT exempt — amended by t_e1a45527 (audit t_ccb2b95c F-5).

    This test's old name pinned the false premise that git strips comment
    lines. True only for EDITOR commits: `git commit -m` uses
    cleanup=whitespace and COMMITS a '#'-line (git-commit(1),
    --cleanup=default), so an exempted line was committed history the
    guard had called clean — while the other message gate
    (address_guard --message-file) judged it raw and blocked.
    """
    msg = tmp_path / "MSG"
    msg.write_text(f"fix: a thing\n\n# {NAME} in a git comment line reaches history via 'git commit -m'\n")
    assert guard.main(["--message-file", str(msg)]) == 1
    msg.write_text(f"fix: a thing\n\nper {NAME.capitalize()}'s review\n")
    assert guard.main(["--message-file", str(msg)]) == 1


def test_hook_invocation_is_the_file_mode():
    """The commit-msg hook passes git's message FILE — it must use the file
    flag, or a message path would be scanned instead of its content."""
    hook = (ROOT / ".githooks" / "commit-msg").read_text()
    assert 'ai_name_guard.py" --message-file "$msg_file"' in hook
    assert 'ai_name_guard.py" --message "' not in hook


def test_guard_source_never_spells_the_name():
    src = (ROOT / "scripts" / "ai_name_guard.py").read_text()
    assert guard.find(src) == []
