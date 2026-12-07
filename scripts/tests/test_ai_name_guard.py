"""Pytest gate for scripts/ai_name_guard.py: the tracked tree carries no
AI-assistant name, and the detector catches every casing."""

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


def test_commit_message_comments_are_ignored(tmp_path):
    msg = tmp_path / "MSG"
    msg.write_text(f"fix: a thing\n\n# {NAME} in a git comment line is not committed\n")
    assert guard.main(["--message", str(msg)]) == 0
    msg.write_text(f"fix: a thing\n\nper {NAME.capitalize()}'s review\n")
    assert guard.main(["--message", str(msg)]) == 1


def test_guard_source_never_spells_the_name():
    src = (ROOT / "scripts" / "ai_name_guard.py").read_text()
    assert guard.find(src) == []
