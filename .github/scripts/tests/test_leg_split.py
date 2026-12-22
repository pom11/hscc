"""The hscc_daemon split table is EXACTLY the leg's collection (t_349f4333).

The split exists to move one 12-13 min leg off the macos pool's ~15-min lease
reclaim window; the one thing it may never buy is missing coverage. These
tests are the offline half of that guarantee (the other half is `--check`
running inside the select job on every CI run).
"""

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
SPLIT = SCRIPTS / "leg_split.py"

import importlib.util

_spec = importlib.util.spec_from_file_location("leg_split_under_test", SPLIT)
assert _spec is not None and _spec.loader is not None
leg_split = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(leg_split)


def test_the_table_covers_the_tree_exactly_today():
    assert leg_split.check() == []


def test_a_file_missing_from_every_part_is_a_problem():
    import copy

    saved = copy.deepcopy(leg_split.PARTS)
    try:
        parts = leg_split.PARTS["hscc_daemon"]
        dropped = parts[0][0]
        leg_split.PARTS["hscc_daemon"] = (
            tuple(f for f in parts[0] if f != dropped),
            parts[1],
        )
        problems = leg_split.check()
        assert any(dropped in p for p in problems), problems
    finally:
        leg_split.PARTS.clear()
        leg_split.PARTS.update(saved)


def test_a_listed_file_gone_from_the_tree_is_a_problem():
    import copy

    saved = copy.deepcopy(leg_split.PARTS)
    try:
        parts = leg_split.PARTS["hscc_daemon"]
        leg_split.PARTS["hscc_daemon"] = (
            parts[0] + ("hscc_daemon/tests/test_gone_from_the_tree.py",),
            parts[1],
        )
        problems = leg_split.check()
        assert any("test_gone_from_the_tree" in p for p in problems), problems
    finally:
        leg_split.PARTS.clear()
        leg_split.PARTS.update(saved)


def test_no_file_rides_two_parts():
    parts = leg_split.PARTS["hscc_daemon"]
    flat = [f for part in parts for f in part]
    assert len(flat) == len(set(flat))


def test_each_part_is_in_alphabetical_order():
    """A part's order is the FULL-LEG order restricted to its files (t_349f4333).

    pytest collects argv-order, and the dir-target full leg collects files in
    sorted order. Several leg dirs ship same-named bare modules (`_theme`,
    `__init__`, `fleet`), so a part that reshuffles files rebinds whichever one
    lands in sys.modules first — measured when a heaviest-first part failed
    test_cluster_down_benign_render.py with `module '_theme' has no attribute
    'escape'` while the full leg was green. Re-balancing may move a file
    between parts; it may never re-order a part."""
    for i, part in enumerate(leg_split.PARTS["hscc_daemon"]):
        assert list(part) == sorted(part), f"part {i + 1} is not alphabetical"


def test_cli_check_exits_zero(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(SPLIT), "--check"], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert "tables exact" in proc.stdout


def test_cli_emit_writes_the_part_verbatim(tmp_path):
    out = tmp_path / "files.txt"
    proc = subprocess.run(
        [sys.executable, str(SPLIT), "--leg", "hscc_daemon",
         "--split", "1/2", "--out", str(out)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert out.read_text().splitlines() == list(leg_split.PARTS["hscc_daemon"][0])


def test_cli_refuses_a_split_that_does_not_exist(tmp_path):
    out = tmp_path / "files.txt"
    for bad in ("3/2", "0/2", "1/3", "nope"):
        proc = subprocess.run(
            [sys.executable, str(SPLIT), "--leg", "hscc_daemon",
             "--split", bad, "--out", str(out)],
            capture_output=True, text=True,
        )
        assert proc.returncode == 2, (bad, proc.stdout, proc.stderr)
    assert not out.exists()
