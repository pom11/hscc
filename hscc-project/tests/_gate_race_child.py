"""Child of tests/test_gate_race.py — ONE board's dispatch attempt, in a
REAL separate process.

Protocol (paths all under the round dir, passed as argv):
  argv: <hscc-project dir> <round dir> <board name> <task id>
Writes <round>/<board>.ready the moment it is up, spins until
<round>/GO appears, runs gate.check(...) for its card, simulates the
spawn by flipping its OWN board row to 'running' when the gate passed
(the gate itself never writes board rows — that is hermes' job and is
why the real order-of-events matters), writes <round>/<board>.result,
and exits.
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

hscc_dir, round_dir, board, task_id = sys.argv[1:5]
sys.path.insert(0, hscc_dir)

from flightdeck.core import gate  # noqa: E402

HOME = Path(round_dir).parent / "home"


class SqliteBoards:
    """Board reader over the SHARED directory of board FILES — production
    BoardsAdapter shape: a board NAME resolves to that board's own file
    (cross-board owner reads are the two-boards-same-second case; a
    single-file fake would answer None and silently take the missing-row
    grace path instead — that would test nothing).
    Same three columns the real adapter SELECTs."""

    def __init__(self, boards_dir):
        self.dir = str(boards_dir)

    def get_running(self, board_name, task):
        con = sqlite3.connect(f"file:{Path(self.dir) / (board_name + '.db')}?mode=ro",
                              uri=True)
        try:
            row = con.execute(
                "SELECT status, worker_pid, worker_started_at FROM tasks "
                "WHERE id = ?", (task,)).fetchone()
        finally:
            con.close()
        if row is None:
            return None
        return {"status": str(row[0]), "worker_pid": row[1],
                "fingerprint": row[2]}


class Task:
    id = task_id
    body = "Effort: e1\nUses: res (write)"


def main():
    rd = Path(round_dir)
    board_file = rd.parent / "boards" / f"{board}.db"
    (rd / f"{board}.ready").write_text(str(os.getpid()), encoding="utf-8")
    while not (rd / "GO").exists():
        time.sleep(0.001)
    g = gate.Gate(tree_path=str(HOME / "tree.yaml"), home=HOME,
                  boards=SqliteBoards(rd.parent / "boards"),
                  worker_alive=lambda pid, fp: True)
    reason = g.check(Task(), board)
    if reason is None:
        # The card STARTS. 0021's real order of events: the hook passes,
        # the dispatcher THEN sets the row to running (get_task + write_txn
        # + commit — a few ms of real hermes latency). Model it: during
        # this window the lease exists but the row still says 'ready' —
        # the exact face a second board's tick can read (hole 1).
        time.sleep(0.05)
        con = sqlite3.connect(board_file)
        con.execute("UPDATE tasks SET status='running', worker_pid=?, "
                    "worker_started_at=? WHERE id=?",
                    (os.getpid(), time.time(), task_id))
        con.commit()
        con.close()
    payload = {"task": task_id, "decision": "PASS" if reason is None else "HELD"}
    if reason:
        payload["reason"] = str(reason)[:200]
    (rd / f"{board}.result").write_text(json.dumps(payload), encoding="utf-8")


main()
