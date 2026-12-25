"""Law: a card create resolved under the LIVE Hermes root is refused, by name.

Incident class (15 ``cap-gate-*`` cards landed on the operator's live board
from one test run inside an hscc card rig): the reactive guards (board-pin
scrub, ``test_no_live_hscc_leak``) only bite when their patched primitive is
the one the write actually uses. This is the proactive seam, ported from the
Hermes fork's hermetic-seal guard (branch ``kanban-seal-*``, the REFUSE
clause only): an attempt to create a kanban card whose resolved kanban root
lands under the live account root raises :class:`KanbanLiveRootRefusal`
BEFORE any write — the run never reaches the operator's board far enough to
fail there.

ONE red test, deliberately self-contained: no ``hermes_cli`` import, so this
fence cannot vacuate through the GAP-D-1 skip path — it is green-or-red on
every interpreter, never skipped. The card-creating write is modelled as the
real leak shape (a sqlite connect to the resolved board path — any connect
materializes the db), not as a mocked call.

Kept single-file on purpose (t_07048a53): the seal fixture itself lives in
the Hermes fork; hscc only carries the law that pins the leak class shut.
"""

import sqlite3
from pathlib import Path

import pytest

# --------------------------------------------------------------------------- #
# the ported refuse clause (hermes fork tests/_fixtures/kanban_seal.py)
# --------------------------------------------------------------------------- #


class KanbanLiveRootRefusal(RuntimeError):
    """A kanban root resolving under the live Hermes root was requested.

    Raised before any filesystem write, and named so a rig that trips it
    reads the fix, not a stack: the message names both resolved paths.
    """


def _resolved(value) -> Path:
    import os

    return Path(os.path.expanduser(os.path.expandvars(str(value)))).resolve(
        strict=False
    )


def _under(candidate: Path, parent: Path) -> bool:
    try:
        return candidate == parent or candidate.is_relative_to(parent)
    except (OSError, ValueError):
        return False


def live_kanban_home() -> Path:
    """This process's live Hermes root — the default the guard refuses under.

    ``Path.home()`` is what a child with no ``HERMES_KANBAN_HOME`` pin
    resolves its board under (``~/.hermes/kanban.db``). The fork's seal uses
    the pwd-based ACCOUNT home so a faked ``HOME`` cannot move it; tests
    here always inject an explicit ``live_root``, so the port keeps the
    plain resolver and stays import-free.
    """
    return Path.home() / ".hermes"


def refuse_live_kanban_root(env: dict, live_root: Path) -> None:
    """Refuse, by name, any board root *env* resolves under *live_root*.

    Mirrors the fork's two refuse checks (requested kanban root, kanban DB
    pin) plus the bare-HOME case that carried the incident: a dispatched
    card rig exporting ``HERMES_KANBAN_BOARD=hscc`` with no root pin walks
    straight onto the live default board.
    """
    live = _resolved(live_root)
    requested = (env.get("HERMES_KANBAN_HOME") or "").strip()
    pin = (env.get("HERMES_KANBAN_DB") or "").strip()
    home = (env.get("HOME") or "").strip()
    targets = []
    if requested:
        targets.append(("requested kanban root", _resolved(requested)))
    if pin:
        targets.append(("kanban DB pin", _resolved(pin)))
    if not requested and home:
        targets.append(
            ("default kanban root", _resolved(home) / ".hermes")
        )
    for what, path in targets:
        if _under(path, live):
            raise KanbanLiveRootRefusal(
                f"kanban seal: {what} resolves to {path}, under the live "
                f"Hermes root {live}. Refusing before any write — pin the "
                "attempt at a sandbox root instead."
            )


def attempt_card_create(env: dict, live_root, title: str) -> tuple[str, Path]:
    """Create a card row the way a leaked rig would — guarded.

    The guard runs FIRST, against the environment the write would resolve
    through; only a sandbox-targeting attempt reaches the sqlite write.
    Returns ``(task_id, db_path)`` of the board actually written.
    """
    refuse_live_kanban_root(
        env, live_root if live_root is not None else live_kanban_home()
    )
    requested = (env.get("HERMES_KANBAN_HOME") or "").strip()
    pin = (env.get("HERMES_KANBAN_DB") or "").strip()
    if pin:
        db_path = _resolved(pin)
    elif requested:
        db_path = _resolved(requested) / "kanban.db"
    else:
        db_path = _resolved(env["HOME"]) / ".hermes" / "kanban.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    task_id = f"t_seal_probe_{title}"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, title TEXT)"
        )
        conn.execute("INSERT INTO tasks (id, title) VALUES (?, ?)", (task_id, title))
        conn.commit()
    finally:
        conn.close()
    return task_id, db_path


# --------------------------------------------------------------------------- #
# the ONE law test
# --------------------------------------------------------------------------- #


def test_card_create_at_live_root_refused_by_name_zero_rows(tmp_path):
    """Same attempt, two roots: sandbox → a real row lands; live root → the
    named refusal, and ZERO rows anywhere under the live root (no db file at
    all — a leak's first connect would have created one, which is what the
    sandbox half above just proved the write path does)."""
    live_root = tmp_path / "account" / ".hermes"  # synthetic live account root

    # The leak shape: a dispatched card-rig child env pointing at the live
    # board — the 15 ``cap-gate-*`` cards came from exactly this env.
    leaked_env = {
        "HOME": str(live_root.parent),
        "HERMES_KANBAN_HOME": str(live_root),
        "HERMES_KANBAN_BOARD": "hscc",
        "HERMES_KANBAN_TASK": "t_rig",
    }

    # Non-vacuity FIRST: the write path is real — aimed at a sandbox it
    # lands an actual row in an actual db.
    sandbox_root = tmp_path / "sandbox" / ".hermes"
    task_id, db_path = attempt_card_create(
        {**leaked_env, "HERMES_KANBAN_HOME": str(sandbox_root)},
        live_root,
        "seal-refusal-probe",
    )
    rows = sqlite3.connect(db_path).execute(
        "SELECT title FROM tasks WHERE id = ?", (task_id,)
    ).fetchall()
    assert rows == [("seal-refusal-probe",)]

    # The law: aimed at the live root, the same attempt dies at the seal,
    # by name, before any write.
    with pytest.raises(KanbanLiveRootRefusal, match="live"):
        attempt_card_create(leaked_env, live_root, "seal-refusal-probe")

    # Zero rows == zero file: the live root was never even created.
    assert not (live_root / "kanban.db").exists()
    assert not (live_root / "kanban.db-wal").exists()
    assert not live_root.exists()
