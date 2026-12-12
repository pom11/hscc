"""session_discovery.py — surface a project's Telegram session history.

A project's REAL history lives on the DEFAULT profile, in Telegram-originated
sessions. This module makes that history DISCOVERABLE and RESUMABLE from hscc:

  * ``list_project_sessions`` — every session belonging to a project: the
    permanent CLI orchestrator session AND the Telegram ones, newest first.

The mapping is the registry ``topic`` -> ``sessions.thread_id`` on the DEFAULT
profile, ``source='telegram'``. All reads go through the store handle the
shared opener hands out (``list_sessions_rich`` / ``get_session``), opened
READ-ONLY — the discovery command never writes to the operator's live session
databases and never hand-rolls SQL.

RUNTIME CONTRACT (measured on v1.0.2+7, read-only introspection, no store
opened). The opener hands a ``hermes_state.SessionDB`` — a compatibility
handle that is removed at plugin-API v0.27.0 and whose own ``__getattr__``
answers every name the plugin guide does not list with
``AttributeError("...use the storage interface instead")``. So a name is only
callable here if the runtime carries it: ``list_sessions_rich``,
``get_session`` and ``close`` are carried (they forward to the public
``SessionRepository`` — ``list_sessions(SessionQuery, SessionWindow)`` and
``get(id)``); ``message_count`` is NOT, and calling it raises. The count
discovery reports is therefore the row's own stored column, decided in one
place — :func:`_session_row_summary` — and the dead verb is named here so it is
not re-added as a silently-swallowed call. A count that reads the full lineage
instead is ``store.messages.display_count(session_id)``, reachable only from a
store handle, which this module does not own (the opener lives in
``project_lifecycle``) — carded, not silently worked around here.

Both DB opens are read-only, the hermes-native equivalent of ``mode=ro`` (no
raw ``PRAGMA`` / ``connect(mode=ro)`` in our code). The ``thread_id == topic``
filter is applied in Python on the returned rows because ``list_sessions_rich``
filters by source/session_key/cwd but has no ``thread_id`` parameter.
"""

from __future__ import annotations

from pathlib import Path

from . import registry
from .project_lifecycle import _open_profile_session_db as _open_profile_sdb_ro
from . import project_lifecycle as _lifecycle
from . import bindings


# The project -> orchestrator identity resolver lives in hscc-roles/
# orchestrators.py (vendored verbatim; the REST chat handler in
# hscc-api/routes_orchestrator.py loads it the exact same way). We load it
# under the same sys.path pattern so `hscc project sessions <name>` and the
# chat note agree with `resolve_orchestrator` on the {profile, session}.
_ROLES_DIR = Path(__file__).resolve().parent.parent.parent.parent / "hscc-roles"
if _ROLES_DIR.is_dir() and str(_ROLES_DIR) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_ROLES_DIR))

from orchestrators import (  # noqa: E402
    OrchestratorError,
    UnknownProjectError,
    resolve_orchestrator,
)

# Telegram sessions live on the DEFAULT profile, not the <name>-orch one.
DEFAULT_PROFILE = "default"

# The single canonical binding store (orchestrator-settled): session_id ->
# {project, method, confidence, evidence}. Owned by the shared store helper
# :mod:`bindings`; card 2 makes link/unlink and `map-sessions --apply` write
# and merge into it. Today it may be absent — then there are simply no
# bindings and discovery behaves exactly as before.
MAPPING_FILE = bindings.MAPPING_FILE


def _load_binding_store(mapping_path: str | None = None) -> dict:
    """``session_id -> {project, method, confidence, evidence}``, or ``{}``.

    Read-only on the plain binding-store file via the shared
    :func:`bindings.load`: no file, or a file that is unreadable / not a JSON
    object, yields no bindings (discovery then behaves exactly as before this
    epic — a missing or malformed mapping is a data fact, never an environment
    fault, so it fails soft rather than raising). ``mapping_path`` defaults to
    the module :data:`MAPPING_FILE` and is injectable for tests to point at a
    temp ``mapping.json``.
    """
    return bindings.load(mapping_path)


def _open_profile_session_db(profile: str):
    """Open ``<profile>``'s session store READ-ONLY via the shared opener.

    Thin wrapper over ``project_lifecycle._open_profile_session_db`` with
    ``read_only=True`` forced — discovery never writes to the operator's live
    session databases (none are touched read-write anywhere in this module).
    ``None`` when the profile is unresolvable or has no state.db (the caller
    then reports an honest "no profile / no db" line rather than guessing).
    """
    return _open_profile_sdb_ro(profile, read_only=True)


def _runtime_error() -> str | None:
    """Return a message when the Hermes runtime is unusable, else None.

    Callers use this to distinguish "no history" from "wrong interpreter" —
    and, since t_9a9aeab1, from "delegated runtime op failed": both surface
    as a message (never None, which would let an environment fault render as
    empty history).
    """
    try:
        _open_profile_sdb_ro("default", read_only=True)
    except _lifecycle.HermesRuntimeUnavailable as exc:
        return str(exc)
    except _lifecycle.RemoteRuntimeError as exc:
        return str(exc)
    except Exception:
        return None
    return None


# The two exception types that mean "this environment could not look" — the
# same two :func:`_runtime_error` classifies. Neither is a fact about the
# operator's data, so neither may reach the operator as a traceback.
_ENV_FAULTS = (_lifecycle.HermesRuntimeUnavailable, _lifecycle.RemoteRuntimeError)


def _open_env_folded(provider, profile: str):
    """Open ``profile``'s session db through ``provider`` as ``(db, env_fault)``.

    ``provider`` is either the real :func:`_open_profile_session_db` or a test
    seam; either can raise :class:`HermesRuntimeUnavailable` (this interpreter
    cannot host the Hermes runtime and no delegate resolves) or
    :class:`RemoteRuntimeError` (a delegated op failed for THIS profile — the
    DEFAULT-profile honesty probe cannot see a per-profile failure, so the
    probe passing does NOT mean this call is safe). Both fold into a message
    the caller reports as ``runtime_error``.

    EVERYTHING ELSE PROPAGATES, on purpose. ``UnknownProjectError`` /
    ``OrchestratorError`` are contract errors and any other exception is a bug;
    folding those would turn a real defect into a silently empty history, which
    is the opposite of the honesty invariant this module is built on.

    ``(None, None)`` is the provider's own "profile unresolvable / no state.db"
    — a data fact, already handled by the callers.
    """
    try:
        return provider(profile), None
    except _ENV_FAULTS as exc:
        return None, str(exc)


def _unavailable_result(name: str, topic, orch_profile: str, message: str) -> dict:
    """The honest "could not look" shape, in ONE place.

    Empty lists here mean "the environment would not let us look", never
    "nothing is there"; ``runtime_error`` is how the caller says which. Owned by
    this module so the probe path and every fold path cannot drift apart.
    """
    return {
        "project": name,
        "topic": topic,
        "orchestrator": None,
        "telegram": [],
        "telegram_unmapped": 0,
        "orch_profile": orch_profile,
        "telegram_profile": DEFAULT_PROFILE,
        "runtime_error": message,
    }


def _session_row_summary(row: dict, source: str) -> dict:
    """Project a session row dict onto the discovery shape.

    Uses the stable user-facing name (``title``) and the chain-tip-aware
    activity time (``last_active`` where present, else the newest available
    activity stamp). Every field falls back safely: counts/timestamps may be
    missing on a fresh or partially-written session.

    ``message_count`` is the row's OWN stored column — the same cell Hermes'
    ``hermes sessions`` listing prints
    (``hermes_cli/sessions_cmd.py`` reports ``s.session.message_count``), so
    discovery and the CLI cannot disagree. No second count read is attempted:
    the ``message_count`` verb this module used to call for a
    compaction-aware total is not carried by the runtime's session handle, so
    its call raised and the fail-soft around it turned "could not look" into a
    silent under-report. See the module docstring for the supported path.
    """
    title = row.get("title") or row.get("display_name") or row.get("id")
    last = (
        row.get("last_active")
        or row.get("last_activity_at")
        or row.get("ended_at")
        or row.get("started_at")
    )
    return {
        "id": row.get("id"),
        "title": title,
        "message_count": row.get("message_count") or 0,
        "first": row.get("started_at"),
        "last": last,
        "source": source,
    }


def _load_project_topic(name: str, path: str | None) -> int | None:
    """The registry ``topic`` for ``name``, or None when unbindable/unknown.

    The topic is the Telegram thread id that identifies (potentially many)
    telegram sessions as belonging to this project. A project with no topic
    cannot be mapped to any telegram history.
    """
    for proj in registry.load_registry(path):
        if proj.name == name:
            return proj.topic
    return None


def _telegram_rows_from(db) -> list[dict]:
    """Telegram session rows from an ALREADY-OPEN DEFAULT-profile db.

    Reads with ``list_sessions_rich(source='telegram')`` — the same call the
    ``hermes sessions --source telegram`` CLI and the chat relay use — and is
    fail-soft on the READ: an unreadable result is ``[]`` (the note is simply
    omitted, never an error) and the handle is always closed.

    Opening is deliberately NOT this function's job. An environment fault at
    the OPEN is a different fact from "no telegram history", so the caller
    opens through :func:`_open_env_folded` and reports it as ``runtime_error``;
    folding it in here would turn "could not look" into an empty list.
    """
    if db is None:
        return []
    try:
        return db.list_sessions_rich(source="telegram", limit=5000)
    except Exception:
        return []
    finally:
        try:
            db.close()
        except Exception:
            pass


def _find_orchestrator_row(db, orch_value: str) -> dict | None:
    """Resolve the orchestrator session row by id, falling back to a TITLE match.

    ``resolve_orchestrator`` returns the registry ``session:`` value, which is
    the session's user-facing TITLE (e.g. ``"hscc"``), NOT its id. ``get_session``
    matches by id only, so the title form returns None and discovery silently
    reported "no orchestrator session found" for every project. Fall back by
    scanning the profile's sessions and matching the stable title.

    Two guards, both learned in production:

      * an explicit ``limit`` is mandatory — ``list_sessions_rich`` defaults to
        20, so a title scan without one works today and silently starts failing
        once the session falls out of the newest 20;
      * a genuine read failure here is NOT "no session" — we surface it to the
        caller (the ``runtime_error`` path) rather than returning None.

    When several sessions share a title, newest-active wins — the same
    newest-first tiebreak ``list_project_sessions`` applies to telegram rows, so
    the winner is deterministic.
    """
    row = db.get_session(orch_value)  # try the value as an id first
    if row:
        return row
    matches = [
        r for r in db.list_sessions_rich(limit=5000)
        if (r.get("title") or r.get("display_name") or r.get("id")) == orch_value
    ]
    if not matches:
        return None
    matches.sort(
        key=lambda s: (
            -1 if s.get("last_active") is None else s.get("last_active"),
            s.get("started_at") or 0,
            s.get("id") or "",
        ),
        reverse=True,
    )
    return matches[0]


def list_project_sessions(
    name: str, path: str | None = None, _session_db=None, _default_db=None,
    _mapping_path: str | None = None,
) -> dict:
    """Every session belonging to project ``name``, newest first.

    Reads three facts through Hermes' own APIs, all READ-ONLY:

      * the orchestrator identity (``resolve_orchestrator`` from hscc-roles,
        the SAME resolver the CLI chat, the REST handler and the WS relay use);
      * the orchestrator session's own row (title / message count / activity)
        from its ``<name>-orch`` profile's state.db;
      * every Telegram session on the DEFAULT profile that BELONGS to the
        project — a session belongs if its ``thread_id`` equals the registry
        ``topic`` OR the binding store explicitly maps its ``session_id`` to
        this project (the ``mapping.json`` file; see :data:`MAPPING_FILE`).

    Returns a single dict::

        {
          "project": name,
          "topic":  <int | None>,     # registry topic (telegram thread id)
          "orchestrator": <dict | None>,  # CLI/permanent orchestrator session
          "telegram": [ <row>, ... ],     # thread_id == topic OR linked via
                                          # binding store, newest first
          "telegram_unmapped": <int>,     # default telegram sessions with
                                          # thread_id NULL — cannot own them
          "orch_profile": "<name>-orch",
          "telegram_profile": "default",
          "runtime_error": <str | None>,  # an ENVIRONMENT fault: a message
                                          # when the Hermes runtime could not
                                          # be read, None when it was read
        }

    ENV FAULT VS DATA (the invariant this key exists for): an unreadable Hermes
    runtime — an interpreter that cannot host it, or a delegated op that failed
    for the project's own profile — is reported in ``runtime_error`` and never
    as a traceback, and never as empty lists that read as "no history". Any
    other failure (an unknown project, a bad orchestrator binding) is a contract
    error and propagates to the caller.

    ``thread_id`` comes back from hermes as a string, so it is compared to the
    registry int ``topic`` after normalisation. Telegram sessions with
    ``thread_id = None`` cannot be mapped to any project by thread — they are
    counted in ``telegram_unmapped``, never guessed at. A session is mapped by
    ``thread_id == topic`` (rule 1) OR by an explicit ``session_id -> project``
    entry in the binding store (rule 2, unioned and de-duplicated).

    ``_mapping_path`` overrides the binding-store file for tests (defaults to
    the module :data:`MAPPING_FILE`; an absent/empty store means \"no
    bindings\"). The command wiring never passes it, so the real canonical
    file is used in production.
    """
    resolved = resolve_orchestrator(name, path=path)
    orch_profile = resolved["profile"]
    orch_session = resolved["session"]
    topic = _load_project_topic(name, path)

    # The honesty invariant applies to the REAL runtime path. When the caller
    # has injected `_session_db`/`_default_db` seams they are explicitly
    # controlling the runtime (the unit/command tests below), so probing the
    # real default profile would bypass their fakes and misreport. The command
    # wiring never injects seams, so in production this probe always runs and
    # an unreadable Hermes runtime surfaces as `runtime_error`, never as empty
    # results.
    _rt = None if (_default_db is not None or _session_db is not None) \
        else _runtime_error()
    if _rt is not None:
        return _unavailable_result(name, topic, orch_profile, _rt)

    # Orchestrator session row (read-only from its own profile's db).
    orch_row = None
    orch_provider = (
        _session_db if _session_db is not None else _open_profile_session_db
    )
    # The OPEN is folded too, not just the read under it. A half-seam caller
    # (exactly ONE seam injected) skips the probe above, so this was the escape
    # that reached `hscc project chat` as a traceback (t_5fe098f9); and even
    # with no seam at all a per-profile delegated failure can raise HERE after
    # the DEFAULT-profile probe succeeded (project_lifecycle.py:898-903).
    orch_db, _open_fault = _open_env_folded(orch_provider, orch_profile)
    if _open_fault is not None:
        return _unavailable_result(name, topic, orch_profile, _open_fault)
    if orch_db is not None:
        try:
            row = _find_orchestrator_row(orch_db, orch_session)
            if row:
                # ONE read of ONE sanctioned cell. The compaction-aware total
                # this call site used to chase is not a verb the runtime's
                # session handle carries, so it raised and the fail-soft
                # around it reported the ACTIVE segment as if it were the whole
                # thread — a wrong number, silently. `_session_row_summary`
                # says which cell is authoritative and why; the supported
                # lineage count needs a store handle (module docstring).
                orch_row = _session_row_summary(row, "orchestrator")
        except Exception as exc:
            # A genuine read failure is NOT "no orchestrator session" — surface
            # it the way HermesRuntimeUnavailable does (e2a3251): honesty over a
            # false negative. The `runtime_error` field below renders it as
            # "cannot read session history", never as an empty project.
            _rt = f"cannot read orchestrator session for {name!r}: {exc}"
        finally:
            try:
                orch_db.close()
            except Exception:
                pass

    # Telegram sessions (rule 1: thread_id == topic on the DEFAULT profile;
    # rule 2: session_id explicitly linked to this project in the binding
    # store). The two rules are UNIONED and de-duplicated — a session that
    # matches both appears once.
    default_provider = (
        _default_db if _default_db is not None else _open_profile_session_db
    )
    # The mirrored half-seam posture: `_session_db` injected and `_default_db`
    # not skips the probe exactly as case (a) does, and this OPEN was the escape
    # on that side. Folded the same way, for the same reason.
    telegram_db, _open_fault = _open_env_folded(default_provider, DEFAULT_PROFILE)
    if _open_fault is not None:
        return _unavailable_result(name, topic, orch_profile, _open_fault)
    telegram_rows = _telegram_rows_from(telegram_db)
    # Binding store: a session whose stored `project` equals `name` belongs
    # even when its thread_id doesn't match the topic (manual linking).
    bindings = _load_binding_store(_mapping_path)
    bound_ids = {
        sid for sid, meta in bindings.items()
        if isinstance(meta, dict) and meta.get("project") == name
    }
    # NULL-thread telegram sessions are unmapped — cannot own them by thread —
    # UNLESS the binding store links them to this project (then they are owned,
    # not unmapped). Missing/empty store: every NULL-thread session is unmapped.
    unmapped = sum(
        1 for r in telegram_rows
        if r.get("thread_id") is None and r.get("id") not in bound_ids
    )
    mined: list[dict] = []
    thread_matched: set = set()

    if topic is not None:
        for r in telegram_rows:
            tid = r.get("thread_id")
            if tid is None:
                continue
            try:
                matches = int(tid) == topic
            except (TypeError, ValueError):
                matches = False
            if matches:
                sid = r.get("id")
                if sid is not None:
                    thread_matched.add(sid)
                mined.append(_session_row_summary(r, "telegram"))

    if bound_ids:
        for r in telegram_rows:
            sid = r.get("id")
            if sid in bound_ids and sid not in thread_matched:
                mined.append(_session_row_summary(r, "telegram"))

    mined.sort(
        key=lambda s: (
            -1 if s["last"] is None else s["last"],  # newest first, null last
            s.get("first") or 0,                     # stable tiebreak
            s.get("id") or "",                       # fully deterministic
        ),
        reverse=True,
    )

    return {
        "project": name,
        "topic": topic,
        "orchestrator": orch_row,
        "telegram": mined,
        "telegram_unmapped": unmapped,
        "orch_profile": orch_profile,
        "telegram_profile": DEFAULT_PROFILE,
        # Non-None when this interpreter cannot import the Hermes runtime, in
        # which case the empty lists above mean "could not look", NOT "nothing
        # there". Skipped when DB seams were injected (tests control the
        # runtime). The caller must say which.
        "runtime_error": _rt,
    }
