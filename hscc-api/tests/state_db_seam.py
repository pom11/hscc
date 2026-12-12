"""One definition of "a REAL ``state.db`` this test owns and can seed" for the
hscc-api session/gateway family (t_546f6aa6).

WHY THIS EXISTS. Four files each carried their own ``SessionDB`` seeder, and all
four wrote message rows the same way — ``db.append_messages_batch(session_id,
rows)``. 1.0.2 thinned the deprecated ``hermes_state`` shim down to the methods
the plugin guide lists, and ``append_messages_batch`` is not one of them: the
call now raises ``AttributeError: hermes_state.SessionDB has no attribute
'append_messages_batch'``, which took out 16 of the family's cases at once
(the other 2 on the shim's companion rule, below). The batch verb was never
production-facing — hscc only ever READS these stores; the shim's per-row
``append_message`` carries the same fields and forwards to the same public
``messages.append`` verb — so the seeders loop over it instead, and they do it
in ONE place so a fifth file cannot drift back into the removed name.

The shim tightened a second way: a WRITE open now requires a path actually
named ``state.db``, because that is what a Hermes profile's store is called
(``ValueError: hermes_state.SessionDB opens a profile's state.db only``). A
seeder that named its temp file ``empty.db`` described a store no real profile
has, so those temp paths are named ``state.db`` — same file, one tmp dir per
test, nothing about the assertion changes.

WHAT THIS MODULE IS NOT. It is a test seeder over the deprecated shim, and the
production read seam stays the shim too (``routes_orchestrator.
_open_profile_session_db`` returns a real ``SessionDB``), so this is faithful to
what production opens — it is NOT the port. Porting the read path itself onto
``persistence_assembly`` is a separate card, not a gate repair.

Every opener here is gated through :func:`hermes_gap.require_hermes_state`
(t_02c98915): a thin interpreter without the hermes runtime deps skips rather
than hard-fails, which is the only reason a p313 sibling leg can be read at all.
"""

from hermes_gap import require_hermes_state


def open_state_db(state_path):
    """A fresh write-mode ``SessionDB`` over ``state_path`` (caller closes).

    ``state_path`` must be named ``state.db`` — the shim refuses anything else
    on a write open (module docstring), and a read-only open is not what a
    seeder wants anyway.
    """
    require_hermes_state()
    from hermes_state import SessionDB
    return SessionDB(db_path=state_path)


def append_rows(db, session_id, messages):
    """Write ``messages`` as the CLI REPL does, one row at a time.

    Each row is a real Hermes message dict (``role`` / ``content`` /
    ``timestamp``, plus ``tool_name`` / ``tool_call_id`` / ``tool_calls`` where
    the case seeds a tool round). ``role`` and ``content`` are positional;
    every other key is forwarded as a keyword, deliberately WITHOUT a
    whitelist: a key the shim does not take raises ``TypeError`` here rather
    than being silently dropped, so a future row shape fails loudly at the
    seeder instead of as a missing field three assertions downstream.
    """
    for row in messages:
        extra = {k: v for k, v in row.items() if k not in ("role", "content")}
        db.append_message(session_id, row["role"], row.get("content"), **extra)


def seed_state_db(state_path, session_id, title, profile, messages=(),
                  model="orchestrator-model"):
    """Create + title a real session and write ``messages`` into it, then close.

    The one seeder shape all four files had: ``create_session`` →
    ``set_session_title`` → rows. Closing matters — the production code under
    test re-opens the same path, and an open write handle would hold the lock.
    """
    db = open_state_db(state_path)
    try:
        db.create_session(session_id, source="cli", model=model,
                          profile_name=profile)
        db.set_session_title(session_id, title)
        if messages:
            append_rows(db, session_id, messages)
    finally:
        db.close()


def append_to_state_db(state_path, session_id, messages):
    """Append rows through a FRESH handle — the "a separate CLI wrote to the
    same store while we were not looking" seam the tail tests drive."""
    db = open_state_db(state_path)
    try:
        append_rows(db, session_id, messages)
    finally:
        db.close()
