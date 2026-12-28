"""Two REAL processes, two board FILES, one resource, 200 rounds.

NESTED 05b acceptance law (PR 1149 review): the gate has never let two
writers start — proven not with fakes on one interpreter but with two
child processes ticking two sqlite board files against one shared lease
plane, GO-barriered to collide on purpose. Any round where BOTH cards
get a PASS (both 'would be running') is a violation; the law is zero.

Kept in its own file so the 0.7s gate-law suite stays the fast surface,
and this (~1-2 min) runs in the same leg: run_tests.sh hscc-project
collects tests/. Hermetic: everything under tmp_path, no hermes import,
no network.
"""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from flightdeck.core import tree as tree_mod

HERE = Path(__file__).parent
CHILD = HERE / "_gate_race_child.py"
ROUNDS = 200

TREE_DOC = {
    "version": 1,
    "nodes": [
        {"name": "umb", "kind": "umbrella", "resources": [
            {"name": "res", "mode": "one-writer"}]},
        {"name": "e1", "kind": "effort", "parent": "umb",
         "uses": ["boardA", "boardB"], "brief": "~/briefs/e1.md"},
    ],
    "parents": {},
}


def _make_board(path, task_id):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL,"
                " worker_pid INTEGER, worker_started_at REAL)")
    con.execute("INSERT INTO tasks VALUES (?, 'ready', NULL, NULL)", (task_id,))
    con.commit()
    con.close()


def test_two_real_processes_200_rounds_never_two_running_writers(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    tree_mod.save_tree(tree_mod.parse_tree(TREE_DOC), path=str(home / "tree.yaml"))
    boards = tmp_path / "boards"
    boards.mkdir()
    _make_board(boards / "boardA.db", "t_a")
    _make_board(boards / "boardB.db", "t_b")

    violations = []
    started = time.monotonic()
    for r in range(ROUNDS):
        # fresh round state: lease gone, both rows back to 'ready' (what a
        # real fleet re-tick sees of NOT-started cards; the previous
        # winner's lease is exactly what this round races over).
        lease = home / "locks" / "leases" / "res.json"
        lease.unlink(missing_ok=True)
        for b in ("boardA", "boardB"):
            con = sqlite3.connect(boards / f"{b}.db")
            con.execute("UPDATE tasks SET status='ready', worker_pid=NULL, "
                        "worker_started_at=NULL")
            con.commit()
            con.close()

        rd = tmp_path / f"round{r:03d}"
        rd.mkdir()
        procs = [subprocess.Popen(
            [sys.executable, str(CHILD), str(HERE.parent), str(rd), b, tid],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for b, tid in (("boardA", "t_a"), ("boardB", "t_b"))]
        # start both children, THEN the GO barrier: they spin on GO and
        # both call check() within the same millisecond-scale window.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if (rd / "boardA.ready").exists() and (rd / "boardB.ready").exists():
                break
            time.sleep(0.002)
        else:
            for p in procs:
                p.kill()
            pytest.fail(f"round {r}: children never armed")
        (rd / "GO").write_text("go", encoding="utf-8")
        for p in procs:
            p.wait(timeout=30)
        results = []
        for b in ("boardA", "boardB"):
            f = rd / f"{b}.result"
            assert f.exists(), f"round {r}: child {b} wrote no result"
            results.append(json.loads(f.read_text(encoding="utf-8")))
        if all(res["decision"] == "PASS" for res in results):
            violations.append((r, results))
        # a PASS child left its row 'running' — that is fine: the next
        # round resets, exactly as a finished/crashed card would be past.

    assert not violations, (
        f"{len(violations)}/{ROUNDS} rounds let BOTH writers through: "
        f"{violations[:3]}")
    # keep the wall clock visible in the run log — this is a race law,
    # silently-skipped races prove nothing
    print(f"gate race: {ROUNDS} rounds in {time.monotonic() - started:.1f}s")
