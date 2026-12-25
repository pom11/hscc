"""Literal dispatch-cap gate against the REAL hermes tree (t_100699c2 gate, landed by t_fbc974c4).

WHAT IT PROVES. Seed 5 ready cards for ONE profile on a throwaway home/board db
whose ``config.yaml`` declares ``kanban.max_in_progress: 2`` and
``max_in_progress_per_profile: 2``, then run the real ``dispatch_once`` twice
with ``dry_run=True`` (no worker is ever spawned — every ``spawned`` tuple
carries the empty pid). Nothing below the entry point is faked: the caps come
from a real config.yaml through the real
``kbd.resolve_dispatch_caps()``, the rows through the real claim lane.

TWO ARMS, because the two caps have different shapes (measured, not guessed —
a single-arm reading of "both keys = 2" would assert the wrong bucket):

* arm A drives the incident posture — BOTH keys at 2. The global cap is a
  spawn BUDGET: once 2 slots are consumed the ready loop BREAKS, so the
  excess 3 rows are deferred with no named bucket. The invariant that
  mattered on 2026-12-25 is the count: never more than the cap spawns.
* arm B sets only the per-profile cap (global budget uncapped), which is the
  mechanism with the named bucket: exactly 2 spawn and the remaining 3 land
  in ``skipped_per_profile_capped`` with the running count each saw.

Skipped when the hermes checkout / venv is absent (same ``hermes_tree`` seam
as ``test_skill_resolver_xval`` — the pin is the answer, never a hint).
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

import hermes_tree

CAPABILITY = ("test_kanban_caps_dispatch_gate — end-to-end proof that a manual "
              "dispatch tick honours kanban.max_in_progress / "
              "max_in_progress_per_profile from a real config.yaml")
needs_hermes = pytest.mark.skipif(
    not hermes_tree.runtime_available(),
    reason=hermes_tree.runtime_skip_reason(CAPABILITY))

#: Runs in the REAL tree's venv interpreter (subprocess — no monkeypatching
#: available, and none wanted: this is the cross-check the mirror cannot do).
#: HERMES_HOME points at the fabricated home; argv[1] is the checkout root.
_PROBE = '''\
import json, sys
sys.path.insert(0, sys.argv[1])
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

kb.init_db()
conn = kbc.connect()
for i in range(5):
    tid = kb.create_task(conn, title=f"cap-gate-{i}", assignee="eng")
    # create_task's initial_status has no "ready" spelling (['blocked',
    # 'running']); hermes' own dispatcher tests seed readiness by UPDATE.
    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
conn.commit()

caps = kbd.resolve_dispatch_caps()


def buckets(res):
    return {"spawned": [[t, a, pid] for t, a, pid in res.spawned],
            "capped": [[t, a, n] for t, a, n in res.skipped_per_profile_capped]}


# Arm A: the incident posture — both keys at 2, exactly as a manual
# ``hermes kanban dispatch`` resolves them from this home's config.
arm_a = buckets(kbd.dispatch_once(
    conn, dry_run=True,
    max_spawn=caps["max_spawn"],
    max_in_progress=caps["max_in_progress"],
    max_in_progress_per_profile=caps["max_in_progress_per_profile"]))
# Arm B: per-profile cap alone (no global budget) — the named-bucket shape.
arm_b = buckets(kbd.dispatch_once(
    conn, dry_run=True, max_in_progress_per_profile=2))

print(json.dumps({
    "caps": {k: caps[k] for k in ("max_spawn", "max_in_progress",
                                  "max_in_progress_per_profile")},
    "arm_a": arm_a, "arm_b": arm_b}))
'''


def _fabricate_home(root: Path) -> Path:
    """Throwaway home: caps declared in its config.yaml, one live profile dir."""
    home = root / ".hermes"
    (home / "profiles" / "eng").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "kanban:\n  max_in_progress: 2\n  max_in_progress_per_profile: 2\n",
        encoding="utf-8")
    (home / "profiles" / "eng" / "config.yaml").write_text(
        "model: fabricated-is-never-read-under-dry-run\n", encoding="utf-8")
    return home


@needs_hermes
def test_capped_manual_dispatch_spawns_at_most_cap_and_defers_the_rest(tmp_path):
    agent_dir, venv_python = hermes_tree.runtime_or_skip(CAPABILITY)
    home = _fabricate_home(tmp_path)
    probe = tmp_path / "_caps_probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    env = {**os.environ, "HERMES_HOME": str(home),
           # The fabricated home IS the account home for the child — hermes'
           # own profile tests monkeypatch Path.home(); a subprocess has only
           # HOME/USERPROFILE. Without this the child's _get_profiles_root()
           # stays on the REAL ~/.hermes and the probe dispatches the live
           # board's ready rows as skipped_nonspawnable (measured).
           "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    # A gate child is NOT a board worker: a kanban-bound parent (this leg can
    # run inside one) would otherwise hand its HERMES_KANBAN_TASK /
    # delegation marker to the probe, and kanban_db fails the seeding closed.
    for fence in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB",
                  "HERMES_DELEGATED_CHILD_CONTEXT"):
        env.pop(fence, None)
    out = subprocess.run(
        [str(venv_python), str(probe), str(agent_dir)],
        capture_output=True, text=True, timeout=180, cwd=str(home),
        env=env)
    assert out.returncode == 0, f"probe failed: {out.stderr[-1200:]}"
    payload = json.loads(out.stdout.strip().splitlines()[-1])

    # The config was read for real: both declared caps resolved to 2.
    assert payload["caps"]["max_in_progress"] == 2
    assert payload["caps"]["max_in_progress_per_profile"] == 2

    # dry_run promised no spawns: every slot carries the empty pid.
    for arm in ("arm_a", "arm_b"):
        assert all(pid == "" for _, _, pid in payload[arm]["spawned"]), arm

    # Arm A: never more than the cap spawns — the 2026-12-25 overload was 17.
    assert len(payload["arm_a"]["spawned"]) == 2, payload["arm_a"]

    # Arm B: the named deferral bucket carries exactly the excess.
    capped = payload["arm_b"]["capped"]
    assert len(payload["arm_b"]["spawned"]) == 2, payload["arm_b"]
    assert len(capped) == 3, payload["arm_b"]
    assert all(assignee == "eng" and seen == 2 for _, assignee, seen in capped)
