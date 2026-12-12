#!/usr/bin/env python3
"""Smoke test: seed a named session + run `hermes chat --continue <title>`
against the scratch home to confirm the corrected provider config answers.

t_8524b2aa: seeding re-pointed at hscc-api/tests/state_db_seam.py — the old
``SessionDB.append_messages_batch`` is a shim verb 1.0.2 removed, and the
former sys.path pin pointed at a long-removed task worktree.
"""
import os, subprocess, sys
from pathlib import Path

_HSApi = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_HSApi / "tests"))
import state_db_seam

HOME = Path(os.environ.get("SMOKE_HOME", "/tmp/hscc_e2e_home"))
SID = "20260930_e2e_named_hscc"
state_db_seam.seed_state_db(
    HOME / "state.db", SID, "hscc", "hscc-orch",
    messages=[
        {"role": "user", "content": "seed user", "timestamp": 1759200000},
        {"role": "assistant", "content": "seed assistant",
         "timestamp": 1759200050},
    ],
    model="worker-model")

env = dict(os.environ)
env["HERMES_HOME"] = str(HOME)
env["HERMES_DELEGATED_CHILD_CONTEXT"] = "0"
hermes_bin = os.path.join(os.path.dirname(sys.executable), "hermes")
cmd = [hermes_bin, "chat", "--continue", "hscc", "-q",
       "Reply with exactly the single word CONTINUED_OK and nothing else.", "-Q"]
print("cmd:", " ".join(cmd))
p = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env)
print("exit:", p.returncode)
print("--- stdout ---")
print((p.stdout or "")[-800:])
print("--- stderr ---")
print((p.stderr or "")[-600:])
ok = "CONTINUED_OK" in (p.stdout or "")
print("SMOKE", "PASS" if ok else "FAIL")
