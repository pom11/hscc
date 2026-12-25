"""One definition of "a REAL ``state.db`` this test owns and can seed" for the
hscc-api session/gateway family (t_546f6aa6).

WHY THIS EXISTS. The family seeds a genuine Hermes store — never a fake — so
the reads under test walk real storage. This module is the ONE place that
opens a store for a test: seeders loop rows through
:func:`db_seed.append_messages`, and the "fresh handle over a real
``state.db``" openers live here, so a new case cannot hand-roll a door and
drift back onto a retired surface.

t_711a587a: the doors are now the PUBLIC ones. The pre-port shape was
``hermes_state.SessionDB(db_path=...)`` — the compat shim, itself removal-
scheduled ("use persistence_assembly.open_persistence(profile_scope())").
Two doors, two jobs:

  * :func:`open_state_store` — a raw public WRITE door
    (``persistence_assembly.open_persistence(profile_scope(home=parent),
    eager=True)``) for seeding through the repository verbs
    (``sessions.create(NewSession(...))``, ``sessions.set_title``,
    ``store.messages.append``). It keeps the shim-era full-field fidelity the
    gateway histories need — including ``profile_name``, which the production
    door's ``create_exclusive`` path documents as an accepted drop
    (``state_store`` module docstring): seeds stamp it, so a fixture stays a
    faithful model of a CLI-written store.
  * :func:`open_profile_store` — a :class:`state_store.ApiSessionStore`,
    i.e. production's OWN door class (``SessionDBHandle`` duck shape), for
    the "swap the profile opener" seams. Production reads a
    ``_open_profile_session_db`` answer, so the swap-in must be that shape;
    handing it a raw store (whose verbs are ``sessions.get`` etc., not
    ``get_session``) would exercise a door production never opens.

The shim-era path law survives as a door law: a WRITE open takes a profile
HOME (the parent directory of a real ``state.db``) — every fixture store here
is named ``state.db`` inside its own tmp dir, so both spellings agree.

Every opener here is gated through :func:`hermes_gap.require_hermes_state`
(t_02c98915, re-probed t_711a587a): a thin interpreter where no real store
can be assembled opens a skip rather than a hard-fail, which is the only
reason a p313 sibling leg can be read at all.
"""

from pathlib import Path

from hermes_gap import require_hermes_state


def open_state_store(state_path):
    """A fresh public write door over ``state_path`` (caller closes).

    ``state_path`` is (and its parent is a profile home) — see module
    docstring. ``eager=True`` so an unopenable store raises HERE, at the
    seeder's seam, not two verbs later as a data-shaped mystery.
    """
    require_hermes_state()
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=Path(state_path).parent),
                            eager=True)


# Pre-port spelling kept as a stable alias while sibling cards finish their
# per-file conversion; new code calls open_state_store.
open_state_db = open_state_store


def open_profile_store(state_path, read_only=False):
    """A production-shaped door (``ApiSessionStore``) over ``state_path``.

    For the ``_open_profile_session_db`` swap seams: production consumes the
    ``SessionDBHandle`` verb surface, so that is exactly what the test hands
    it — the real door class, not a lookalike.
    """
    require_hermes_state()
    import persistence_assembly as pa
    import state_store
    return state_store.ApiSessionStore(pa, Path(state_path).parent,
                                       read_only=read_only)


def append_rows(store, session_id, messages):
    """Append ``messages`` as rows — a pure delegation to the ONE row loop,
    :func:`db_seed.append_messages` (t_8524b2aa review: a second hand-rolled
    loop here is exactly the drift db_seed.py exists to end).

    ``store`` is a raw door from :func:`open_state_store`. db_seed validates
    every key against the public ``NewMessage.from_live`` accepted set and
    refuses an unknown key LOUDLY — fail-loudly posture unchanged, one
    definition shared with every gateway seeder.
    """
    from db_seed import append_messages
    return append_messages(store, session_id, messages)


def seed_state_db(state_path, session_id, title, profile, messages=(),
                  model="orchestrator-model"):
    """Create + title a real session and write ``messages`` into it, then close.

    The one seeder shape the family shares, on public repository verbs:
    ``sessions.create(NewSession(...))`` (full fields, ``profile_name``
    stamped) → ``sessions.set_title`` → rows. Closing matters — the
    production code under test re-opens the same path, and an open write
    handle would hold the lock.
    """
    from persistence.conversation.sessions import NewSession
    store = open_state_store(state_path)
    try:
        store.sessions.create(NewSession(
            session_id=session_id, source="cli", model=model,
            profile_name=profile))
        store.sessions.set_title(session_id, title)
        if messages:
            append_rows(store, session_id, messages)
    finally:
        store.close()


def append_to_state_db(state_path, session_id, messages):
    """Append rows through a FRESH handle — the "a separate CLI wrote to the
    same store while we were not looking" seam the tail tests drive."""
    store = open_state_store(state_path)
    try:
        append_rows(store, session_id, messages)
    finally:
        store.close()
