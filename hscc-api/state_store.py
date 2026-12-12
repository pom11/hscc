"""The hscc-api profile-state seam on the 1.0.2 public storage interface.

``routes_orchestrator._open_profile_session_db`` used to return a
``hermes_state.SessionDB`` — the deprecated compat shim that 1.0.2 thinned to
the plugin-guide methods. That thinning silently killed exactly the verbs this
API's routes reach for (the shim's ``__getattr__`` raises AttributeError for
everything the guide does not list, and every caller here fail-safes
Exceptions away): ``get_session_by_title`` / ``get_session_title`` (the bloat
guard and the read-only health route), ``_conn`` (the sessions list and the
compact route's raw SQL), and the turn-lease trio
``_session_turn_lease_key`` / ``_read_one`` / ``release_session_turn_lease``
(the gateway's CLI-handoff lease release). The guide-listed forwards
(``resolve_session_by_title``, ``get_session``, ``get_messages``,
``set_session_title``, ``append_message``) still work through the shim —
they are ported here too, onto the same door, so this seam has ONE
storage surface and the shim removal upstream cannot half-break it again.

Door: :class:`flightdeck.core.project_lifecycle.SessionDBHandle` — the same
duck-typed handle the project lifecycle already runs (public repository
verbs, read-only reader door via ``persistence_assembly``, write verbs
refuse on a read-only handle). It is REUSED, not forked: this module only
ADDS the verbs hscc-api needs that the lifecycle surface never grew —

  * ``get_session_by_title(title)`` — ``sessions.get_by_title`` +
    ``as_session_row()`` (the pre-port shim verb, row shape unchanged).
  * ``list_root_sessions()`` — the sessions-list read the route used to do
    as raw SQL (see the method for the honest count/order deltas).
  * ``clear_compression_latches(session_id)`` — re-arms the compaction
    verdict; honest delta: the public interface has no verb clearing
    ``compression_failure_error`` (the runtime's own
    ``clear_compression_failure_cooldown`` is store-internal), so the
    streak/count columns clear and the error text column stays until a
    compressor pass replaces it. The rotation verdict keys on any of the
    three, so route responses say exactly what cleared.
  * ``release_turn_lease_if_tui(session_id)`` — gateway CLI handoff, see the
    method for the read-fallback delta.
  * ``ensure_titled_session(session_id, source, model, title,
    profile_name)`` — one-transaction create+title (the shared handle's
    two-verb create/title pair left a crash window the remote opener was
    built to close; hscc-api must not keep it).

``profile_name`` delta: the pre-port callers stamped it via
``create_session(profile_name=<profile>)``. The public listing of what that
column feeds is nowhere on hscc's read side (no hscc reader filters on it),
so the delta is recorded and accepted, not silently ignored.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

# Same door routes_actions.py installs (and routes_project.py, and
# hscc_daemon/hscc.py:_handle_project): put ``hscc-project/`` on sys.path,
# then import flightdeck directly.
for _candidate in (Path(__file__).resolve().parent.parent / "hscc-project",):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from flightdeck.core import project_lifecycle as _plc  # noqa: E402

log = logging.getLogger("hscc-api.state-store")


def _is_tui_lease_holder(holder: str) -> bool:
    """True when a ``session_turn_leases`` holder names the TUI platform —
    the gateway's own classifier (``gateway_driver._is_tui_turn_lease``,
    tested in test_gateway_driver), imported lazily so this module never
    drags the driver's dependency tree into a plain state read. Fail-closed:
    anything but a clean ``:platform=tui`` (prefix) match is False — a lease
    we would not release is a lease left alone."""
    try:
        import gateway_driver
        return bool(gateway_driver._is_tui_turn_lease(holder or ""))
    except Exception:  # noqa: BLE001 — fail-closed: never release on a guess
        return False


class ApiSessionStore(_plc.SessionDBHandle):
    """SessionDBHandle + the hscc-api-only public-verb readers.

    Construction/doors/close semantics are the shared handle's, unchanged —
    ``read_only=True`` never creates/migrates/repairs, write verbs refuse on
    a reader.
    """

    # -- reads (public repository verbs) ------------------------------------ #

    def get_messages(self, session_id, include_inactive=False,
                     include_compacted=False, limit=None, offset=0,
                     latest=False, after_id=None, include_ancestors=False,
                     **kwargs):
        """Transcript rows, 1:1 with the pre-port shim forward (same
        TranscriptRead mapping the shim's own get_messages does): the
        store-tail/backfill callers page with ``after_id``/``latest``/``limit``
        and the shared handle's version would silently swallow them."""
        self._require_open()
        from persistence.conversation.messages import TranscriptRead, TranscriptView
        if include_inactive:
            view = TranscriptView.ALL
        elif include_compacted:
            view = TranscriptView.DISPLAY
        else:
            view = TranscriptView.ACTIVE
        request = TranscriptRead(view=view, limit=limit, offset=offset,
                                 latest=latest, after_id=after_id,
                                 include_lineage=include_ancestors)
        rows = self._db.messages.read_transcript(session_id, request)
        return [row.as_wire_row() for row in rows]

    def get_session_by_title(self, title):
        """One full session row for a titled session, or None.

        Public path: ``sessions.get_by_title`` -> ``as_session_row()`` —
        every stored column, keyed exactly like the raw ``sessions`` row the
        pre-port raw read returned (``id`` included).
        """
        self._require_open()
        record = self._db.sessions.get_by_title(title)
        return None if record is None else record.as_session_row()

    def list_root_sessions(self):
        """The profile's non-archived, non-subagent sessions, newest first.

        Replaces the route's raw
        ``SELECT * FROM sessions WHERE archived = 0 AND
        parent_session_id IS NULL ORDER BY COALESCE(ended_at, started_at) DESC``
        with the public listing (``sessions.list_sessions``). Honest deltas,
        both in the listing defaults:

          * a *branch or reset child with no archived ancestor* now appears
            (the public listing carries it; the raw parent IS NULL filter
            hid every child row);
          * a compression-continued chain shows ONLY its tip (public
            ``project_compression_tips`` default; the raw SQL showed each
            root row itself);
          * order is the lineage's last activity (``SessionOrder.LAST_ACTIVE``),
            not ``COALESCE(ended_at, started_at)`` — same newest-first
            intent, recomputed over the whole lineage instead of one row's
            two columns;
          * subagent rows (``subagent:*`` sources) never listed (same
            outcome as the raw filter, via the public internal-source rule).

        Rows are mapped back through ``session.as_session_row()`` — FULL
        stored columns (not the compact listing row), so the route's
        token/bloat fields keep their pre-port shapes.
        """
        self._require_open()
        from persistence.conversation.sessions import (
            SessionOrder, SessionQuery, SessionWindow)
        query = SessionQuery(order=SessionOrder.LAST_ACTIVE)
        entries = self._db.sessions.list_sessions(query, SessionWindow(limit=None))
        return [entry.session.as_session_row() for entry in entries]

    # -- writes (refuse on a read-only handle, via the shared door) -------- #

    def ensure_titled_session(self, session_id, *, source, model, title,
                              profile_name=None):
        """Create a titled session in ONE transaction; idempotent, never clobbers.

        Returns ``("exists", None)`` when a session already holds ``title``,
        else ``("created", session_id)`` — the tuple form keeps the callers'
        pre-port two-step decisions ("was there one? did we create?")
        expressible without a second read.

        Delta vs the pre-port two-verb path (``create_session`` +
        ``set_session_title``): one transaction, so a crash can no longer
        leave an untitled row — the exact rule the project lifecycle's
        remote opener enforces, now on the in-process path too.
        ``profile_name`` is accepted and ignored: ``create_exclusive``
        stamps ``created_source``/``profile_name`` unset, the public
        exclusive door takes no profile_name, and no hscc read consumes the
        column (module docstring).
        """
        db = self._write()
        try:
            record = db.sessions.create_exclusive(
                session_id, source=source, model=model, title=title)
        except Exception as exc:
            if type(exc).__name__ in ("SessionExists", "TitleConflict"):
                # Lost a create race against the very row we were ensuring —
                # by the verb's own contract nothing was written. Nothing
                # partial to undo: report as the idempotent answer.
                return "exists", None
            raise
        return "created", str(record.session_id)

    def clear_compression_latches(self, session_id):
        """Re-arm native compaction: zero the two public latch columns.

        Public path: ``lineage.set_compression_fallback_streak(0)`` +
        ``set_compression_ineffective_count(0)`` (both public
        LineageRepository verbs). HONEST DELTA: 1.0.2 exposes no public verb
        clearing ``compression_failure_error`` — the runtime's own
        clear-and-cooldown writer (store ``clear_compression_failure_cooldown``)
        is not on any public repository, and reaching past the interface for
        it is what this port exists to stop. The column therefore survives;
        callers must surface that (the bloat verdict keys on any of the
        three, so an untouched error text keeps the row verdict-flagged
        until the compressor's own next pass replaces it).
        """
        db = self._write()
        db.lineage.set_compression_fallback_streak(session_id, 0)
        db.lineage.set_compression_ineffective_count(session_id, 0)

    # -- turn lease (gateway CLI handoff, t_4bcfd5cf) ----------------------- #

    def release_turn_lease_if_tui(self, session_id):
        """Release OUR project's TUI turn lease so a CLI --continue handoff is
        immediate. Returns True when a lease was released, False for every
        no-op (no lease, non-TUI holder, failure) — never raises.

        Public door for the WRITE: ``coordination.release_turn_lease``
        (holder-qualified + idempotent, the pre-port verb's own posture).
        HONEST DELTA for the READ: no public verb returns a conversation's
        current lease holder, so the holder is read through an explicit
        READ-ONLY sqlite page of the very store the handle serves (the
        precedent: the daemon's cards_live page, t_88172434). Only a holder
        ending ``platform=tui`` is released — the same scoping the pre-port
        read enforced: a lease from any other surface is left alone.
        """
        if self.read_only:
            raise RuntimeError("session db handle is read-only")
        try:
            holder = self._read_tui_lease_holder(session_id)
            if not _is_tui_lease_holder(holder):
                return False
            self._db.coordination.release_turn_lease(
                session_id=session_id, holder=holder)
            return True
        except Exception as exc:  # noqa: BLE001 — best-effort, never break stop()
            log.warning("state-store: turn-lease release failed for %s: %r",
                        session_id, exc)
            return False

    def _read_tui_lease_holder(self, session_id):
        """Holder row for the conversation owning ``session_id``, via a
        read-only page (see :meth:`release_turn_lease_if_tui`).

        Mirrors hermes' own lease-key walk
        (``_session_turn_lease_key_on_conn``): walk ``parent_session_id``
        while each parent's ``end_reason`` is ``compression``, stopping at an
        explicit fork child (a ``model_config`` lineage marker). The public
        ``release_turn_lease`` re-derives the same key at delete time, so an
        imperfect read here can only MISS a lease, never delete a wrong one.
        A missing store/page/row reads as None — 'no lease seen', what the
        pre-port read returned for an absent row.
        """
        import json as _json
        import sqlite3

        db_path = self._pdir / "state.db"
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)

            def _row(sid):
                r = conn.execute(
                    "SELECT id, parent_session_id, model_config, end_reason "
                    "FROM sessions WHERE id = ?", (sid,)).fetchone()
                return {"id": r[0], "parent": r[1], "config": r[2],
                        "end_reason": r[3]} if r else None

            def _explicit_fork(cfg_raw):
                if not cfg_raw:
                    return False
                try:
                    cfg = _json.loads(cfg_raw)
                except (TypeError, ValueError):
                    return False
                return isinstance(cfg, dict) and bool(
                    cfg.get("_reset_from") or cfg.get("_branched_from"))

            current = _row(session_id)
            seen = {session_id}
            while current:
                parent_id = current["parent"]
                if (not parent_id or parent_id in seen
                        or _explicit_fork(current["config"])):
                    break
                parent = _row(parent_id)
                if not parent or parent["end_reason"] != "compression":
                    break
                seen.add(parent_id)
                current = parent
            conv = str(current["id"]) if current else session_id
            lease = conn.execute(
                "SELECT holder FROM session_turn_leases WHERE conversation_id = ?",
                (conv,),
            ).fetchone()
            return lease[0] if lease else None
        except Exception:  # noqa: BLE001 — a page read failure is "no lease seen"
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


def open_profile_state(profile: str, read_only: bool = False):
    """Open ``<profile>``'s state.db as an :class:`ApiSessionStore`, or None.

    Same fail-safe-to-None contract the shim-era opener had and every caller
    depends on: unresolvable profile, missing state.db, or any open failure is
    ``None`` — the caller then reports its honest no-data answer. Reads take
    the owned reader door; the write door is the process-shared one, exactly
    like the shared handle it inherits.
    """
    profiles_mod, pa, import_err = _plc._in_process_runtime()
    if profiles_mod is None:
        log.warning("state-store: cannot import the Hermes runtime (%s)",
                    import_err)
        return None
    try:
        canon = profiles_mod.normalize_profile_name(profile)
        profiles_mod.validate_profile_name(canon)
        if not profiles_mod.profile_exists(canon):
            return None
        pdir = Path(profiles_mod.get_profile_dir(canon))
        if not (pdir / "state.db").exists():
            return None
        return ApiSessionStore(pa, pdir, read_only=read_only)
    except Exception:
        return None
