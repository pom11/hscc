#!/usr/bin/env python3
"""Smoke test: seed a named session + run `hermes chat --continue <title>`
against the scratch home to confirm the corrected provider config answers."""
import os, subprocess, sys
from pathlib import Path
# Derive hscc-api/ from this file — the old hardcoded path into a
# long-deleted worktree made the import fail before anything ran.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hermes_state import SessionDB

HOME = Path(os.environ.get("SMOKE_HOME", "/tmp/hscc_e2e_home"))
SID = "20260930_e2e_named_hscc"

def _append_public(session_id, messages):
    """Append rows through the 1.0.2 public write verb.

    ``SessionDB.append_messages_batch`` was retired by 1.0.2 (not one of the
    carried guide methods); the batch append lives on the store handle from
    ``persistence_assembly.open_persistence``. Same seam PR #949 applied to
    the leg's seeders (t_2fbb1a42)."""
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.messages import NewMessage
    with open_persistence(profile_scope(home=HOME)) as store:
        store.messages.append_batch(
            session_id, [NewMessage.from_live(m) for m in messages])

db = SessionDB(db_path=HOME / "state.db")
try:
    db.create_session(SID, source="cli", model="worker-model", profile_name="hscc-orch")
    db.set_session_title(SID, "hscc")
finally:
    db.close()
_append_public(SID, [
    {"role": "user", "content": "seed user", "timestamp": 1759200000},
    {"role": "assistant", "content": "seed assistant", "timestamp": 1759200050},
])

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
